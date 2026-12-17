"""Three-way, side-effect-free planning over the current *complete* PLC view.

Incremental collectors must merge unchanged blocks into this view. An absent
HMI snapshot (None) differs from an observed empty HMI (an empty iterable).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import replace
from difflib import SequenceMatcher
from itertools import chain

from engine.ir.models import CanonicalTagIR as Tag, DiffAction as Action, DiffItem
from engine.ir.models import HmiChannelSnapshot as Channel, SyncPlan
from .mapping_rules import name_plan_additions
from .reconciler import protected_name
from .stale_mappings import live_tag


def _unverified_program_review(receipt, tags, baseline, channels):
    """Quarantine possible type-to-instance changes without projecting any keys."""
    if not baseline and not channels:
        return set()
    app = str(receipt.get("app_name") or "").casefold()
    prefix = app + "." if app else ""

    def split(path):
        path = path.casefold().removeprefix("ifa::")
        if prefix:
            if not path.startswith(prefix):
                return "", ""
            path = path[len(prefix):]
        elif path.count(".") >= 2:
            # Older detached exports sometimes omit ProjectInfo entirely.
            path = path.partition(".")[2]
        group, _, member = path.partition(".")
        return group, member

    current = {t.normalized_key for t in tags}
    missing = {}
    for row in chain(baseline, channels):
        key = (row.canonical_key or "ifa::" + row.symbolic_path).casefold()
        if key in current:
            continue
        group, member = split(row.symbolic_path or key)
        if group and member:
            missing[key] = (group, member)
    if not missing:
        return set()

    # Hints may survive in a paired inventory even when the members have
    # changed. They are never allowed to suppress the independent suffix check.
    prior_groups = {group for group, _ in missing.values()}
    old_groups, new_groups = set(), set()
    for hint in receipt.get("program_instance_hints") or receipt.get("program_instances") or ():
        old, new = hint["program_type"].casefold(), hint["instance"].casefold()
        if old != new and old in prior_groups:
            old_groups.add(old)
            new_groups.add(new)

    # Compare the entire path below the container (including array indices),
    # not just the leaf name. A detached XML cannot distinguish PRGs from GVLs.
    unknown = receipt.get("program_kinds_known") is not True
    members = {member for _, member in missing.values()}
    candidates, common = {}, set()
    for tag in tags:
        group, member = split(tag.symbolic_path)
        if not group or not member:
            continue
        if unknown or tag.container_kind == "prg" or group in new_groups:
            candidates[tag.normalized_key] = group
            if member in members:
                common.add(member)
                new_groups.add(group)
    old_groups.update(group for group, member in missing.values() if member in common)
    # Protect other members of the same program, including additions and
    # removals that cannot be individually paired across the two exports.
    return ({key for key, (group, _) in missing.items() if group in old_groups}
            | {key for key, group in candidates.items() if group in new_groups})


def align_ifa_programs(binding, receipt, tags, baseline, channels, variables):
    """Join pre-instance PLCopen keys to the same physical FreeTag channel.

    Keep the native path for editing/verification. The program declaration and
    instance must come from the selected resource, never from name similarity.
    """
    from .reconciler import _mismatch, _system

    links = receipt.get("program_instances") or ()
    if not links or receipt.get("access_mode") == "replay" or receipt.get("program_instances_complete") is not True:
        return baseline, channels, [], _unverified_program_review(receipt, tags, baseline, channels)
    groups = defaultdict(set)
    instances = defaultdict(list)
    for link in links:
        instances[link["instance"].casefold()].append(link)
        groups[link["old_prefix"].casefold()].add(link["new_prefix"].casefold())
    targets = defaultdict(list)
    current = {tag.normalized_key for tag in tags}
    for tag in tags:
        if tag.container_kind != "prg":
            continue
        for link in instances[tag.container_name.casefold()]:
            prefix = link["new_prefix"] + "."
            if tag.symbolic_path[:len(prefix)].casefold() == prefix.casefold():
                old = link["old_prefix"]
                key = "ifa::" + (old + tag.symbolic_path[len(prefix)-1:]).casefold()
                if key != tag.normalized_key:
                    targets[key].append((tag, link))
    if not targets:
        return baseline, channels, [], set()

    tracked = {t.normalized_key: t for t in baseline}
    slots = defaultdict(list)
    for i, ch in enumerate(channels):
        key = ch.canonical_key or ("ifa::" + ch.symbolic_path)
        slots[key.casefold()].append(i)
    by_id = {v.var_id: v for v in variables}
    channel_counts = Counter(ch.hmi_var_id for ch in channels)
    mapping_counts = Counter(tag.hmi_var_id for tag in baseline)
    moves, review = [], set()
    projected = list(channels)
    for old_key, options in targets.items():
        if old_key not in slots and old_key not in tracked:
            continue
        tag, source = options[0]
        key = tag.normalized_key
        prior = tracked.get(old_key)
        owner = prior or tracked.get(key)
        ch = channels[slots[old_key][0]] if len(slots[old_key]) == 1 else None
        variable = by_id.get(ch.hmi_var_id) if ch else None
        if (len(options) != 1 or len(groups[source["old_prefix"].casefold()]) != 1
                or source["device"].casefold() != binding.plc_cpu.casefold()
                or old_key in current or slots.get(key) or (prior and key in tracked)
                or not ch or ch.occupancy_only or not ch.hmi_channel_path
                or channel_counts[ch.hmi_var_id] != 1 or mapping_counts[ch.hmi_var_id] != (1 if owner else 0)
                or (variable and len(variable.bound_channels) > 1)
                or "ifa::" + ch.symbolic_path.casefold() != old_key
                or _system(variable) or _mismatch(tag, ch, variable)
                or owner and (owner.hmi_channel_path != ch.hmi_channel_path
                              or owner.hmi_var_id != ch.hmi_var_id or owner.hmi_var_name != ch.hmi_var_name
                              or owner.canonical_type != tag.canonical_type or owner.container_kind != "prg")):
            review.add(old_key)
            review.update(t.normalized_key for t, _ in options)
            continue
        projected[slots[old_key][0]] = replace(ch, canonical_key=tag.canonical_key,
                                                symbolic_path=tag.symbolic_path)
        if prior:
            # The business object, alias lock, references and channel bytes stay
            # untouched. Only the PLC-side identity in the ledger changes.
            migrated = replace(prior, canonical_key=tag.canonical_key, symbolic_path=tag.symbolic_path,
                               symbol_parts=tag.symbol_parts, container_name=tag.container_name, content_hash="")
            moves.append((prior, migrated))
            del tracked[old_key]
            tracked[key] = migrated
    if moves:
        baseline = list(tracked.values())
    return baseline, projected, moves, review


def protect_additions(plan):
    """Check final allocated names, including explicitly selected aliases."""
    blocked = {i.item_id for i in plan.items if i.action == Action.ADD and protected_name(i.hmi_var_name)}
    if not blocked:
        return plan
    return replace(plan, items=[
        replace(i, cleanup_mode="name_conflict", execution_tier="require_confirm", reason="实时库变量名受保护")
        if i.item_id in blocked else i for i in plan.items])


def _index(tags: Iterable[Tag]) -> dict[str, Tag]:
    result = {}
    for tag in tags:
        key = tag.canonical_key.casefold()
        if not key or key in result:
            raise ValueError(f"PLC 规范键为空或重复: {tag.canonical_key!r}")
        result[key] = tag
    return result


def _visible(tag: Tag) -> bool:
    return tag.external_accessible is not False and tag.external_visible is not False


def _eligible(tag: Tag) -> bool:
    return tag.eligibility == "eligible" and _visible(tag)


def _evidence(tag: Tag):
    # Omit absent values: two missing addresses do not corroborate a rename.
    if tag.db_bit_offset is not None:
        yield "offset", tag.db_bit_offset
    if tag.logical_address:
        yield "address", tag.logical_address.casefold()
    if tag.comment.strip():
        yield "comment", tag.comment.strip()


def _score(old: Tag, new: Tag) -> float:
    """Rank same-container/type candidates. Clamp only after comparing runners-up."""
    score = 0.30
    common = dict(set(_evidence(old)) & set(_evidence(new)))
    if "address" in common or "offset" in common:
        score += 0.35
    if "comment" in common:
        score += 0.25
    if old.member_order is not None and new.member_order is not None:
        score += 0.10 / (1 + abs(old.member_order - new.member_order))
    # Container prefixes would artificially inflate unrelated name matches.
    left, right = (t.symbolic_path.rsplit(".", 1)[-1].casefold() for t in (old, new))
    if left and right:
        score += 0.30 * SequenceMatcher(None, left, right, autojunk=False).ratio()
    return round(score, 5)


def _renames(removed: dict[str, Tag], added: dict[str, Tag]):
    """Require a mutual, unambiguous best match. Hold ambiguous adds for review."""
    def group(tag):
        return (tag.platform, tag.unit_name, tuple(tag.folder_path), tag.container_name.casefold(),
                tag.container_kind, tag.canonical_type)

    # Without a shared address/comment, only a declaration-order gap <= 1
    # can reach the threshold. Avoid cross-products across large PLC exports.
    index = defaultdict(set)
    for key, tag in added.items():
        for clue in _evidence(tag):
            index[group(tag), clue].add(key)
        if tag.member_order is not None:
            index[group(tag), ("order", tag.member_order)].add(key)

    def consider(ranks, key, match, score):
        # Keep the strongest and the runner-up only.
        best, best_score, second = ranks.get(key, (None, 0, 0))
        if score > best_score:
            ranks[key] = match, score, best_score
        elif score > second:
            ranks[key] = best, best_score, score

    by_old, by_new = {}, {}
    for key, tag in removed.items():
        if not tag.container_name or tag.canonical_type == "Unknown":
            continue
        clues = list(_evidence(tag))
        if tag.member_order is not None:
            clues.extend(("order", tag.member_order + i) for i in (-1, 0, 1))
        choices = set()
        for clue in clues:
            choices.update(index.get((group(tag), clue), ()))
        for match in choices:
            score = _score(tag, added[match])
            if score >= 0.65:
                consider(by_old, key, match, score)
                consider(by_new, match, key, score)
    paired = {}
    for key, (match, score, second) in by_old.items():
        other, _, runner_up = by_new[match]
        if key == other and score - max(second, runner_up) >= 0.04:
            paired[key] = match, min(score, 1.0)
    return paired, set(by_new), set(by_old) - paired.keys()


class _Snapshot:
    """Look up channels by PLC identity or by path for legacy catalogues."""
    def __init__(self, channels: Iterable[Channel] | None):
        self.available = channels is not None
        self.by_key = {}
        self.by_path = {}
        self.reserved = {}
        self.disputed = set()
        self.channels = list(channels) if self.available else []
        for channel in self.channels:
            if channel.occupancy_only:
                self.reserved[channel.hmi_channel_path.casefold()] = channel
                # A partial match may veto an ADD. Never use it to infer
                # ownership, authorize a removal or map a nested UDT.
                parts = tuple(p.casefold() if isinstance(p, str) else p for p in channel.unresolved_parts)
                self.disputed.update(parts[i:] for i in range(len(parts) - 1) if isinstance(parts[i], str))
                continue
            for index, key in ((self.by_key, channel.canonical_key),
                               (self.by_path, channel.symbolic_path),
                               (self.by_path, channel.hmi_channel_path)):
                if key and index.setdefault(key.casefold(), channel) is not channel:
                    raise ValueError(f"HMI 快照存在重复绑定: {key}")

    def get(self, tag: Tag) -> Channel | None:
        return (self.reserved.get(tag.hmi_channel_path.casefold())
                or self.by_key.get(tag.canonical_key.casefold())
                or self.by_path.get(tag.hmi_channel_path.casefold())
                or self.by_path.get(tag.symbolic_path.casefold()))

    def disputed_add(self, tag):
        if not self.disputed:
            return False
        parts = []
        if tag.container_kind.casefold() in ("plc_tag_table", "tag_table", "tagtable"):
            parts.append(tag.container_name.casefold())
        for part in tag.symbol_parts:
            if isinstance(part, (list, tuple)):
                parts.extend(part)
            else:
                parts.append(part.casefold() if isinstance(part, str) else part)
        return tuple(parts) in self.disputed

    @staticmethod
    def invalid(tag: Tag, channel: Channel) -> str:
        if channel.occupancy_only:
            return "当前通道的 CPU 或软件单元归属未获核实"
        # Compare the identities reported by the *current* channel. A stale
        # numeric ID or alias in SQLite is never an identity constraint.
        if ((channel.canonical_key and channel.canonical_key.casefold() != tag.normalized_key)
                or channel.symbolic_path and tag.symbolic_path
                and channel.symbolic_path.casefold() != tag.symbolic_path.casefold()):
            return "触摸屏当前通道路径与 PLC 符号无法唯一对应，请核对设备绑定"
        if ((channel.hmi_var_id is None and tag.hmi_var_id is not None)
                or (channel.hmi_var_id is not None and (type(channel.hmi_var_id) is not int
                    or not 0 <= channel.hmi_var_id < 0xffffffff))
                or (not channel.hmi_var_name and tag.hmi_var_name)):
            return "当前通道缺少可核实的实时库变量编号或名称"
        return ""


def _access(old: Tag, new: Tag, channel: Channel | None, native: bool):
    """Return (reason, safe). A native direction never grants PLC privileges."""
    if channel and channel.rw_dir is not None and (
            type(channel.rw_dir) is not int or channel.rw_dir not in (0, 1, 2)):
        return "触摸屏当前通道方向无法核实", False
    native = (native and old.platform == "tia_portal" or
              old.platform == "inovance_ifa" and old.external_writable is False and old.rw_dir == 2)
    if new.external_writable is False and new.access in ("RW", "WO"):
        return "PLC 外部可写标记与读写权限不一致", False
    if (old.platform == "tia_portal" and old.access == "RO" and new.access in ("RW", "WO")
            and (new.external_writable is not True or new.external_accessible is not True)):
        return "PLC 未明确授予写权限，保留只读限制", False
    if old.access != new.access:
        return ("PLC 读写权限收紧或改变方向" if new.access != "RW" else "PLC 读写权限放宽"), True
    # A change in export completeness alone does not change MCGS direction.
    if old.external_writable is not None and new.external_writable is None:
        return "PLC 外部可写标记未核实", False
    if old.rw_dir is not None and new.rw_dir is not None and old.rw_dir != new.rw_dir:
        if not (native and old.access == new.access == "RO" and {old.rw_dir, new.rw_dir} == {0, 2}):
            return "通道方向变更", new.rw_dir in (0, 1, 2)
    return "", False


def build_plan(baseline_tags: Iterable[Tag], plc_tags: Iterable[Tag],
               hmi_channels: Iterable[Channel] | None = None, *, binding_id: str = "",
               policy: str = "option_a", s7plus_direction_policy: str = "native",
               run_id: str = "", allow_hash_fallback: bool = False,
               defer_naming: bool = False, binding=None) -> SyncPlan:
    if policy not in ("option_a", "option_b") or s7plus_direction_policy not in ("native", "tia"):
        raise ValueError("未知的同步策略或方向策略")
    baseline, plc = _index(baseline_tags), _index(plc_tags)
    hmi = _Snapshot(hmi_channels)
    invalid = {}
    if hmi.available:
        # A complete device inventory replaces historical target fields
        # BEFORE rename pairing and name allocation. Absence on both sides
        # calls for no native operation. A missing live PLC channel is ADD.
        for key, old in list(baseline.items()):
            ch = hmi.get(old)
            if ch is None:
                del baseline[key]
                if key in plc and old.alias_locked:
                    plc[key] = replace(plc[key], alias_locked=True, hmi_var_name=old.hmi_var_name)
                continue
            reason = hmi.invalid(old, ch)
            if reason:
                invalid[key] = reason
                continue
            baseline[key] = live_tag(old, ch, native=s7plus_direction_policy == "native")
        for key in plc.keys() - baseline.keys():
            tag = plc[key]
            ch = hmi.get(tag)
            if (ch and ch.hmi_var_name and ch.hmi_var_id is not None
                    and ch.mcgs_kind in (1, 2, 3) and not hmi.invalid(tag, ch)):
                baseline[key] = live_tag(tag, ch, native=s7plus_direction_policy == "native")
    # Missing documentation (notably a compiled iFA image) is not an
    # instruction to clear the database. Carry the observed note forward
    # even if a simultaneous type/access change is written.
    for key in baseline.keys() & plc.keys():
        new, old = plc[key], baseline[key]
        channel = hmi.get(old)
        if not new.comment_available:
            note = old.comment if channel is None or channel.comment is None else channel.comment
            plc[key] = replace(new, comment=note, content_hash="")
            baseline[key] = replace(old, comment=note, content_hash="")
    added = {k: t for k, t in plc.items() if k not in baseline and _eligible(t) and not hmi.disputed_add(t)}
    removed = {k: t for k, t in baseline.items() if k not in plc}
    pairs, suspects, ambiguous = _renames({k: t for k, t in removed.items() if k not in invalid}, added)
    items = []

    def emit(action, old, new, reason, *, safe=False, score=1.0):
        tag = new or old
        ch = hmi.get(old or new)
        # The rename preimage is immutable, even when the default action
        # cascades to the HMI variable. Allocate only genuinely new rows.
        name = (old and old.hmi_var_name) or (ch and ch.hmi_var_name) or ""
        is_locked = bool((old and old.alias_locked) or (ch and ch.alias_locked))
        needs_check = action in (Action.DELETE, Action.VISIBILITY_REVOKED, Action.RENAME_CANDIDATE)
        if action == Action.RENAME_CANDIDATE:
            reason += ("，别名已锁定，保留当前实时库名称" if is_locked else
                       "，默认同步修改通道和实时库变量名")
            safe = True
        references = ch.references if ch else (None if needs_check else [])
        if old:
            preserves_identity = (action == Action.UPDATE_METADATA or
                                  action in (Action.UPDATE_ACCESS, Action.UPDATE_TYPE) and new
                                  and old.mcgs_kind == new.mcgs_kind)
            eligible = action == Action.UPDATE_METADATA or ch is not None and (preserves_identity or references == [])
            safe = safe and eligible and not protected_name(name)
        items.append(DiffItem(
            item_id=f"diff_{len(items) + 1:03d}", action=action,
            execution_tier="auto_apply" if safe and policy == "option_a" else "require_confirm",
            canonical_key=tag.canonical_key, symbolic_path=tag.symbolic_path,
            old_key=old.canonical_key if old else None,
            old_symbolic_path=old.symbolic_path if old else None,
            hmi_var_name=name, hmi_var_id=old.hmi_var_id if old else None, alias_locked=is_locked,
            old_type=old.canonical_type if old else None, new_type=new.canonical_type if new else None,
            old_comment=old.comment if old else "", new_comment=new.comment if new else "",
            old_access=old.access if old else None, new_access=new.access if new else None,
            confidence=score, requires_reference_check=needs_check,
            hmi_references=list(references) if references is not None else None,
            blocked_by_references=bool(references), reason=reason,
            old_tag=old, new_tag=new))

    for key in sorted(baseline):
        old, new = baseline[key], plc.get(key)
        channel = hmi.get(old)
        drift = invalid.get(key)
        if drift:
            emit(Action.CONFLICT_HMI_DRIFT, old, new, drift)
        elif key in pairs and not hmi.get(added[pairs[key][0]]):
            match, score = pairs[key]
            emit(Action.RENAME_CANDIDATE, old, added.pop(match), "同容器成员疑似重命名", score=score)
        elif not new:
            uncertain = key in ambiguous or key in pairs
            emit(Action.DELETE, old, None, "存在未确定的重命名候选" if uncertain else "PLC 变量已删除",
                 safe=not uncertain)
        elif not _visible(new):
            emit(Action.VISIBILITY_REVOKED, old, new, "PLC 已取消外部访问或可见性", safe=True)
        elif (old.canonical_type, old.mcgs_kind, old.string_length) != (
                new.canonical_type, new.mcgs_kind, new.string_length):
            emit(Action.UPDATE_TYPE, old, new, "变量类型、MCGS 对象类型或字符串长度改变", safe=_eligible(new))
        elif new.eligibility == "pending_validation":
            emit(Action.CONFLICT_HMI_DRIFT, old, new, "PLC 信息待验证，无法确认当前 HMI 绑定")
        elif not _eligible(new):
            emit(Action.VISIBILITY_REVOKED, old, new, "变量不再符合选点条件，请核对过滤范围")
        elif old.symbolic_path != new.symbolic_path:
            emit(Action.RENAME_CANDIDATE, old, new, "同一规范键的符号路径改变")
        else:
            reason, safe = _access(old, new, channel, s7plus_direction_policy == "native")
            if reason:
                emit(Action.UPDATE_ACCESS, old, new, reason, safe=safe)
            # MCGS persists the selected comment, not the PLC locale dictionary.
            elif old.comment != new.comment:
                emit(Action.UPDATE_METADATA, old, new, "PLC 注释更新", safe=True)

    recorded = {t.hmi_channel_path.casefold() for t in baseline.values()}
    for path, ch in hmi.reserved.items():
        if ch.native_scope in ("unknown", "unresolved") and path not in recorded:
            old = Tag(canonical_key=ch.canonical_key, symbolic_path=ch.symbolic_path,
                      hmi_channel_path=ch.hmi_channel_path, hmi_var_id=ch.hmi_var_id, hmi_var_name=ch.hmi_var_name)
            emit(Action.CONFLICT_HMI_DRIFT, old, None, "无法确认 CPU、软件单元或分组归属，禁止据此清理")
    for key in sorted(added):
        tag = added[key]
        if hmi.get(tag):
            emit(Action.CONFLICT_HMI_DRIFT, None, tag, "当前通道存在，但无法核实唯一的实时库变量绑定")
            continue
        reason = "存在多个或冲突的重命名候选" if key in suspects else "PLC 新增合规变量"
        emit(Action.ADD, None, tag, reason, safe=key not in suspects)

    if hmi.available:
        bound = defaultdict(set)
        protected = {c.hmi_var_id for c in hmi.reserved.values() if c.hmi_var_id is not None}
        if protected:
            items = [replace(i, action=Action.CONFLICT_HMI_DRIFT, cleanup_mode="review_only",
                             execution_tier="require_confirm", reason="其他 CPU 或未核实的分组仍占用该变量")
                     if i.hmi_var_id in protected and i.action != Action.CONFLICT_HMI_DRIFT else i for i in items]
        for ch in hmi.channels:
            if ch.hmi_var_id is not None:
                bound[ch.hmi_var_id].add(ch.hmi_channel_path or ch.symbolic_path)
        retired = defaultdict(set)
        for item in items:
            if (item.action in (Action.DELETE, Action.VISIBILITY_REVOKED)
                    and item.old_tag.normalized_key not in ambiguous and item.old_tag.normalized_key not in pairs
                    and (not item.new_tag or not _visible(item.new_tag)
                         and item.new_tag.eligibility != "pending_validation")):
                retired[item.hmi_var_id].add(item.old_tag.hmi_channel_path or item.old_tag.symbolic_path)
        items = [replace(i, cleanup_mode="review_only", execution_tier="require_confirm",
                         reason="共享变量仍有存活、未核实或未经授权的通道，不能整组删除")
                 if i.action in (Action.DELETE, Action.VISIBILITY_REVOKED) and len(bound[i.hmi_var_id]) > 1
                 and retired[i.hmi_var_id] != bound[i.hmi_var_id] else i for i in items]
    plan = SyncPlan(run_id=run_id, binding_id=binding_id, policy=policy, items=items)
    # Unified planning supplies its unbound ObjData names and explicit user
    # rules after the inventory join. Avoid allocating a preliminary alias.
    if defer_naming:
        return plan
    return protect_additions(name_plan_additions(
        plan, {}, existing=baseline.values(), hmi_channels=hmi.channels,
        allow_hash_fallback=allow_hash_fallback, preserve_source=True, binding=binding))
