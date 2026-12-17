"""Full Stu reads and proof-bound dispatch for an orchestrated native write."""
from __future__ import annotations

from collections import Counter, OrderedDict, defaultdict
from dataclasses import replace
from hashlib import file_digest
from pathlib import Path
from threading import Lock

from engine.core.hmi_reference_scanner import VariableReferenceReport, scan_hmi_references
from engine.core.comments import normalize_comment
from engine.core.naming import native_driver
from engine.core.reconciler import (HmiVariableRecord, _system, business_scanned, linked_channel_paths,
                                    validate_cleanup_references)
from engine.ir.models import DiffAction as Action
from . import mcgs_stu_bridge
from .mcgs_stu import StuBridge
from .mcgs_stu_cleanup import McgsStuCleanupBridge
from .mcgs_stu_freetag import McgsStuFreeTagBridge
from .stu_bindings import device_candidates
from .stu_delete_proof import device_edge, reference_identity, under_reference_path

_DELETES = {Action.DELETE, Action.VISIBILITY_REVOKED, Action.ORPHAN_HMI_VARIABLE}
_UPDATES = {Action.UPDATE_TYPE, Action.UPDATE_METADATA, Action.UPDATE_ACCESS}
_EDITS = _DELETES | _UPDATES | {Action.RENAME_CANDIDATE}
_REIMPORTS = {Action.UPDATE_TYPE, Action.UPDATE_ACCESS, Action.RENAME_CANDIDATE}
_HOT_REMOVALS = _DELETES | _REIMPORTS


def _references(binding, sha, *, warm=False):
    report = (scan_hmi_references(binding.hmi_project_path, warm_stu=True) if warm
              else scan_hmi_references(binding.hmi_project_path))
    if not sha or report.project_sha256 != sha:
        raise ValueError("引用扫描与设备清单前像不符")
    prefix = binding.hmi_device + ":"
    return {key: replace(value, device_channels=tuple(p.removeprefix(prefix) for p in value.device_channels))
            for key, value in report.variables.items()}


def business_edges(response, device, name, *, verified_binding, unique_leaf=False):
    """Subtract the proven owner edges, never a screen/strategy or sibling device."""
    state = response.get("before_reference", {})
    edges = response["registered_incoming_edges"]
    target = (state.get("target_linker") or "").casefold()
    owner = state.get("first_reference_linker") or ""
    if (not verified_binding or not state.get("status") or
            not (target == name.casefold() or target.endswith("." + name.casefold()))):
        return tuple(e["source"] for e in edges)
    hits = [e["source"] for e in edges if not (
        device_edge(e["source"], device, unique_leaf) and under_reference_path(e["target"], {target}))]
    # The first linker is another consumer if the graph omitted it. It never
    # proves ownership of another edge with the same leaf name.
    if owner and not any(e["source"].casefold() == owner.casefold() for e in edges) and (
            not hits or not device_edge(owner, device, unique_leaf)):
        hits.append(owner)
    return tuple(hits)


def _candidates(binding, tags, channels, variables, baseline=()):
    if binding.hmi_options.get("scan_references") is True:
        return [v for v in variables if not _system(v)]
    live = {t.normalized_key: t for t in tags if t.eligibility == "eligible"
            and t.external_visible is not False and t.external_accessible is not False}
    history = {t.normalized_key: t for t in baseline}
    bound, changed = set(), set()
    driver = native_driver(binding)
    native = driver == "siemens_s7plus" and binding.s7plus_direction_policy == "native"
    for ch in channels:
        bound.add(ch.hmi_var_id)
        if ch.occupancy_only:
            continue
        key = ch.canonical_key.casefold()
        tag, old = live.get(key), history.get(key)
        if not tag:
            changed.add(ch.hmi_var_id)
            continue
        cold_ro = (ch.rw_dir == 2 and tag.access == "RO" and tag.external_writable is not True and
                   (native or driver == "inovance_freetag" and old and old.rw_dir == 2
                    and tag.external_writable is False and old.external_writable is False))
        note = normalize_comment(ch.comment) if ch.comment is not None else old.comment if old else ""
        if ((old and any(getattr(old, k) != getattr(tag, k) for k in
                ("canonical_type", "mcgs_kind", "string_length", "access", "external_writable")))
                or (old and (old.hmi_var_id != ch.hmi_var_id or old.hmi_var_name != ch.hmi_var_name
                             or old.hmi_channel_path != ch.hmi_channel_path))
                or (ch.canonical_type and ch.canonical_type != tag.canonical_type)
                or (ch.mcgs_kind and tag.mcgs_kind and ch.mcgs_kind != tag.mcgs_kind)
                or (ch.string_length is not None and ch.string_length != tag.string_length)
                or (ch.access and ch.access != tag.access and not (cold_ro and ch.access == "RW"))
                or (tag.comment_available and (note != tag.comment or old and note != old.comment))
                or any(direction is not None and ch.rw_dir != direction and not (cold_ro and direction == 0)
                       for direction in (tag.rw_dir, old.rw_dir if old else None))):
            changed.add(ch.hmi_var_id)
    return [v for v in variables if not _system(v) and (v.var_id in changed or v.var_id not in bound)]


# Orchestrator fingerprints the file before and after the scan. Cache only
# immutable type and decoded owner proofs from that exact file, never live values,
# comments, references, session state or a previous PLC export.
_TYPE_CACHE = OrderedDict()
_TYPE_LOCK = Lock()


def _saved_types(binding, work, sha):
    key = (binding.hmi_project_path, sha, binding.hmi_device, str(binding.hmi_options.get("device_row", 1)),
           binding.hmi_driver, binding.plc_platform, binding.plc_cpu, str(binding.hmi_options.get("full_path")))
    with _TYPE_LOCK:
        if key in _TYPE_CACHE:
            _TYPE_CACHE.move_to_end(key)
            return _TYPE_CACHE[key]
    reader = McgsStuCleanupBridge(work_root=work, warm_read=True)
    inventory = reader.read_offline(replace(binding, hmi_mode="offline_mcs"))
    if not sha or inventory.receipt["project_sha256"] != sha:
        raise ValueError("核对原生类型时工程已改变，请重新扫描")
    saved = {c.hmi_channel_path: (c.hmi_var_id, c.hmi_var_name, c.mcgs_kind, c.canonical_type, c.string_length,
                                  c.native_cpu, c.native_root, c.native_scope)
             for c in inventory.channels}
    if len(saved) != len(inventory.channels):
        raise ValueError("已保存工程中存在重复通道，无法确认原生类型")
    with _TYPE_LOCK:
        _TYPE_CACHE[key] = saved
        if len(_TYPE_CACHE) > 4:
            _TYPE_CACHE.popitem(last=False)
    return saved


def _typed_online(binding, channels, baseline, work, sha, *, unsaved=False):
    """G2 reports data_type=1 for INT, REAL and TIME alike. An unchanged
    name/ID is not proof of the current subtype. FreeTag supplies a specific
    type except for shared code 6 and the capacity of strings.
    """
    history = {t.hmi_channel_path: t for t in baseline}
    occurrences = Counter(t.hmi_var_id for t in baseline if t.hmi_var_id is not None)
    saved = None
    merged = []
    for ch in channels:
        old = history.get(ch.hmi_channel_path)
        identity = (ch.hmi_var_id, ch.hmi_var_name, ch.mcgs_kind)
        kind, length = ch.canonical_type, ch.string_length
        if ch.rw_dir is not None and (type(ch.rw_dir) is not int or ch.rw_dir not in (0, 1, 2)):
            raise ValueError(f"无法核实通道读写方向 {ch.hmi_channel_path}")
        if not kind and ch.mcgs_kind == 1 and old and occurrences[ch.hmi_var_id] == 1 and (
                old.hmi_var_id, old.hmi_var_name, old.mcgs_kind) == identity:
            kind = "Bool"
        if unsaved and not kind:
            kind = "Bool" if ch.mcgs_kind == 1 else "Unknown"
        if not unsaved and ch.hmi_var_name and binding.hmi_project_path and (
                not kind or kind == "Unknown" or ch.mcgs_kind == 3 and length is None):
            if saved is None:
                saved = _saved_types(binding, work, sha)
            actual = saved.get(ch.hmi_channel_path)
            if (not actual or actual[:3] != identity
                    or kind and kind != "Unknown" and kind != actual[3]):
                raise ValueError(f"在线与已保存通道身份不一致，请先保存工程。{ch.hmi_channel_path}")
            kind, length = actual[3:5]
            if not kind or kind == "Unknown":
                raise ValueError(f"无法核实已保存通道的原生类型 {ch.hmi_channel_path}")
        merged.append(replace(ch, canonical_type=kind, string_length=length,
                              comment=None if ch.comment is None else normalize_comment(ch.comment),
                              access={0: "RO", 1: "WO", 2: "RW"}.get(ch.rw_dir, ch.access)))
    return merged


def _online_channels(binding, raw, work, sha, records):
    if native_driver(binding) == "inovance_freetag":
        # A fresh export may legitimately omit an old symbol. Validate its
        # replacement against the XML at write time, not while reading it.
        return McgsStuFreeTagBridge(work_root=work).read_online(binding, records=records)
    else:
        evidence = {}
        if raw and binding.hmi_project_path:
            # Resolve only after live dirty flags are known. Unsaved previews cannot
            # borrow ownership or retirement authority from the last saved file.
            evidence["saved_types"] = lambda: _saved_types(binding, work, sha)
        return mcgs_stu_bridge.read_online(binding, raw_root=raw, records=records, **evidence)


def _online(binding, raw, tags, work, sha, baseline):
    from contextlib import nullcontext
    from engine.core.sync_trace import current_scan, scan_trace
    records = []
    trace = current_scan()
    # Capture this read's complete native catalog even for standalone snapshots.
    # Never infer leaf uniqueness from a channel subset or from the first linker.
    with (nullcontext(trace) if trace and not trace.snapshot_complete else scan_trace(None)) as read:
        prior = read.preimage
        channels = _online_channels(binding, raw, work, sha, records)
        reference_path, unique_leaf = (), False
        if read.preimage and read.preimage is not prior:
            selected, (catalog, _) = read.preimage
            targets = device_candidates(catalog["devices"], selected.hmi_device, selected.hmi_options)
            if len(targets) == 1:
                reference_path, unique_leaf = reference_identity(catalog, targets[0])
    unsaved = any(r.get("unsaved_preview") for r in records)
    if trace:
        if trace.preimage:
            device, data = trace.preimage[1]
            unsaved |= device.get("device_doc_dirty") != 0 or data.get("data_module_dirty") != 0
        else:
            unsaved = True
        trace.hmi_preview |= unsaved
    channels = _typed_online(binding, channels, baseline, work, sha, unsaved=unsaved)
    variables = []
    for row in records:
        var = HmiVariableRecord(row["name"], row["native_id"], row["native_type"],
                                normalize_comment(row.get("comment")), row.get("is_system") is True)
        # Stu's data-catalog omits is_system on built-ins. Keep their IDs and
        # names in the inventory, but never query them as cleanup candidates.
        var.is_system = _system(var)
        variables.append(var)
    refs = {}
    if unsaved:
        # Disk types and reference graphs cannot attest an unsaved device.
        by_id = defaultdict(list)
        for channel in channels:
            by_id[channel.hmi_var_id].append(channel.hmi_channel_path)
        for var in variables:
            paths = tuple(by_id[var.var_id])
            var.bound_channels = paths
            refs[var.var_name.casefold()] = VariableReferenceReport(
                var.var_name, var.var_id, var.is_system, paths, (), False, ("在线工程尚未保存，仅供对比",))
        return channels, variables, refs
    candidates = _candidates(binding, tags, channels, variables, baseline)
    if candidates:
        if binding.hmi_project_path:
            # Read a copy of the saved file. The online graph alone cannot
            # establish orphan status or rule out a protected peer device.
            offline = replace(binding, hmi_mode="offline_mcs")
            reader = McgsStuCleanupBridge(work_root=work, warm_read=True)
            refs = _candidate_evidence(offline, reader, candidates, sha)
        bridge = StuBridge.from_binding(binding)
        bridge._warm_reads = True
        bound = defaultdict(list)
        for ch in channels:
            bound[ch.hmi_var_id, ch.hmi_var_name].append(ch.hmi_channel_path)
        for v in candidates:
            if v.mcgs_kind not in (1, 2, 3):
                continue
            key = v.var_name.casefold()
            static = refs.get(key)
            if static and (static.var_name != v.var_name or static.var_id != v.var_id):
                raise ValueError("在线与已保存的实时库对象身份不一致，请先保存工程")
            if static and static.is_system:
                v.is_system = True
                continue
            response = bridge.references(var_id=v.var_id, native_type=v.mcgs_kind, name=v.var_name)
            paths = bound.get((v.var_id, v.var_name))
            matched = bool(paths and static and Counter(paths) == Counter(static.device_channels))
            labels = business_edges(response, reference_path, v.var_name, verified_binding=matched,
                                    unique_leaf=unique_leaf)
            if static:
                v.bound_channels = tuple(static.device_channels)
                refs[key] = replace(static, external_references=tuple(dict.fromkeys(
                    (*static.external_references, *labels))))
            else:
                refs[key] = VariableReferenceReport(
                    v.var_name, v.var_id, v.is_system, (), labels, False, ("未核验全部设备通道",))
    return channels, variables, refs


def _supplement(refs, inventory, sha, *, allow_static=False, planning=False):
    """Merge independent evidence for the same identity, never discard a hit."""
    if inventory.receipt["project_sha256"] != sha:
        raise ValueError("复扫期间工程前像已变化")
    for key, proof in inventory.reference_map.items():
        primary = refs.get(key)
        if (primary is None or primary.var_name != proof["var_name"] or primary.var_id != proof["var_id"]
                or proof.get("project_sha256") != sha):
            raise ValueError("两次引用核验的对象身份、系统属性或设备绑定不一致")
        if primary.is_system or proof["is_system"] or Counter(proof["device_channels"]) != Counter(primary.device_channels):
            if not planning:
                raise ValueError("两次引用核验的系统属性或设备绑定不一致，禁止修改")
            # A protected peer must not block an unrelated safe ADD. The
            # selected commit always rechecks both inventories strictly.
            refs[key] = replace(primary, is_system=True, scan_complete=False,
                                uncovered_areas=("设备绑定受保护或不一致",))
            continue
        complete = business_scanned(proof)
        refs[key] = replace(primary, scan_complete=complete, uncovered_areas=() if complete else ("引用核验不足",),
                            external_references=tuple(dict.fromkeys(
                                (*primary.external_references, *proof["external_references"]))))


def _candidate_evidence(binding, reader, candidates, sha):
    if not candidates:
        return {}
    refs = _references(binding, sha, warm=True) if reader.warm_read else _references(binding, sha)
    names = [v.var_name for v in candidates if (r := refs.get(v.var_name.casefold()))
             and not r.is_system and not business_scanned(r)]
    if names:
        _supplement(refs, reader.read_offline(binding, reference_names=names), sha, planning=True)
    return refs


def snapshot_full(binding, raw, tags, sha, work, *, baseline=()):
    if raw and binding.plc_platform == "tia_portal":
        from .s7_cache import pin_capture_cpu
        binding = pin_capture_cpu(binding, raw)
    if binding.hmi_mode == "online_stu":
        return _online(binding, raw, tags, work, sha, baseline)
    reader = McgsStuCleanupBridge(work_root=work)
    channels, info = mcgs_stu_bridge.read_offline(binding, raw_root=raw, plc_tags=tags, inventory_reader=reader)
    variables = info.get("variables", [])
    if info.get("project_sha256", sha) != sha or any(c.hmi_var_name for c in channels) and not variables:
        raise ValueError("通道与实时库清单不完整或工程已变化")
    candidates = _candidates(binding, tags, channels, variables, baseline)
    refs = _candidate_evidence(binding, reader, candidates, sha)
    return channels, variables, refs


def _xml(context):
    if not context.get("xml_path") or not context.get("xml_sha256"):
        raise ValueError("缺少采集时的 FreeTag XML 证据")
    path = Path(context["xml_path"])
    with path.open("rb") as src:
        if file_digest(src, "sha256").hexdigest() != context["xml_sha256"]:
            raise ValueError("采集后 FreeTag XML 已变化")
    return path


def native_executor(binding, selected, modes, row, work, allow_static_cleanup):
    """Resolve preflight and commit to the same driver, proofs and selection."""
    mixed = binding.hmi_mode == "offline_mcs" and any(i.action in _EDITS for i in selected)
    freetag = native_driver(binding) == "inovance_freetag"
    if not selected or not (mixed or freetag):
        return None
    options = dict(expected_sha256=row["snapshot_sha256"], run_id=row["run_id"])
    if freetag and any(i.action not in _DELETES for i in selected):
        options["xml_path"] = _xml(row["context"])
    if mixed:
        bridge = McgsStuCleanupBridge(work_root=work)
        names = [i.hmi_var_name for i in selected if i.action in _EDITS]
        sha = row["snapshot_sha256"]
        inventory = bridge.read_offline(binding, reference_names=names)
        refs = _references(binding, sha)
        _supplement(refs, inventory, sha, allow_static=allow_static_cleanup)
        variables = {v.var_id: v for v in inventory.variables}
        channels = {c.hmi_channel_path: c for c in inventory.channels}
        ids = {v.var_name.casefold(): v.var_id for v in inventory.variables}
        peers = defaultdict(list)
        for ch in inventory.channels:
            for ident in {ch.hmi_var_id, ids.get(ch.hmi_var_name.casefold(), ch.hmi_var_id)}:
                peers[ident].append(ch)
        approved = []
        manual_ids = row.get("manual_item_ids", frozenset())
        for item in selected:
            manual = item.item_id in manual_ids
            if item.old_tag and any(c.occupancy_only for c in peers[item.old_tag.hmi_var_id]):
                raise ValueError("其他 CPU 或未知分组占用该变量，禁止自动或手动编辑")
            if item.action in _DELETES:
                if not item.old_tag or (not manual and (item.blocked_by_references or item.hmi_references)):
                    raise ValueError("有业务引用或缺少完整引用证据，禁止清理")
                orphan = item.action == Action.ORPHAN_HMI_VARIABLE
                ch = None if orphan else channels.get(item.old_tag.hmi_channel_path)
                if not orphan and ch is None:
                    raise ValueError("待删除通道已改变")
                var = variables.get(item.old_tag.hmi_var_id)
                linked = linked_channel_paths(var, peers[item.old_tag.hmi_var_id], manual=manual)
                approved_paths = item.approved_channel_paths
                if (len(linked) > 1 or approved_paths) and set(approved_paths) != set(linked):
                    raise ValueError("共享变量当前绑定与获准退役路径不同，禁止整组删除")
                validate_cleanup_references(var, ch, refs.get(item.hmi_var_name.casefold()), linked_paths=linked,
                                            manual=manual)
                item = replace(item, cleanup_mode="delete_variable" if orphan else "delete_channel_and_variable")
            elif item.action in _UPDATES:
                old = item.old_tag
                ch = channels.get(old.hmi_channel_path) if old else None
                var = variables.get(old.hmi_var_id)
                if (not ch or not var or var.is_system or ch.hmi_var_id != var.var_id
                        or var.var_id == inventory.receipt.get("status_variable_id")):
                    raise ValueError("变更项缺少原通道或变量受保护")
                if item.action != Action.UPDATE_METADATA and item.new_tag.mcgs_kind != old.mcgs_kind:
                    bound = linked_channel_paths(var, peers[old.hmi_var_id], manual=manual)
                    validate_cleanup_references(var, ch, refs.get(item.hmi_var_name.casefold()),
                                                bound_channels=bound, manual=manual)
            elif (item.action == Action.RENAME_CANDIDATE
                  and modes.get(item.item_id, "cascade_rename") == "cascade_rename"):
                old = item.old_tag
                ch = channels.get(old.hmi_channel_path) if old else None
                if not ch or item.alias_locked or old.alias_locked or ch.alias_locked:
                    raise ValueError("别名已锁定或缺少原通道，无法级联改名")
                try:
                    var = variables.get(old.hmi_var_id)
                    bound = linked_channel_paths(var, peers[old.hmi_var_id], manual=manual)
                    ref = refs.get(item.hmi_var_name.casefold())
                    if (item.hmi_references and not manual) or not ref or not ref.device_channels:
                        raise ValueError("存在引用或缺少绑定证据")
                    validate_cleanup_references(var, ch, ref, bound_channels=bound, manual=manual)
                except ValueError as error:
                    raise ValueError("该变量被画面/策略引用或缺少完整引用证据，请走在线模式级联改名"
                                     f"（data-rename-referenced）或先核对引用。{error}") from error
            approved.append(item)
        options.update(inventory=inventory, reference_map=refs, rename_modes=modes, raw_root=row["raw_root"],
                       manual_item_ids=manual_ids)
        execute = bridge.execute_mixed
    else:
        bridge = McgsStuFreeTagBridge(work_root=work)
        execute = bridge.execute_online if binding.hmi_mode == "online_stu" else bridge.execute_offline
        if binding.hmi_mode == "online_stu" and row.get("rebind_targets"):
            options["reuse"] = row["rebind_targets"]
        approved = selected

    def submit(*, dry_run, backup=None, rotated_at_close=False):
        if options.get("xml_path"):
            _xml(row["context"])
        if dry_run and freetag and binding.hmi_mode == "online_stu" and row.get("retiring_channels"):
            return execute(binding, approved, dry_run=True, retiring_channels=row["retiring_channels"], **options)
        if rotated_at_close and mixed:
            return execute(binding, approved, dry_run=dry_run, backup=backup, rotated_at_close=True, **options)
        return execute(binding, approved, dry_run=dry_run, backup=backup, **options)

    return submit
