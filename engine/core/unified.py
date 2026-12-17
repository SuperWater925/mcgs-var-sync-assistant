"""Join the full inventory and three-way history into one executable plan."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import fields, replace

from engine.adapters.plc.tabular_plc import guard_address_changes
from engine.ir.models import CanonicalTagIR, DiffAction as Action, DiffItem, HmiChannelSnapshot
from .diff_engine import build_plan, protect_additions
from .stale_mappings import live_tag
from .naming import channel_root, native_driver, native_path, pro_paths
from .mapping_rules import TagFilterRuleSet, filter_tags, name_plan_additions
from .reconciler import (ReconcileAction as State, build_adopted_mappings, cascade_target,
                         linked_channel_paths, observed_tier, reconcile, _system,
                         IndexedStuChannel, stu_index_digest, _binding_error, _native_owner_key, _native_owner_matches,
                         _reference_labels, validate_cleanup_references)


def filter_view(binding, collected, baseline):
    options = binding.plc_filter
    rules = options.get("filter_rules", options.get("tag_filter_rules", options.get("mapping_filters")))
    if rules is None:
        # The source adapters already implement their own group/prefix dialects.
        rules = {f.name: options[f.name] for f in fields(TagFilterRuleSet)
                 if f.name in options and f.name not in ("include_prefixes", "exclude_prefixes",
                                                         "include_containers", "exclude_containers")}
    if not rules:
        return collected
    result = filter_tags(collected, rules, existing=baseline, retain_revoked=True)
    # Keep excluded keys in the inventory too. An unadopted channel outside
    # the selection is not evidence of a PLC deletion.
    retained = {t.normalized_key for t in result.diff_tags}
    return result.diff_tags + [replace(t, eligibility="excluded", content_hash="")
                               for t in result.filtered_out if t.normalized_key not in retained]


def _observed(binding, channel=None, orphan=None):
    if orphan is not None:
        return CanonicalTagIR(platform=binding.plc_platform, canonical_key=f"orphan::{orphan.var_id}",
                              symbolic_path=orphan.var_name, hmi_var_name=orphan.var_name,
                              comment=orphan.comment, hmi_var_id=orphan.var_id, mcgs_kind=orphan.mcgs_kind)
    ch = channel
    return CanonicalTagIR(
        platform=binding.plc_platform, canonical_key=ch.canonical_key or ch.symbolic_path,
        symbolic_path=ch.symbolic_path, hmi_channel_path=ch.hmi_channel_path,
        hmi_var_id=ch.hmi_var_id, hmi_var_name=ch.hmi_var_name, alias_locked=ch.alias_locked,
        canonical_type=ch.canonical_type or "Unknown", mcgs_kind=ch.mcgs_kind,
        comment=ch.comment or "", rw_dir=ch.rw_dir, string_length=ch.string_length,
        access=ch.access or {0: "RO", 1: "WO", 2: "RW"}.get(ch.rw_dir, "RO"))


def _check_delete(item, ch, var, refs, peers):
    ref = refs.get(item.hmi_var_name.casefold())
    bound = [p.hmi_channel_path or p.symbolic_path for p in peers]
    labels = _reference_labels(ch, var, ref, bound, group_delete=True)
    reason = item.reason
    if len(bound) > 1:
        reason += f"，联动删除实时库变量及全部 {len(bound)} 条通道（{'、'.join(bound)}）"
    try:
        linked = linked_channel_paths(var, peers)
        validate_cleanup_references(var, ch, ref, bound_channels=bound, linked_paths=linked)
    except ValueError as error:
        return replace(item, hmi_references=labels or None, blocked_by_references=bool(labels),
                       execution_tier="require_confirm",
                       cleanup_mode="review_only", reason=f"{reason}，{error}")
    return replace(item, cleanup_mode="delete_channel_and_variable", hmi_references=[],
                   blocked_by_references=False, reason=reason)


def _retirement_groups(items, peers):
    removals = (Action.DELETE, Action.VISIBILITY_REVOKED)
    authorised = defaultdict(list)
    for item in items:
        if item.action in removals and item.cleanup_mode == "delete_channel_and_variable":
            authorised[item.hmi_var_id].append(item)
    result, grouped = [], set()
    for item in items:
        ident = item.hmi_var_id
        if item.action not in removals or ident in grouped:
            if item.action not in removals:
                result.append(item)
            continue
        paths = tuple(c.hmi_channel_path or c.symbolic_path for c in peers[ident])
        candidates = authorised[ident]
        approved = [i.old_tag.hmi_channel_path or i.old_tag.symbolic_path for i in candidates]
        if not paths or len(paths) != len(approved) or set(paths) != set(approved):
            if len(paths) > 1:
                item = replace(item, action=Action.CONFLICT_HMI_DRIFT, cleanup_mode="review_only",
                               execution_tier="require_confirm", reason="共享变量的全部绑定尚未明确退役，禁止整组删除")
        elif item.cleanup_mode == "delete_channel_and_variable":
            grouped.add(ident)
            tier = ("auto_apply" if all(i.execution_tier == "auto_apply" for i in candidates)
                    else "require_confirm")
            item = replace(item, approved_channel_paths=paths, execution_tier=tier)
        result.append(item)
    return result


def _adoptable(entry, history, by_path):
    """Refresh stale ObjData identities only on verified PLC + HMI matches."""
    if entry.action != State.MATCHED or _system(entry.variable):
        return False
    ch = entry.channel
    key = entry.plc_tag.normalized_key
    owner = by_path.get(ch.hmi_channel_path.casefold())
    if owner and owner.normalized_key != key:
        return False
    old = history.get(key)
    if not old:
        return True
    return (old.hmi_var_id, old.hmi_var_name) != (ch.hmi_var_id, ch.hmi_var_name)


def plan_inventory(binding, run_id, baseline, tags, channels, variables, refs, *, refresh=None):
    """Use verified current identities provisionally until adoption or commit."""
    refs = refs or {}
    verified_root = None
    if binding.hmi_platform == "mcgs_pro" and native_driver(binding) == "siemens_s7plus":
        # Filtering and adding reserved names below produce plain lists. Save
        # the selected tree member before that loses the catalog's identity.
        verified_root = getattr(channels, "root_alias", None)
        options = dict(binding.hmi_options)
        options.pop("saved_root_alias", None)
        if options.get("native_paths_file"):
            options["native_paths"] = pro_paths(options.get("native_paths", {}), channels, tags=tags)
        if verified_root:
            options["saved_root_alias"] = verified_root
        binding = replace(binding, hmi_options=options)
    history = {t.normalized_key: t for t in baseline}
    by_path = {t.hmi_channel_path.casefold(): t for t in baseline if t.hmi_channel_path}
    current = {t.normalized_key: t for t in tags}
    observed, bound, peers = [], defaultdict(list), defaultdict(list)
    ids = {v.var_name.casefold(): v.var_id for v in variables}
    by_id = {v.var_id: v for v in variables}
    freetag = native_driver(binding) == "inovance_freetag"
    occupied, reserved_ids, reserved_paths = [], set(), set()
    index_digest = None
    native_owner = _native_owner_key(channels, binding) or ""
    for ch in channels:
        indexed = isinstance(ch, IndexedStuChannel)
        if indexed and index_digest is None:
            index_digest = stu_index_digest(tags)
        raw_stu = (binding.hmi_platform == "mcgs_stu" and ch.native_scope == "selected"
                   and ch.symbolic_path == ch.hmi_channel_path and not indexed)
        if (raw_stu or not _native_owner_matches(ch, binding, owner=native_owner)
                or indexed and ch.manifest_sha256 != index_digest):
            occupied.append(ch)
            reserved_paths.add(ch.hmi_channel_path.casefold())
            for ident in {ch.hmi_var_id, ids.get(ch.hmi_var_name.casefold())} - {None}:
                peers[ident].append(ch)
                reserved_ids.add(ident)
            continue
        var = by_id.get(ch.hmi_var_id)
        if (var and var.var_name == ch.hmi_var_name and
                (ch.comment is None or binding.hmi_platform == "mcgs_pro")):
            ch = replace(ch, comment=var.comment)
        old = by_path.get(ch.hmi_channel_path.casefold())
        # An absent TIA symbol cannot be resolved by the new PLC manifest.
        # An exact native path identifies the PLC symbol even if the editor
        # has reassigned every ObjData ID. Never resolve a path by ID alone.
        if (binding.plc_platform == "tia_portal"
                and old and ch.symbolic_path == ch.hmi_channel_path
                and ch.canonical_key.casefold() not in current and old.normalized_key not in current):
            ch = replace(ch, canonical_key=old.canonical_key, symbolic_path=old.symbolic_path)
        tag = current.get(ch.canonical_key.casefold())
        previous = history.get(ch.canonical_key.casefold())
        if ((binding.plc_platform == "tia_portal" and binding.s7plus_direction_policy == "native"
             and (previous is None or previous.access == "RO")
             or freetag and previous and previous.access == "RO"
             and previous.external_writable is False and previous.rw_dir == 2 and tag
             and tag.external_writable is False and previous.hmi_channel_path == ch.hmi_channel_path
             and previous.hmi_var_name == ch.hmi_var_name and previous.hmi_var_id == ch.hmi_var_id)
                and tag and tag.access == "RO" and ch.rw_dir == 2 and ch.access in ("RW", "")):
            ch = replace(ch, access="RO")
        if ch.references is None and ch.hmi_var_name.casefold() in refs:
            # The reference report below, not a missing per-channel field,
            # supplies the evidence for an edit.
            ch = replace(ch, references=[])
        observed.append(ch)
        for ident in {ch.hmi_var_id, ids.get(ch.hmi_var_name.casefold(), ch.hmi_var_id)}:
            bound[ident].append(ch.hmi_channel_path or ch.symbolic_path)
            peers[ident].append(ch)

    # A full channel + ObjData join is required before we update a ledger
    # record. Only the observed fields change. Retain PLC offsets, ownership
    # and alias locks for rename matching.
    observed_history = dict(history)
    broken = {key: "其他 CPU 或未核实的分组仍占用该变量或原通道"
              for key, old in history.items()
              if old.hmi_var_id in reserved_ids or old.hmi_channel_path.casefold() in reserved_paths}
    for ch in observed:
        key = ch.canonical_key.casefold() or ch.symbolic_path.casefold()
        old = history.get(key)
        var = by_id.get(ch.hmi_var_id)
        error = _binding_error(ch, var)
        if ch.hmi_var_id in reserved_ids or key in broken:
            broken[key] = "其他 CPU 或未核实的分组仍占用该变量或原通道"
            continue
        if error or _system(var):
            broken[key] = error or "系统变量或设备通讯状态受保护"
            continue
        if not old or ch.symbolic_path.casefold() != old.symbolic_path.casefold():
            continue
        live = live_tag(old, ch, native=binding.s7plus_direction_policy == "native")
        tag = current.get(key)
        if (ch.native_scope == "selected" and tag and ch.symbolic_path != ch.hmi_channel_path
                and (old.unit_name, old.folder_path) != (tag.unit_name, tag.folder_path)):
            if (old.hmi_channel_path != ch.hmi_channel_path or old.symbol_parts != tag.symbol_parts
                    or old.unit_name and old.unit_name != tag.unit_name
                    or old.folder_path and old.folder_path != tag.folder_path):
                broken[key] = "软件单元或分组与原台账不符，禁止迁移绑定"
                continue
            live = replace(live, unit_name=tag.unit_name, folder_path=tag.folder_path, content_hash="")
        observed_history[key] = live
        if refresh is not None and live != old:
            refresh.append(live)

    detached = {(old.hmi_var_id, old.hmi_var_name) for key, old in observed_history.items()
                if key not in current or current[key].external_accessible is False
                or current[key].external_visible is False}
    inventory = reconcile(tags, observed, variables, refs, policy=binding.sync_policy,
                          binding=binding, detached=detached)
    matches = [e for e in inventory.items if _adoptable(e, history, by_path)
               and e.plc_tag.normalized_key not in broken and e.variable.var_id not in reserved_ids
               and bound[e.variable.var_id]]
    adopted = build_adopted_mappings(replace(inventory, items=matches))
    adopted = [replace(t, alias_locked=True) if t.normalized_key in history
               and history[t.normalized_key].alias_locked else t for t in adopted]
    provisional = list(({t.normalized_key: t for t in adopted} | observed_history).values())
    cold, orphans, uncertain = {}, [], set()
    for entry in inventory.items:
        if entry.action == State.ORPHAN_HMI_VARIABLE:
            if entry.variable.var_id not in reserved_ids:
                orphans.append(entry)
        elif entry.action == State.PLC_ONLY_NEW:
            if entry.execution_tier == "require_confirm" and entry.cleanup_mode != "name_conflict":
                uncertain.add(entry.plc_tag.normalized_key)
        elif entry.channel and entry.action != State.MATCHED:
            ch = entry.channel
            key = ch.canonical_key.casefold() or ch.symbolic_path.casefold()
            if key in history or ch.hmi_channel_path.casefold() in by_path:
                continue
            if key in cold:
                raise ValueError("存量通道规范键重复")
            cold[key] = entry
            provisional.append(_observed(binding, ch))

    # Reconciliation may coalesce fully retired peers into a single entry.
    # Reconstruct each physical preimage before deciding whether the group is safe.
    represented = {t.normalized_key for t in provisional}
    for ch in observed:
        key = ch.canonical_key.casefold() or ch.symbolic_path.casefold()
        if (key not in represented and key not in current and key not in broken
                and len(peers[ch.hmi_var_id]) > 1):
            provisional.append(_observed(binding, ch))
            represented.add(key)
    plan = build_plan(provisional, tags, observed + occupied, binding_id=binding.binding_id, run_id=run_id, defer_naming=True,
                      policy=binding.sync_policy, s7plus_direction_policy=binding.s7plus_direction_policy)
    disputed_tables = {key for ch in occupied if isinstance(ch, IndexedStuChannel)
                       for key in ch.disputed_table_keys}
    # A competing cold rename must not claim a symbol protected by a table move.
    additions = {i.new_tag.normalized_key for i in plan.items if i.action == Action.ADD} - disputed_tables
    channel_index = {c.canonical_key.casefold() or c.symbolic_path.casefold(): c for c in observed}
    var_index = by_id
    active_bindings = {(t.hmi_var_id, t.hmi_var_name) for t in provisional if t.normalized_key in current
                       and (t.hmi_var_id, t.hmi_var_name) not in detached}
    orphans = [e for e in orphans if (e.variable.var_id, e.variable.var_name) not in active_bindings]
    orphan_ids = {(e.variable.var_id, e.variable.var_name) for e in orphans}
    claimed, items = set(), []
    destinations = defaultdict(list)
    # Online Stu can vacate another approved name in the same batch.
    # Resolve the graph after every candidate has passed its ownership checks.
    online = binding.hmi_platform == "mcgs_stu" and binding.hmi_mode == "online_stu"
    moving = {}
    depends = {}
    for item in plan.items:
        old = item.old_tag
        if (item.action in (Action.ADD, Action.RENAME_CANDIDATE) and item.new_tag
                and item.new_tag.normalized_key in disputed_tables):
            items.append(replace(item, action=Action.CONFLICT_HMI_DRIFT, execution_tier="require_confirm",
                                 cleanup_mode="review_only", reason="变量表已变化，请核实原通道与 PLC 符号的对应关系"))
            continue
        if old is None:
            if item.action == Action.ADD and item.new_tag.normalized_key in uncertain:
                item = replace(item, execution_tier="require_confirm")
            items.append(item)
            continue
        ch = channel_index.get(old.normalized_key)
        if old.normalized_key in broken:
            items.append(replace(item, action=Action.CONFLICT_HMI_DRIFT, execution_tier="require_confirm",
                                 reason=broken[old.normalized_key]))
            continue
        if (item.action == Action.CONFLICT_HMI_DRIFT and not ch
                and (old.hmi_var_id, old.hmi_var_name) in detached
                and (old.hmi_var_id, old.hmi_var_name) in orphan_ids):
            # Its remaining ObjData record is actionable as an orphan. Do not
            # emit a second, impossible request to remove its missing channel.
            continue
        entry = cold.get(old.normalized_key)
        var = var_index.get(old.hmi_var_id)
        if entry and entry.action == State.PLC_RENAMED_IN_HMI:
            target = entry.plc_tag
            if (old.unit_name, old.folder_path) != (target.unit_name, target.folder_path):
                item = replace(item, action=Action.CONFLICT_HMI_DRIFT, execution_tier="require_confirm",
                               cleanup_mode="review_only", reason="不能跨软件单元或分组推断改名")
            elif target.normalized_key in additions and item.action == Action.DELETE:
                claimed.add(target.normalized_key)
                item = replace(item, action=Action.RENAME_CANDIDATE, canonical_key=target.canonical_key,
                               symbolic_path=target.symbolic_path, new_tag=target, new_type=target.canonical_type,
                               new_access=target.access, new_comment=target.comment, confidence=entry.confidence,
                               requires_reference_check=False, reason=entry.reason)
            elif item.action != Action.RENAME_CANDIDATE or item.new_tag.normalized_key != target.normalized_key:
                item = replace(item, action=Action.CONFLICT_HMI_DRIFT,
                               execution_tier="require_confirm", reason="同一改名目标有多个候选")
        if entry and entry.action == State.TYPE_OR_ACCESS_MISMATCH:
            # Never turn a policy exclusion on a previously unmanaged row
            # into a deletion or permission change.
            if entry.plc_tag and entry.plc_tag.eligibility == "excluded":
                continue
            if item.action not in (Action.UPDATE_TYPE, Action.UPDATE_ACCESS):
                item = replace(item, action=Action.CONFLICT_HMI_DRIFT, execution_tier="require_confirm")
            item = replace(item, reason=entry.reason)
        if item.action in (Action.UPDATE_METADATA, Action.UPDATE_ACCESS, Action.UPDATE_TYPE, Action.RENAME_CANDIDATE):
            if not ch:
                item = replace(item, action=Action.CONFLICT_HMI_DRIFT, execution_tier="require_confirm",
                               reason="缺少可复核的通道身份")
            else:
                proof, detail = observed_tier(binding.sync_policy, ch, var, refs.get(item.hmi_var_name.casefold()),
                                               bound[old.hmi_var_id])
                preserves_identity = item.action == Action.UPDATE_METADATA or (
                    item.action in (Action.UPDATE_ACCESS, Action.UPDATE_TYPE)
                    and item.new_tag.mcgs_kind == var.mcgs_kind)
                if preserves_identity and not _system(var) and not _binding_error(ch, var):
                    proof.update(blocked_by_references=False, execution_tier=item.execution_tier)
                    detail = ""
                # A clean scan cannot turn a disputed HMI direction or an
                # unverified PLC type into an automatic write.
                if item.action != Action.RENAME_CANDIDATE and item.execution_tier != "auto_apply":
                    proof["execution_tier"] = "require_confirm"
                item = replace(item, **proof, reason=item.reason + (f"，{detail}" if detail else ""))
        if item.action == Action.RENAME_CANDIDATE:
            paths = bound[old.hmi_var_id]
            item = replace(item, requires_reference_check=True)
            if item.alias_locked or old.alias_locked or item.new_tag.alias_locked:
                items.append(replace(item, alias_locked=True, hmi_var_id=old.hmi_var_id,
                                     reason="别名已锁定，仅更新通道路径，保留实时库名称"
                                     + (f"，{detail}" if detail else "")))
                continue
            try:
                target = cascade_target(item.new_tag, ch, var, paths, (), binding=binding)
                if native_driver(binding):
                    item = replace(item, native_channel_path=native_path(binding, item.new_tag, channel_root([ch])))
                destinations[target.casefold()].append(item.item_id)
                method = "保持原变量 ID"
                supported = old.mcgs_kind == item.new_tag.mcgs_kind
                if online:
                    from engine.adapters.hmi.stu_inplace import valid_name
                    supported = (old.mcgs_kind == item.new_tag.mcgs_kind and
                                 (target == old.hmi_var_name or valid_name(target)))
                    method = ("原地修改，保留实时库行序" if supported else
                              "原厂不支持此项原地改名，将重建变量，行序和编号可能改变")
                owner = ids.get(target.casefold())
                if owner is not None and owner != old.hmi_var_id:
                    depends[item.item_id] = owner
                if supported and target.casefold() != old.hmi_var_name.casefold():
                    moving[old.hmi_var_id] = item
                item = replace(item, reason=f"默认同步修改通道和实时库变量名为「{target}」，{method}"
                               + (f"，{detail}" if detail else ""))
            except ValueError as exc:
                item = replace(item, cleanup_mode="cascade_conflict",
                               execution_tier="require_confirm", reason=str(exc))
        if item.action in (Action.DELETE, Action.VISIBILITY_REVOKED):
            if not ch:
                item = replace(item, action=Action.CONFLICT_HMI_DRIFT, execution_tier="require_confirm",
                               reason="缺少可复核的通道身份")
            elif item.cleanup_mode != "review_only":
                item = _check_delete(item, ch, var, refs, peers[old.hmi_var_id])
                if entry and entry.cleanup_mode == "review_only" and item.cleanup_mode != "review_only":
                    item = replace(item, cleanup_mode="review_only", execution_tier="require_confirm", reason=entry.reason)
        items.append(replace(item, hmi_var_id=old.hmi_var_id))

    items = [i for i in items if i.action != Action.ADD or i.new_tag.normalized_key not in claimed]
    conflicts = {k for keys in destinations.values() if len(keys) > 1 for k in keys}
    if depends:
        # Only an unblocked rename which will actually release the target
        # may satisfy an edge. Cycles are allowed and use a temporary name.
        until_stable = True
        while until_stable:
            before = len(conflicts)
            for key, owner in depends.items():
                other = moving.get(owner)
                if (not other or other.item_id in conflicts or other.hmi_references
                        or other.blocked_by_references):
                    conflicts.add(key)
            until_stable = len(conflicts) != before
    items = [replace(i, cleanup_mode="cascade_conflict", execution_tier="require_confirm",
                     reason="改名目标与已有变量或其他改名目标重名，请核对")
             if i.item_id in conflicts else i for i in items]
    for entry in orphans:
        var = entry.variable
        old = _observed(binding, orphan=var)
        items.append(DiffItem(item_id=f"orphan_{var.var_id}", action=Action.ORPHAN_HMI_VARIABLE,
                              old_tag=old, canonical_key=old.canonical_key, symbolic_path=old.symbolic_path,
                              hmi_var_name=var.var_name, hmi_var_id=var.var_id, old_comment=var.comment,
                              requires_reference_check=True, cleanup_mode=entry.cleanup_mode,
                              blocked_by_references=entry.blocked_by_references,
                              hmi_references=entry.hmi_references if entry.hmi_references
                              or entry.cleanup_mode == "delete_variable" else None,
                              execution_tier=entry.execution_tier, reason=entry.reason))
    plan = replace(plan, items=_retirement_groups(items, peers))
    if binding.plc_platform in ("tabular_plc", "codesys_plcopen"):
        plan = guard_address_changes(plan, provisional)
    naming = binding.hmi_options.get("naming_rules", binding.plc_filter.get("naming_rules"))
    unbound = [HmiChannelSnapshot(hmi_var_name=v.var_name) for v in variables if not bound[v.var_id]]
    if any(i.action == Action.ADD for i in items):
        reserved = [HmiChannelSnapshot(hmi_var_name=name) for name in destinations]
        plan = name_plan_additions(plan, naming or {}, existing=(),
                                   hmi_channels=observed + unbound + reserved, verified_root=verified_root,
                                   preserve_source=True, binding=binding)
        plan = protect_additions(plan)
        if reserved_paths:
            plan = replace(plan, items=[
                replace(i, action=Action.CONFLICT_HMI_DRIFT, execution_tier="require_confirm",
                        cleanup_mode="review_only", reason="目标通道已被其他 CPU 或未核实的分组占用")
                if i.action == Action.ADD and i.native_channel_path.casefold() in reserved_paths else i
                for i in plan.items])
    # Inventory is descriptive. Only approved_channel_paths authorizes a detach.
    def bindings(item):
        ident = item.hmi_var_id
        if ident is None and item.old_tag:
            ident = item.old_tag.hmi_var_id
        var = by_id.get(ident)
        inventory = tuple(var.bound_channels) if var else ()
        seen = tuple(ch.hmi_channel_path or ch.symbolic_path for ch in peers.get(ident, ())
                     if ch.hmi_channel_path or ch.symbolic_path) if ident is not None else ()
        return inventory + tuple(path for path in seen if path not in inventory)

    return replace(plan, items=[replace(item, bound_channels=bindings(item)) for item in plan.items]), adopted
