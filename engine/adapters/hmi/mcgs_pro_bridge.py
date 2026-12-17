"""McgsPro S7Plus channel additions and ObjData comments.

No attach or editor launch. Offline transactions build and independently export
a private candidate. Online transactions require an existing pinned scope and
use the Pro synchronizer's separate memory, flush, Root85 and readback stages.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace

if __name__ == "__main__":
    # The isolated interpreter deliberately excludes cwd and PYTHONPATH.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from engine.bridge_paths import _bundled_root
from engine.core.execution import writable
from engine.core.naming import channel_root, native_path, native_root, planned_name, pro_paths
from engine.adapters.hmi import mcgs_pro_comments as notes
from engine.adapters.hmi.tool_runner import bridge_command, bridge_transport
from engine.adapters.hmi.native_aliases import (
    PRO_LEGACY_REASON, check_online_budget, check_selection, exact_s7_plan,
)
from engine.adapters.hmi.driver_registry import classify_ui_driver, local_project_path
from engine.adapters.hmi.mcgs_stu import _add_name
from engine.adapters.hmi.mcgs_stu_bridge import (
    PROOFS, RealExecution, _check, _manifest, _match_catalog, _native_paths,
    _ps, _run, _sha, _skill_root, _driver_context, _verify_archive_driver, _tia_direction,
)
from engine.adapters.plc.simaticml import _skill
from engine.ir.models import DiffAction, HmiChannelSnapshot


def _path(value):
    path = local_project_path(value)
    _check(path.suffix.lower() == ".mcp" and stat.S_ISREG(path.lstat().st_mode)
           and path.stat().st_size > 0, "需要非空、常规的 McgsPro .MCP 工程")
    return path


def _binding(binding, mode):
    _check(binding.hmi_platform == "mcgs_pro" and binding.hmi_mode == mode
           and binding.plc_platform == "tia_portal" and binding.s7plus_direction_policy in ("native", "tia"),
           f"需要明确的 TIA → McgsPro {mode} 绑定")
    writable(binding, required=True)
    if mode == "offline_mcp":
        from engine.adapters.hmi.auto_route import assert_offline_available
        assert_offline_available(binding)
    return _path(binding.hmi_project_path)


def _check_backup(target, sha, backup, *, online=False):
    """Check the actual rollback snapshot and its optional sidecar, again just before publication."""
    from engine.core.rollback import verify_backup

    _check(_path(target) == target, "MCP 目标不符")
    return verify_backup(target, sha, backup, online=online)


def _publish(target, candidate, before, after, backup):
    _check(before != after and _sha(_path(candidate)) == after, "候选 MCP 摘要异常或无增量")
    with tempfile.TemporaryDirectory(prefix=".pro-publish-", dir=target.parent) as folder:
        staged = Path(folder) / target.name
        with candidate.open("rb") as src, staged.open("xb") as dest:
            shutil.copyfileobj(src, dest)
            dest.flush()
            os.fsync(dest.fileno())
        _check(_sha(staged) == after, "同卷暂存文件校验失败")
        _check_backup(target, before, backup)
        _check(not target.with_suffix(".ldb").exists(), "MCP 存在数据库锁，禁止离线置换")
        os.replace(staged, target)
    _check(_sha(target) == after, "MCP 发布后摘要不一致，请保留现场和独立备份")


def _baseline(native, path, label, sha):
    work = Path.cwd()
    base = _ps(work, "baseline", "-Project", path, "-Out", work / label)
    export = native.Export(base["export_directory"])
    _check(base["source_unchanged"] is True and base["sha256"] == sha == _sha(path) == export.index["sha256"]
           and base["project_family"] == export.index["project_family"] == "Pro"
           and base["table_count"] == len(export.fp["fingerprints"])
           and {"System", "WndDevice"} <= export.fp["fingerprints"].keys(),
           "MCP 前像、MCGSVER 家族或 工程表不匹配")
    return base, export


def _saved_members(payload, manifest=None, unresolved=()):
    """Recover original components from TLV 5, independently of the write plan."""
    from engine.adapters.hmi.s7_cache import _vendor, native_tree
    from mcs_device_s7plus import root_catalog
    from pro_s7plus_payload import verify_saved_tree

    cpu = payload.cpu
    digest = hashlib.sha256(payload.cache).hexdigest()
    with tempfile.TemporaryDirectory(prefix="pro-cpu-") as folder:
        cache = Path(folder) / "saved.aglink"
        cache.write_bytes(payload.cache)
        data, saved = native_tree(cache, digest, _vendor("mcgs_pro"), Path(folder) / "probe", cpu)
        _check(data == payload.cache, "Pro 保存缓存与独立回读的缓存不一致")
    moves = {}
    raw = root_catalog(saved, cpu)[0]
    pin = ((manifest or {}).get("provenance") or {}).get("aglink_cache_sha256")
    if pin == digest and unresolved:
        # Some trees use opaque type IDs instead of a fully qualified DB
        # name. Only an independently declared DB in this exact cache may
        # reproduce the projection, and the entire saved tree must match.
        members = {tuple(parts[2:]) for parts in raw.values() if parts[1].casefold() == "blocks"}
        projected = any(parts[1].casefold() == "blocks" and tuple(parts[2:]) not in members
                        for parts in unresolved)
    else:
        projected = False
    tree = verify_saved_tree(payload, saved, moves, manifest=manifest if projected else None)
    if projected:
        _check(moves, "Pro 保存树与清单投影不一致")
    if not moves:
        return {}
    own = root_catalog(tree, cpu)[0]
    reverse = _source_paths(raw, own, moves)
    return {dst: raw[src] for dst, src in reverse.items() if src != dst}


def _read_export(export, codec, request, manifest):
    from pro_s7plus_sync import verify_cpu
    import native_tool as native

    row = request["row"]
    wd = export.blob("WndDevice", row, "lbObjects")
    od = export.blob("System", "ObjData", "lbContext")
    doc = codec.checked_archive(wd, project_family="Pro")
    doc.select(request["device"], request.get("identity"))
    leaf = doc.target()
    _verify_archive_driver(request, leaf.ui_path.value)
    payload = doc.require_selection_source()
    if request.get("cpu"):
        payload.select_cpu(request["cpu"].split("/")[-1])
    verify_cpu(payload, payload.tree, manifest)
    cpu = payload.cpu
    stats = doc.s7plus_audit(od)
    identity = dict(path=stats["device_path"], uid=stats["device_uid"])
    _check(_target_ok(identity, request["device"]) and identity["uid"] == leaf.ui_path.value
           and (not request["cpu"] or cpu.casefold() == request["cpu"].split("/")[-1].casefold())
           and (request.get("identity") is None or all(request["identity"][k] == v for k, v in identity.items()))
           and stats["project_family"] == "Pro" and stats["native_class"] == "CDevDll"
           and stats["roundtrip_equal"] is True and stats["scalar_indices_checked"] == len(leaf.channels),
           "Pro 设备路径、驱动、标量索引或 CPU 不符")
    version, objects = codec.checked_objdata(od, project_family="Pro")
    variables = notes.read_variables(native, od, objects)
    comments = {v["native_id"]: v["comment"] for v in variables}
    by_name = {obj.name.value: obj for obj in objects}
    from pro_s7plus_payload import table_manifest
    own_paths = codec.root_catalog(payload.tree, cpu)[0] if manifest else {}
    projected = table_manifest(manifest, own_paths) if manifest else None
    paths = _native_paths(codec, payload.tree, projected, cpu) if projected else {}
    # A named CPU can have the same flattened DB as an inferred CPU. Decode
    # only when needed for an unresolved own binding or the mandatory blank
    # project check. A sibling's channels never establish this CPU's paths.
    missing = []
    if projected and any(row.get("folder_path") for row in projected["tags"]):
        missing = [own_paths[path] for ch in leaf.channels
                   if (path := ch.plc_tag.value) in own_paths and path not in paths]
    if not payload.project_list[0].name or missing:
        saved_moves = _saved_members(payload, manifest, missing)
        if projected and saved_moves:
            _merge_saved_symbols(codec, projected, paths, saved_moves, own_paths)
    channels = []
    for ch in leaf.channels:
        tag = ch.plc_tag.value
        obj = by_name.get(ch.hmi_name.value)
        _check(not ch.hmi_name.value or obj and obj.kind == ch.obj_kind and
               (ch.obj_id == obj.id or (ch.obj_id, ch.lookup_field) == (0, 0)),
               "Pro 通道名称、对象 ID 或类型不匹配")
        channels.append(dict(symbolic_path=paths.get(tag, tag), hmi_channel_path=tag,
                             hmi_var_name=ch.hmi_name.value, hmi_var_id=obj.id if obj else None,
                             comment=comments[obj.id] if obj else None,
                             mcgs_kind=ch.obj_kind, references=None, rw_dir=None))
    receipt = dict(project_family="Pro", project_version=export.index["project_version"],
                   project_sha256=export.index["sha256"], table_count=len(export.fp["fingerprints"]), cpu=cpu, root_alias=payload.alias,
                   device_row=row, device_name=leaf.name.value, device_identity=identity, ui_path=leaf.ui_path.value,
                   native_class="CDevDll", channel_class="SChlInfo", channel_count=len(channels),
                   variable_count=len(objects), objdata_version=struct.unpack("<f", version)[0],
                   bound_count=stats["bound_objects_checked"], status_object_id=stats["status_object_id"],
                   scalar_indices_checked=stats["scalar_indices_checked"], roundtrip_equal=True,
                   bindings_sha256=stats["bindings_sha256"], wire_direction_field=None,
                   runtime_direction_verified=False)
    receipt["root_groups"] = [m.name for m in payload.tree.by_name()[cpu].members]
    result = dict(channels=channels, receipt=receipt)
    if request.get("inventory"):
        from pro_s7plus_sync import window_status
        status = window_status(export, od)
        for var in variables:
            if var["native_id"] in status:
                var["is_system"] = True
        result["variables"] = variables
    return result, doc, od


def _stage_rebindings(native, codec, doc, od, selected, *, target_alias=None):
    """Validate the original slots and stage only the simultaneous ObjData renames."""
    changes = {r["old_path"]: r for r in selected if r.get("old_path")}
    _check(len(changes) == sum(bool(r.get("old_path")) for r in selected), "同一原通道被重复选中")
    if not changes:
        return doc, od
    copy = doc.reparse(doc.original_blob)
    leaf = copy.target()
    owner = copy.require_selection_source()
    owner.verify_channels(leaf.channels)
    target_alias = target_alias or codec.select_root(owner.tree).name
    paths = codec._tree_paths(owner.tree)[0]
    _check(all(path in paths and paths[path][0] == target_alias for path in changes),
           "Pro 原改绑槽位不属于目标 CPU")
    from pro_s7plus_sync import check_status, status_objects
    check_status(status_objects([copy], codec.checked_objdata(od, project_family="Pro")[1]), selected)
    fmt = native.pro_format()
    raw = native.unwrapped(od)
    rows = fmt.variables(raw)
    indexed = {r["id"]: r for r in rows}
    _check(len(indexed) == len(rows) and fmt.pack_variables(rows) == raw, "Pro 变量 ID 重复或解码回环失败")
    slots, names = set(), {}
    for i, channel in enumerate(leaf.channels):
        entry = changes.get(channel.plc_tag.value)
        if not entry:
            continue
        ident, name = entry["id"], entry["alias"]
        old = indexed.get(ident)
        _check(old and old["name"] == entry["old_alias"] == channel.hmi_name.value
               and old["kind"] == channel.obj_kind == entry["kind"]
               and type(ident) is int and ident == channel.obj_id
               and notes.normalize_comment(old["note"]) == entry["before"]
               and not any(notes.protected_name(n) for n in (old["name"], name))
               and names.setdefault(ident, name) == name, "Pro 原通道与变量名称、类型、注释或 ID 不符")
        slots.add(i)
    _check(len(slots) == len(changes), "Pro 未能唯一匹配待改绑通道")
    changed_names = {indexed[ident]["name"].casefold(): name for ident, name in names.items()
                     if indexed[ident]["name"] != name}
    for sibling in copy.leaves():
        for i, channel in enumerate((sibling.status, *sibling.channels), -1):
            if sibling is leaf and i in slots:
                continue
            _check(channel.hmi_name.value.casefold() not in changed_names,
                   "Pro 设备状态或未选通道也使用该名称，请选择保留原名")
    for ident, name in names.items():
        indexed[ident]["name"] = name
    _check(len({r["name"].casefold() for r in rows}) == len(rows), "Pro 改名后变量重名")
    output = native.wrapped_like(od, fmt.pack_variables(rows))
    codec.checked_objdata(output, project_family="Pro")
    checked = fmt.variables(native.unwrapped(output))
    for row in checked:
        if row["id"] in names:
            _check(row["name"] == names[row["id"]], "Pro 实时库改名回读不符")
            source = indexed[row["id"]]["_text_source"]["name"]
            row["name"], row["_text_source"]["name"] = source[0], source
    _check(fmt.pack_variables(checked) == raw, "Pro 非目标变量字节发生变化")
    for i in slots:
        ch = leaf.channels[i]
        ch.hmi_name = replace(ch.hmi_name, value=names[ch.obj_id])
    staged = copy.reparse(copy.encode())
    staged.s7plus_audit(output)
    return staged, output


def _unique_comments(edits):
    seen = {}
    for entry in edits:
        key = entry["alias"].casefold()
        other = seen.setdefault(key, entry)
        _check(all(other.get(k) == entry.get(k) for k in ("kind", "comment", "before", "id")),
               "共享实时库变量的注释或类型不一致")
    return list(seen.values())


def _verify_allocations(offline, plan, leaf, moves, *, cpu=None, approved_cpu_rename=None):
    """Verify approved in-place replacements before checking the append-only delta."""
    from pro_device_archive import ProWndDeviceArchive
    from pro_s7plus_payload import ProDriverPayload
    from pro_s7plus_sync import check_native_directions, sibling_slots
    from mcs_device_s7plus import _tree_paths, checked_cpu_rename, plc_roots, select_root

    rows = plan["allocated_objects"]
    check_native_directions(rows)
    _check(type(plan["rebound_channel_count"]) is int and plan["rebound_channel_count"] == len(moves),
           "Pro 已审批的原位改绑数量不符")
    old = leaf.channels
    original = ProDriverPayload.parse(leaf.payload)
    original.verify_channels(old)
    stats = plan["before_stats"]
    after = ProWndDeviceArchive.parse(plan["new_wd_raw"]).select(identity=dict(
        path=stats["device_path"], indices=stats["device_indices"], uid=stats["device_uid"]))
    current = after.require_selection_source()
    slots = after.target().channels
    current.verify_channels(slots)
    root = select_root(current.tree, cpu or plan["selected_project_key"])
    # The postimage and its plan can agree on a swapped pair of aliases.
    # Anchor every saved display name to the original CPU, including empty roots.
    rename = checked_cpu_rename(original, current.cache, approved_cpu_rename, current.tree)
    _check(not rename or rename.new_cpu == root.type_name, "Pro 回读的 CPU 改名不属于所选目标")
    aliases = {m.type_name.casefold(): m.name for m in plc_roots(current.tree)}
    for prior in plc_roots(original.tree):
        key = rename.new_cpu if rename and prior.type_name == rename.old_cpu else prior.type_name
        _check(aliases.get(key.casefold()) == prior.name, "Pro 回读的 CPU 根别名与原始归属不符")
    before_parts, after_parts = _tree_paths(original.tree)[0], _tree_paths(current.tree)[0]
    _check(len(old) == stats["channel_count"] and len(slots) == plan["after_stats"]["channel_count"]
           and len(slots) >= len(old) and root.type_name == plan["selected_project_key"]
           and plan["root_aliases"] == {m.type_name: m.name for m in plc_roots(current.tree)}
           and all(path in before_parts and before_parts[path][0] == root.name for path in moves.values())
           and plan.get("retained_siblings") == sibling_slots(
               old, slots, original, current, root.type_name, before_parts, after_parts),
           "Pro 改绑原槽位或保留通道的 CPU 归属不符")
    for row in rows:
        index, path = row["ch_index"], row["path"]
        _check(type(index) is int and 0 <= index < len(slots) and path in after_parts
               and after_parts[path][0] == root.name and slots[index].plc_tag.value == path
               and slots[index].obj_id == row["objdata_id"] and slots[index].obj_kind == row["kind"]
               and slots[index].hmi_name.value == row["hmi_name"], "Pro 分配槽位与目标 CPU 或回读对象不符")
    retained = list(plan["retained_directions"])
    check_native_directions(retained)
    for row in retained:
        index = row["ch_index"]
        _check(type(index) is int and 0 <= index < len(old) and old[index].plc_tag.value == row["path"]
               and before_parts[row["path"]][0] == root.name and old[index].encode() == slots[index].encode(),
               "Pro 保留通道与原槽位不符")
    if not moves:
        return offline.verify_pro_plan(plan)
    additions, confirmed = [], set()
    for row in rows:
        path, index = row["path"], row["ch_index"]
        if path not in moves:
            additions.append(row)
            continue
        _check(type(index) is int and 0 <= index < len(old) and path not in confirmed
               and moves[path] == old[index].plc_tag.value and row["reused"] is True
               and row["objdata_id"] == old[index].obj_id and row["kind"] == old[index].obj_kind,
               "Pro 改绑目标与已审批的原路径、槽位、对象或类型不符")
        confirmed.add(path)
        retained.append(row)
    _check(confirmed == moves.keys(), "Pro 原位改绑缺少完整证据")
    # The standalone ADD checker expects one direction per pre-existing
    # index and a separate contiguous suffix. Keep the original plan intact.
    offline.verify_pro_plan(dict(plan, retained_directions=retained, allocated_objects=additions,
                                 rebound_channel_count=0))


def _source_paths(raw, projected, translations):
    """Invert a proven scalar projection within one selected CPU, never by suffix."""
    originals = {translations.get(path, path): path for path in raw}
    _check(len(originals) == len(raw) and originals.keys() == projected.keys(),
           "Pro 新树投影前后的 CPU 归属或通道对应不符")
    return originals


def _prepare_adds(native, codec, offline, export, doc, od, request, manifest):
    from s7plus_native_source import prepare_selection

    options = request["options"]
    receipt, cache = options.get("cache_receipt"), options.get("aglink_cache")
    _check(bool(receipt) != bool(cache), "请选择 cache_receipt 或已由清单固定摘要的 aglink_cache")
    source_hashes = native.s7plus_source_hashes(**options)
    attestation = native.check_s7plus_manifest_source(manifest, receipt, None, cache)
    leaf = doc.target()
    # A project stores the path from the machine where it was saved. Only
    # installations found locally or selected by the operator may supply code.
    from engine.adapters.hmi.s7_cache import _vendor
    vendor = _vendor("mcgs_pro").resolve(strict=True)
    wd = doc.original_blob
    selection = prepare_selection(wd_raw=wd, project_family="Pro", selector=doc.selector(leaf), work_dir=Path.cwd() / "symbols",
                                  cache_receipt=receipt, aglink_cache=cache, driver_dir=vendor,
                                  tia_plc=request["cpu"] or None, manifest=manifest,
                                  approved_cpu_rename=request.get("approved_cpu_rename"))
    digest = native.sha(selection.cache)
    origin = selection.provenance
    _check(attestation and source_hashes == native.s7plus_source_hashes(**options)
           and digest == origin["cache_sha256"], "授权缓存或回执在选点期间发生变化")
    if receipt:
        _check(origin["cache_receipt_sha256"] == source_hashes["cache_receipt"]
               and native.s7plus_snapshot_matches(manifest, origin["staged_project_pre_post_sha256"]),
               "TIA 快照与缓存回执不匹配")
    else:
        _check(digest == source_hashes["aglink_cache"] == manifest["provenance"]["aglink_cache_sha256"],
               "AGLink 缓存摘要不匹配")

    from pro_s7plus_payload import align_tree, table_manifest
    cpu = codec.selection_cpu(selection, manifest, request["cpu"] or None)
    raw = codec.root_catalog(selection.tree, cpu)[0]
    owner = doc.require_selection_source()
    rename = codec.checked_cpu_rename(owner, selection.cache, request.get("approved_cpu_rename"), selection.tree)
    translations = {}
    tree = align_tree(owner, selection.tree, translations, cpu=cpu, allow_rename=rename, retired=set(),
                      manifest=manifest, cache=selection.cache, provenance=origin)
    root = codec.select_root(tree, cpu)
    own_paths = codec.root_catalog(tree, cpu)[0]
    reverse = _source_paths(raw, own_paths, translations)
    projected = table_manifest(manifest, own_paths, translations or origin.get("projected_prefixes"),
                               cache=selection.cache, provenance=origin)
    paths = {symbol: path for path, symbol in _native_paths(codec, tree, projected, cpu).items()}
    wanted = {}
    for item in request["selected"]:
        tag = paths.get(item["symbol"])
        _check(tag and tag not in wanted, f"无法唯一定位原厂标签 {item['symbol']}")
        # The scan may retain the G2 folders, but always uses the device's
        # verified alias. Never accept another root with a matching suffix.
        source = ".".join((root.name, *raw[reverse[tag]][1:]))
        check_selection("mcgs_pro", leaf.name.value, tag, item["alias"],
                        item["locked"], item["reviewed_path"], source_path=source)
        wanted[tag] = item
    # The CLI path filter alone doesn't carry reviewed aliases into the planner.
    # Keep the driver's original tree/DTOs for the planner. It re-proves the
    # move against the byte-backed cache and translates the raw selection once.
    allocation_paths = {reverse[tag]: tag for tag in wanted}
    selection = replace(selection, channels=tuple(
        replace(ch, hmi_name=wanted[allocation_paths[ch.path]]["alias"]) if ch.path in allocation_paths else ch
        for ch in selection.channels))
    moves = {tag: item["old_path"] for tag, item in wanted.items() if item.get("old_path")}
    _, staged_od = _stage_rebindings(native, codec, doc, od, request["selected"], target_alias=root.name)
    plan = exact_s7_plan(codec, wd_raw=wd, od_raw=od, project_family="Pro",
                         rebindings={reverse[k]: v for k, v in moves.items()}, allocation_paths=allocation_paths,
                         renamed_od=staged_od if moves else None,
                         cpu=request["cpu"] or None, approved_cpu_rename=request.get("approved_cpu_rename"),
                         selector=doc.selector(leaf), selection=selection, reuse_existing_obj=True,
                         manifest=manifest, explicit_tags=list(allocation_paths), direction_policy=request["policy"])
    _verify_allocations(offline, plan, leaf, moves, cpu=cpu, approved_cpu_rename=request.get("approved_cpu_rename"))
    allocations = plan["allocated_objects"]
    _check(plan["project_family"] == "Pro" and plan["wire_direction_field"] is None
           and plan["rebound_channel_count"] == len(moves)
           and plan["added_channel_count"] + len(moves) == len(allocations) == len(wanted)
           and not plan.get("retired_channels") and plan["skipped_existing_count"] == 0 and {a["path"] for a in allocations} == wanted.keys(),
           "Pro 计划不符合精确增量新增范围")
    for a in allocations:
        item = wanted[a["path"]]
        a["symbol"] = item["symbol"]
        _check((not item.get("old_path") or a["objdata_id"] == item["id"])
               and (not a.get("reused") or item.get("old_path") or item["locked"])
               and a["hmi_name"] == item["alias"] and a["kind"] == item["kind"]
               and (item["writable"] or a["planned_access"] == 0)
               and (not item.get("write_only") or a["planned_access"] == a["native_access"] == 1),
               f"Pro 别名、类型或权限计划与选点不一致 {item['symbol']}")
    return plan, dict(source_attestation=attestation, aglink_sha256=digest, allocations=allocations)


def _prepare(native, codec, offline, export, doc, od, request, manifest, before):
    from pro_s7plus_sync import check_status, window_status
    wd = doc.original_blob
    edits = request["comments"].copy()
    existing = {c["hmi_channel_path"]: c for c in before["channels"]}
    status = window_status(export, od)
    check_status(status, edits + request["selected"])
    renamed = {item["id"] for item in request["selected"]
               if item.get("old_path") and item["alias"] != item["old_alias"]}
    if renamed:
        for table, key in export.rows:
            if table == "WndDevice" and key != request["row"]:
                other = codec.checked_archive(export.blob(table, key, "lbObjects"), project_family="Pro")
                _check(not any(c.obj_id in renamed for leaf in other.leaves() for c in leaf.channels),
                       "Pro 其他设备窗口使用该变量，请保留原名")
    for entry in edits:
        notes.check_channel(entry, existing.get(entry["path"]))
    if request["selected"]:
        plan, evidence = _prepare_adds(native, codec, offline, export, doc, od, request, manifest)
        requested = {x["symbol"]: x for x in request["selected"]}
        pristine = {r["native_id"]: r["comment"] for r in notes.read_variables(
            native, od, codec.checked_objdata(od, project_family="Pro")[1])}
        check_status(status, evidence["allocations"])
        for row in evidence["allocations"]:
            text = requested[row["symbol"]]["comment"]
            previous = notes.normalize_comment(pristine.get(row["objdata_id"], ""))
            if not text and row.get("reused") and not requested[row["symbol"]].get("old_path"):
                row["preserved_comment"] = previous
            elif text != previous:
                edits.append(dict(alias=row["hmi_name"], id=row["objdata_id"], kind=row["kind"],
                                  comment=text, before=previous))
    else:
        _check(edits and manifest, "没有已核实的 Pro 注释修改项")
        stats = doc.s7plus_audit(od)
        count = before["receipt"]["variable_count"]
        plan = dict(project_family="Pro", before_stats=stats, after_stats=stats, before_obj_count=count,
                    after_obj_count=count, added_channel_count=0, allocated_object_count=0,
                    new_od_raw=od, new_wd_raw=wd)
        evidence = dict(allocations=[], source_attestation="SimaticML")
    if edits:
        edits = _unique_comments(edits)
        requested_comments = {r["alias"].casefold(): r["comment"] for r in edits}
        for allocation in evidence["allocations"]:
            key = allocation["hmi_name"].casefold()
            if key in requested_comments:
                allocation["preserved_comment"] = requested_comments[key]
        amended = notes.set_notes(native, codec, plan["new_od_raw"], edits)
        candidate = doc.reparse(plan["new_wd_raw"])
        _check(candidate.s7plus_audit(amended) == plan["after_stats"], "Pro 注释改变了设备绑定")
        plan["new_od_raw"] = amended
        evidence.update(comment_count=len(edits), comment_inverse_exact=True)
    if not request["selected"]:
        _check(plan["new_wd_raw"] == wd and od != plan["new_od_raw"], "Pro 仅更新注释时变更范围不符")
    _check(window_status(export, plan["new_od_raw"]) == status, "Pro 通讯状态对象字节发生变化")
    evidence["objdata_changed"] = plan["new_od_raw"] != od
    evidence["comment_inverse_exact"] = True
    plan.update(project_version=export.index["project_version"],
                wnddevice_sha256=native.sha(plan["new_wd_raw"]), objdata_sha256=native.sha(plan["new_od_raw"]))
    patch = native.write_device_patch(export, request["row"], Path.cwd() / "patch", wd, od, plan,
                                      driver_family="siemens-s7plus")
    return Path(patch["manifest"]), plan, dict(evidence, direction_policy=request["policy"],
                                              proofs=plan.get("proofs", {}))


def _offline_worker(request):
    import native_tool as native
    import mcs_device_s7plus as codec
    import sync_plc_to_hmi_offline as offline
    from pro_s7plus_sync import protected, window_status

    work = Path.cwd()
    manifest = native.load(work / "source.json") if (work / "source.json").exists() else None
    source, sha = _path(request["project"]), request["sha"]
    if request["selected"] or request["comments"]:
        base, export = _baseline(native, source, "before", sha)
    else:
        from engine.adapters.hmi.jet_inventory import JetInventory
        export = JetInventory(source, sha, "Pro")
    before, doc, od = _read_export(export, codec, request, manifest)
    if not request["selected"] and not request["comments"]:
        before["receipt"]["reader"] = "jet4"
        return before
    patch, plan, evidence = _prepare(native, codec, offline, export, doc, od, request, manifest, before)
    delta = offline.siemens_expected_delta(patch, request["row"], sha)
    expected = {("System", "ObjData", "lbContext")} if evidence["objdata_changed"] else set()
    if request["selected"]:
        expected.add(("WndDevice", request["row"], "lbObjects"))
    _check(expected and set(delta) == expected, "Pro 设备与注释变更范围不符")
    out, dry = work / "candidate.MCP", request["dry_run"]
    applied = _ps(work, "apply", "-Project", base["snapshot"], "-Manifest", patch, "-Out", out,
                  *([] if dry else ["-Commit", "-ExportAfter", work / "committed"]))
    _check(applied["input_sha256"] == sha == _sha(source) and applied["preflight_passed"] is True
           and applied["committed"] is (not dry), "ACE 预检、事务或 MCP 摘要不符")
    evidence.update(preflight_passed=True, source_sha256=sha, committed=not dry)
    if dry:
        before["receipt"].update(evidence)
        return before

    after_sha = _sha(out)
    current, reread = _baseline(native, out, "independent", after_sha)
    audit = native.audit(reread)
    compare = _ps(work, "compare", "-Left", base["fingerprints"], "-Right", current["fingerprints"])
    _check(audit["supported_archives_roundtrip"] is True, "独立归档审计未通过")
    offline.verify_siemens_commit(expected=delta, device_row=request["row"], apply=applied, audit=audit,
                                   compare=compare, input_sha256=sha, output_sha256=after_sha, plan=plan)
    result, after, actual_od = _read_export(reread, codec, request, manifest)
    _check(window_status(export, od) == window_status(reread, actual_od)
           and actual_od == plan["new_od_raw"] and after.original_blob == plan["new_wd_raw"]
           and protected(doc, doc.require_selection_source()) == protected(after, after.require_selection_source())
           and [n.encode() for n in doc.leaves() if n is not doc.target()]
           == [n.encode() for n in after.leaves() if n is not after.target()],
           "Pro 非目标设备、状态或受保护配置发生字节变化")
    result["receipt"].update(evidence, changes=compare["changes"], independent_readback=True,
                             supported_archives_roundtrip=True, non_target_changed_bytes=0,
                             peer_device_count=len(doc.leaves()) - 1)
    return result


def _worker(work, request):
    return _run([sys.executable, "-I", "-B", "-X", "utf8", Path(__file__).resolve()],
                cwd=work, payload=json.dumps(request))


class _ProChannels(list):
    """Retain the verified display root even if no channel has been selected."""
    root_alias = None


def _channels(rows, root_alias=None, root_groups=()):
    result = _ProChannels(HmiChannelSnapshot(canonical_key="tia::" + r["symbolic_path"], **r) for r in rows)
    result.root_alias = root_alias
    result.root_groups = {}
    for group in root_groups:
        key = group.casefold()
        if key in ("blocks", "tags", "udts"):
            _check(result.root_groups.setdefault(key, group) == group, "Pro 原生根分组拼写冲突")
    _check(len({c.canonical_key.casefold() for c in result}) == len(result)
           and len({c.hmi_channel_path for c in result}) == len(result), "Pro 通道映射不唯一")
    return result


_REBINDS = {DiffAction.RENAME_CANDIDATE, DiffAction.UPDATE_ACCESS, DiffAction.UPDATE_TYPE}


def _offline(binding, work, target, sha, raw_root, items=(), dry_run=True, *, inventory=False):
    copy = work / "input.MCP"
    shutil.copyfile(target, copy)
    _check(_sha(copy) == sha, "复制 MCP 时工程已变化")
    if raw_root:
        manifest = _manifest(binding, raw_root, items, verify_cache=not items)
        _skill()[1].write_manifest(work / "source.json", manifest)
    options = binding.hmi_options
    row = str(options.get("device_row", 1))
    _check(row.isdecimal() and int(row) >= 0 and str(int(row)) == row, "无效的 WndDevice 行号")
    request = dict(project=str(copy), sha=sha, device=binding.hmi_device, row=row, cpu=binding.plc_cpu,
                   driver_context=_driver_context(binding),
                   approved_cpu_rename=options.get("approved_cpu_rename") if items else None,
                   identity=options.get("device_identity"), policy=binding.s7plus_direction_policy, dry_run=dry_run,
                   options={k: str(Path(options[k]).resolve(strict=True)) for k in ("cache_receipt", "aglink_cache")
                            if items and options.get(k)},
                   comments=[dict(symbol=i.symbolic_path, alias=i.hmi_var_name, id=i.hmi_var_id,
                                  path=i.old_tag.hmi_channel_path, kind=i.new_tag.mcgs_kind,
                                  before=notes.normalize_comment(i.old_comment), comment=notes.comment(i.new_tag.comment))
                             for i in items if i.action == DiffAction.UPDATE_METADATA],
                   selected=[dict(symbol=i.symbolic_path, alias=i.hmi_var_name, comment=notes.comment(i.new_tag.comment),
                                  locked=i.alias_locked, reviewed_path=i.native_channel_path,
                                  kind=i.new_tag.mcgs_kind,
                                  writable=_tia_direction(i.new_tag) != 0,
                                  write_only=i.new_tag.access == "WO",
                                  old_path=i.old_tag.hmi_channel_path if i.old_tag else "",
                                  old_alias=i.old_tag.hmi_var_name if i.old_tag else "",
                                  before=notes.normalize_comment(i.old_comment), id=i.hmi_var_id)
                             for i in items if i.action == DiffAction.ADD or i.action in _REBINDS])
    if inventory:
        request["inventory"] = True
    result = _worker(work, request)
    info = result["receipt"]
    if "ui_path" in info or "device_identity" in info:
        from engine.adapters.hmi.driver_registry import verify_ui_driver
        uid = info.get("device_identity", {}).get("uid", info.get("ui_path"))
        _check(info.get("ui_path", uid) == uid, "Pro 回执中的驱动路径与设备 UID 不一致")
        verify_ui_driver(binding, uid)
    _check(_sha(target) == sha and info["table_count"] >= 2 and info["device_row"] == row
           and info["project_family"] == "Pro" and info["native_class"] == "CDevDll"
           and (not binding.hmi_device or info["device_name"].casefold() == binding.hmi_device.casefold()
                or _target_ok(info.get("device_identity"), binding.hmi_device) and
                info["device_identity"]["path"][-1] == info["device_name"]) and info["roundtrip_equal"] is True
           and len(result["channels"]) == info["channel_count"] == info["scalar_indices_checked"]
           and (items and not dry_run or info["project_sha256"] == sha), "离线回读范围或 MCP 前像不符")
    info.update(simulated=False, native_compile_verified=False, execution_mode="offline_mcp")
    if inventory:
        info["variables"] = result["variables"]
    return _channels(result["channels"], info.get("root_alias"), info.get("root_groups", ())), info


def read_offline(binding, *, raw_root=None):
    """Return all user channels plus verified device and ObjData totals, excluding the status channel."""
    target = _binding(binding, "offline_mcp")
    with tempfile.TemporaryDirectory(prefix="pro-read-") as work:
        return _offline(binding, Path(work), target, _sha(target), raw_root)


def _upserts(items, channels, allocations, dry_run):
    indexed = {ch.hmi_channel_path: ch for ch in channels}
    by_name, by_symbol, by_path = {}, {}, {}
    for a in allocations:
        name, path = a["hmi_name"], a["path"]
        by_path[path] = a
        by_name.setdefault(name, []).append(a)
        key = ("tia::" + a["symbol"] if a.get("symbol") else
               indexed[path].canonical_key if path in indexed else None)
        if key:
            _check((name, key) not in by_symbol, "Pro 变量与符号分配重复")
            by_symbol[name, key] = a
    added = sum(i.action == DiffAction.ADD or i.action in _REBINDS for i in items)
    _check(len(indexed) == len(channels) and len(by_path) == len(allocations) == added, "Pro 实际新增范围不符")
    result, used = [], set()
    for item in items:
        tag = item.new_tag
        entry = by_symbol.get((item.hmi_var_name, tag.canonical_key)) or by_path.get(item.native_channel_path)
        candidates = by_name.get(item.hmi_var_name, ())
        if entry is None and len(candidates) == 1:
            entry = candidates[0]
        if item.action != DiffAction.UPDATE_METADATA:
            _check(entry and entry["hmi_name"] == item.hmi_var_name and entry["path"] not in used
                   and entry.get("symbol", tag.symbolic_path) == tag.symbolic_path, "Pro 分配与选中的符号或别名不符")
            used.add(entry["path"])
        if item.action in _REBINDS:
            _check(entry and entry["objdata_id"] == item.hmi_var_id, "Pro 改绑不能改变原变量 ID")
            if dry_run:
                old = indexed.get(item.old_tag.hmi_channel_path)
                _check(old and old.hmi_var_id == item.hmi_var_id and old.hmi_var_name == item.old_tag.hmi_var_name,
                       "Pro 改绑前像已变化")
                continue
        if item.action == DiffAction.UPDATE_METADATA:
            entry = dict(path=item.old_tag.hmi_channel_path, objdata_id=item.hmi_var_id, kind=tag.mcgs_kind)
        _check(entry and entry["kind"] == tag.mcgs_kind, "别名或类型不符")
        ch = indexed.get(entry["path"])
        if dry_run and item.action == DiffAction.ADD:
            _check(ch is None, "计划新增通道已存在")
            continue
        _check(ch and ch.canonical_key == tag.canonical_key and ch.hmi_var_name == item.hmi_var_name
               and ch.mcgs_kind == entry["kind"] and type(ch.hmi_var_id) is int
               and 0 <= ch.hmi_var_id < 0xffffffff and ch.hmi_var_id == entry["objdata_id"],
               f"原厂通道路径、类型或 ObjData 绑定与计划不符 {tag.symbolic_path}")
        _check(notes.normalize_comment(ch.comment) == notes.normalize_comment(item.old_comment if dry_run else entry.get("preserved_comment", tag.comment))
               and (ch.comment is not None or item.action == DiffAction.ADD and not tag.comment),
               f"Pro 注释回读不符 {tag.symbolic_path}")
        if dry_run:
            continue
        result.append(replace(tag, hmi_var_id=ch.hmi_var_id, hmi_var_name=ch.hmi_var_name,
                              comment=entry.get("preserved_comment", tag.comment),
                              alias_locked=item.alias_locked, hmi_channel_path=ch.hmi_channel_path, rw_dir=None))
    return result


def _execute_offline(binding, items, target, sha, raw_root, dry_run, backup):
    with tempfile.TemporaryDirectory(prefix="pro-patch-") as directory:
        work = Path(directory)
        channels, info = _offline(binding, work, target, sha, raw_root, items, dry_run)
        adding = any(i.action == DiffAction.ADD or i.action in _REBINDS for i in items)
        editing = any(i.action == DiffAction.UPDATE_METADATA or i.new_tag.comment for i in items)
        _check(info.get("preflight_passed") is True and info.get("committed") is (not dry_run)
               and info.get("source_sha256") == sha and info.get("source_attestation")
               and info.get("direction_policy") == binding.s7plus_direction_policy
               and (not editing or info.get("comment_inverse_exact") is True)
               and (not adding or all(info.get("proofs", {}).get(k) is True for k in PROOFS)), "Pro 补丁证明不完整")
        upserts = _upserts(items, channels, info["allocations"], dry_run)
        if not dry_run:
            changes = info.get("changes", [])
            expected = {("System", "ObjData", "lbContext")} if info.get("objdata_changed", True) else set()
            if adding:
                expected.add(("WndDevice", info["device_row"], "lbObjects"))
            _check(info.get("independent_readback") is True and info.get("supported_archives_roundtrip") is True
                   and type(info.get("non_target_changed_bytes")) is int and info["non_target_changed_bytes"] == 0
                   and len(changes) == len(expected) and all(c["action"] == "field_changed" for c in changes)
                   and {(c["table"], str(c["key"]), c["field"]) for c in changes} == expected,
                   "独立 工程表回读、非目标设备或字段审计未通过")
            from engine.adapters.hmi.auto_route import assert_offline_available
            assert_offline_available(binding)
            _publish(target, work / "candidate.MCP", sha, info["project_sha256"], backup)
        return channels, upserts, info


def execute_real(binding, items, *, rename_modes=None, dry_run, raw_root, expected_sha256, backup=None, run_id=None, runner=None):
    mode = binding.hmi_mode
    _check(mode in ("offline_mcp", "online_pro") and type(dry_run) is bool, "请显式指定 Pro 真实模式")
    target = _binding(binding, mode)
    _check(raw_root and _sha(target) == expected_sha256, "缺少采集证据或 MCP 前像发生变化")
    adds, details = [], []
    for item in items:
        tag = item.new_tag
        detail = dict(item_id=item.item_id, action=item.action.value, tag=item.symbolic_path,
                      var_name=item.hmi_var_name, accepted=False, simulated=False, dry_run=dry_run, rw_dir=None)
        details.append(detail)
        if ((item.action not in (DiffAction.ADD, DiffAction.UPDATE_METADATA)
             and not (mode == "offline_mcp" and item.action in _REBINDS))
                or item.action == DiffAction.ADD and (item.old_tag or item.requires_reference_check)
                or not tag or tag.eligibility != "eligible" or tag.external_visible is False
                or tag.external_accessible is False
                or tag.canonical_key != item.canonical_key or tag.symbolic_path != item.symbolic_path):
            detail["reason"] = "Pro 选点缺少有效的新符号，或当前桥接没有该操作的写入能力"
            continue
        notes.comment(tag.comment)
        if item.action == DiffAction.ADD:
            _add_name(binding, item, tag)
        elif item.action in _REBINDS:
            old = item.old_tag
            _check(old and old.hmi_channel_path and old.hmi_var_name and old.mcgs_kind == tag.mcgs_kind
                   and old.hmi_var_id == item.hmi_var_id and isinstance(item.hmi_var_id, int)
                   and not notes.protected_name(old.hmi_var_name), "Pro 改绑缺少原通道、ID 或同类变量")
            name = old.hmi_var_name
            if item.action == DiffAction.RENAME_CANDIDATE:
                cascade = (rename_modes or {}).get(item.item_id) == "cascade_rename"
                if cascade:
                    _check(not (item.alias_locked or old.alias_locked or item.blocked_by_references),
                           "请保留受保护或被引用的变量名称")
                    name = planned_name(binding, tag, root=channel_root([old]))
            detail["var_name"] = name
            item = replace(item, hmi_var_name=name, native_channel_path=item.native_channel_path
                           or native_path(binding, tag, channel_root([old])))
        else:
            notes.validate_item(item)
        detail["accepted"] = True
        adds.append(item)
    _check(len({d["item_id"] for d in details}) == len(details)
           and len({i.canonical_key.casefold() for i in adds}) == len(adds), "Pro 选点重复")
    info = dict(simulated=False, execution_mode=mode, native_compile_verified=False,
                project_sha256=expected_sha256, committed=False)
    channels, upserts = [], []
    if adds:
        if not dry_run:
            _check_backup(target, expected_sha256, backup, online=mode == "online_pro")
        if mode == "offline_mcp":
            channels, upserts, info = _execute_offline(binding, adds, target, expected_sha256, raw_root,
                                                       dry_run, backup)
        else:
            channels, upserts, info = _execute_online(binding, adds, target, expected_sha256, raw_root,
                                                      dry_run, backup, runner)
        for detail, tag in zip((d for d in details if d["accepted"]), upserts):
            detail.update(var_id=tag.hmi_var_id, tag=tag.hmi_channel_path)
    info.update(run_id=run_id, dry_run=dry_run)
    return RealExecution(channels, upserts, [], details, info)


def execute_offline(binding, items, *, raw_root, expected_sha256, dry_run=True, backup=None, run_id=None):
    _binding(binding, "offline_mcp")
    return execute_real(binding, items, dry_run=dry_run, raw_root=raw_root, expected_sha256=expected_sha256,
                        backup=backup, run_id=run_id)


def rollback_offline(binding, backup, *, expected_sha256, expected_bak_sha256=None):
    """Restore a known publication. Reject unrelated edits, including sidecar races."""
    from engine.core.rollback import restore_backup

    target = _binding(binding, "offline_mcp")
    manifest = Path(backup["manifest_path"])
    from engine.core.rollback import read_manifest
    record = read_manifest(manifest)
    _check(Path(record["source_path"]) == target and all(backup.get(k) == v for k, v in record.items())
           and backup.get("published_sha256", expected_sha256) == expected_sha256
           and not target.with_suffix(".ldb").exists()
           and _sha(target) == expected_sha256, "回滚记录、数据库锁或 MCP 发布后摘要不符")
    sidecar = target.with_name(target.name + ".bak")
    if record["bak_sha256"] is not None:
        _check(not sidecar.is_symlink() and _sha(sidecar) == (expected_bak_sha256 or record["bak_sha256"]),
               "MCP.bak 已变化，须先核对侧文件前像")
    result = restore_backup(manifest, expected_source=target, expected_record=backup,
                            expected_project_sha256=expected_sha256,
                            expected_bak_sha256=expected_bak_sha256 or record["bak_sha256"])
    _check(_sha(target) == result["sha256"] == record["source_sha256"]
           and (record["bak_sha256"] is None or _sha(sidecar) == record["bak_sha256"]),
           "MCP 或侧文件回滚后摘要不符")
    return result


def _device_rows(catalog):
    """Project only selectable Pro leaves, never expose raw device buffers."""
    devices = catalog.get("devices")
    _check(catalog.get("ok") is True and catalog.get("write_attempted") is False
           and catalog.get("module_id") == 1 and isinstance(devices, list)
           and catalog.get("node_count", len(devices)) == len(devices), "McgsPro 设备目录不完整")
    rows, seen = [], set()
    for node in devices:
        fields = node["native_fields"]
        name, ui, records = fields["name"], fields["uid"], fields["records"]
        path = node.get("path", [name])
        _check(isinstance(name, str) and name.strip() and isinstance(ui, str) and "\0" not in name + ui
               and isinstance(path, list) and path and all(isinstance(part, str) and part for part in path)
               and path[-1] == name == node.get("native_name", node.get("name")) and isinstance(records, list),
               "McgsPro 设备路径或通道记录无效")
        key = tuple(part.casefold() for part in path)
        _check(key not in seen, "McgsPro 设备路径重复")
        seen.add(key)
        if node.get("owned_child_completes"):
            continue
        rows.append(dict(name=name, ui_path=ui, full_path=list(path), count=len(records)))
    return rows


def _saved_status(project, sha):
    """Include status objects in saved WndDevice rows outside the live document."""
    from engine.adapters.hmi.jet_inventory import JetInventory
    from pro_s7plus_sync import window_status
    export = JetInventory(project, sha, "Pro")
    return window_status(export, export.blob("System", "ObjData", "lbContext"))


def _merge_saved_symbols(codec, manifest, matched, raw_members, paths):
    indexes = codec._index_manifest(manifest)
    for path, parts in raw_members.items():
        if path not in paths:
            continue
        candidates = codec._match_manifest(parts, *indexes)
        _check(len(candidates) <= 1, f"Pro 保存路径映射不唯一 {path}")
        if candidates:
            tag = candidates[0]["plc_tag"]
            _check(matched.setdefault(path, tag) == tag, f"Pro 保存路径与当前清单冲突 {path}")
    _check(len({v.casefold() for v in matched.values()}) == len(matched), "Pro 原生设备路径存在歧义")


def _project_selected_paths(owner, incoming, manifest, symbols, *, cache=None, evidence=None):
    """Match selected symbols against the incoming tree, with saved G2 spellings."""
    import mcs_device_s7plus as codec
    from pro_s7plus_payload import align_tree, table_manifest

    moves = {}
    tree = align_tree(owner, incoming, moves, cpu=owner.cpu, manifest=manifest, cache=cache,
                      provenance=evidence)
    root = codec.select_root(tree, codec.manifest_cpu_selector(manifest.get("plc"), owner.cpu))
    own = codec.root_catalog(tree, root.type_name)[0]
    projected = table_manifest(manifest, own, moves, cache=cache, provenance=evidence)
    paths = _native_paths(codec, tree, projected, root.type_name)
    raw = codec.root_catalog(incoming, root.type_name)[0]
    originals = _source_paths(raw, own, moves)
    requested = set(symbols)
    return {symbol: dict(path=path, raw=originals[path], project_key=root.type_name,
                         source_root=raw[originals[path]][0])
            for path, symbol in paths.items() if symbol in requested}


def _online_worker(request):
    """Use the installed native catalog join or cross-check one saved Root85 receipt without resubmitting."""
    from pro_s7plus_bridge import ProBridge as NativeBridge
    from pro_s7plus_persistence import _direct, check_actions
    from sync_plc_to_hmi_pro_s7plus import catalog

    project = _path(request["project"])
    if request["op"] == "verify_root85":
        raw = json.loads(Path(request["receipt"]).read_bytes())
        _check(_sha(request["receipt"]) == request["receipt_sha256"], "Root85 原始回执摘要不匹配")
        # The actual check_project already ran inside the synchronizer. Root85
        # may have compacted the MCP. Only the postimage is still on disk.
        [(summary, result, check)] = _direct(raw, check_actions(), project)
        before, after = check["state_before"], check["state_after"]
        diag = check["original_diagnostic_report"]
        sha = _sha(project)
        _check(summary["disk_sha256"] == request["saved_sha"] == before["project_sha256"]
               == check["project_sha256_before_worker"] and after["project_sha256"] == sha
               == check["project_sha256_after_worker"] and before["root"] == after["root"] == summary["root"]
               and all(Path(s["actual_project"]).resolve() == project and _zero(s["root_modified"])
                       for s in (before, after)) and _zero(summary["root_modified"])
               and check["bridge_flush_or_root_save_called"] is False
               and result["all_error_warning_records_covered"] is True
               and all(s["native_configuration_check_verified"] is True and s["root_save_requested"] is False
                       and s["native_configuration_check_passed"] is True
                       and s["native_configuration_check_completed"] is True
                       and _zero(s["native_configuration_check_return_int32"]) for s in (raw, result))
               and all(s["error_warning_counts_known"] is True and _zero(s["error_count"])
                       and type(s["warning_count"]) is int and s["warning_count"] == check["warning_count"]
                       for s in (raw, result, after))
               and diag["same_check_operation_verified"] is True and _zero(diag["error_count"])
               and diag["warning_count"] == check["warning_count"]
               and diag["source"] == "original-Root85-ObjectErrorDlg-completed-report",
               "Root85 前后根文档、工程摘要或同次原始诊断不匹配")
        return dict(project_sha256=sha, byte_length=project.stat().st_size,
                    project_sha256_before_worker=summary["disk_sha256"], native_check_passed=check["native_check_passed"],
                    error_count=check["error_count"], warning_count=check["warning_count"],
                    warnings=diag["all_native_rows"])
    catalog_only = request.get("catalog_only", False)
    _check(not catalog_only or request["op"] == "device-catalog", "无指纹模式仅支持只读设备发现")
    args = SimpleNamespace(scope_config=request["scope"], scope_sha256=request["pin"],
                           connection=None, timeout=180, catalog_only=catalog_only)
    report = dict(stages={}, ok=True, project=str(project), scope_sha256=request["pin"])
    bridge = NativeBridge(args, project, Path.cwd(), report)
    try:
        if request["op"] == "device-catalog":
            from sync_plc_to_hmi_pro_s7plus import selector
            catalog_row, = bridge.inspect("devices", [selector("device-catalog", module_id=1)], clean=False)
            report.update(rows=_device_rows(catalog_row), project_sha256_after=None if catalog_only else _sha(project),
                          catalog_only=catalog_only, write_attempted=False)
            return report
        bridge.capabilities(request.get("dry_run", True))
        report["stages"]["capabilities"]["engine_sha256"] = bridge.identity["engine_sha256"]
    except ValueError as exc:
        # Relay only a correlated first inspection. Never parse stderr or an error substring.
        if (request["op"] not in ("catalog", "device-catalog") or exc.args != ("PRO_OTHER_PROJECT",)
                or report.get("other_project") is not True or report.get("write_attempted") is not False):
            raise
        report.update(catalog_only=catalog_only, project_sha256_after=None if catalog_only else _sha(project))
        return report
    from pro_s7plus_sync import check_status
    status = _saved_status(project, bridge.expected_sha)
    if request["op"] == "comments":
        check_status(status, request["edits"])
        result = notes.run_online(bridge, request, report)
        _check(status == _saved_status(project, bridge.expected_sha), "Pro 注释后通讯状态对象字节发生变化")
        return result
    data = catalog(bridge, "catalog", request["device"], request["identity"])
    for ident, (name, _) in status.items():
        _check(name in data.variables and data.variables[name]["native_id"] == ident, "Pro 磁盘与内存通讯状态绑定不一致")
        data.variables[name]["is_system"] = True
    report["status_hashes"] = {str(k): hashlib.sha256(raw).hexdigest() for k, (_, raw) in status.items()}
    from pro_s7plus_payload import ProDriverPayload, plc_roots
    payload = ProDriverPayload.parse(bytes.fromhex(data.fields["driver_configuration_blob_hex"]))
    if request.get("cpu"):
        payload.select_cpu(request["cpu"].split("/")[-1])
    report["saved_members"] = _saved_members(payload) if not payload.project_list[0].name else {}
    paths = payload.scalar_paths()
    roots = {m.name: m.type_name for m in plc_roots(payload.tree)}
    owners = {".".join(parts): roots[parts[0]] for parts, node, _ in payload.tree.iter_members()
              if node is not None}
    _check(tuple(owners) == paths and len(data.channels) == len(payload.indices)
           and all(v["scalar_index"] == index and paths[index] == key
                   and v.get("project_key", owners[key]) == owners[key]
                   for (key, v), index in zip(data.channels.items(), payload.indices, strict=True))
           and _sha(project) == bridge.expected_sha, "Pro 当前目录索引、CPU 或工程前像异常")
    for path, row in data.channels.items():
        row["project_key"] = owners[path]
    if request.get("selection"):
        from engine.adapters.hmi.s7_cache import _vendor, native_tree
        source = request["selection"]
        with tempfile.TemporaryDirectory(prefix="pro-selection-") as folder:
            data_bytes, incoming = native_tree(Path(source["cache"]), source["sha"], _vendor("mcgs_pro"),
                                               Path(folder) / "probe", payload.cpu)
        _check(hashlib.sha256(data_bytes).hexdigest() == source["sha"], "Pro 新树缓存摘要不符")
        evidence = None
        if source.get("receipt"):
            from s7plus_native_source import _read_receipt
            _, evidence = _read_receipt(Path(source["receipt"]), None, Path(source["cache"]))
        report["incoming_paths"] = _project_selected_paths(payload, incoming, source["manifest"], source["symbols"],
                                                            cache=data_bytes, evidence=evidence)
        report["incoming_cache_sha256"] = source["sha"]
    report.update(target=data.target, channels=data.channels, variables=data.variables, available_paths=paths,
                  cpu=payload.cpu, root_alias=payload.alias, available_project_keys=owners,
                  root_aliases={key: alias for alias, key in roots.items()},
                  project_sha256_after=bridge.expected_sha)
    return report


def _target_ok(identity, device):
    return (isinstance(identity, dict) and {"path", "uid"} <= identity.keys()
            and isinstance(identity["path"], list) and identity["path"]
            and all(isinstance(x, str) and x for x in identity["path"])
            and (not device or device.casefold() in (identity["path"][-1].casefold(), "/".join(identity["path"]).casefold()))
            and isinstance(identity["uid"], str)
            and classify_ui_driver(identity["uid"]).driver_id == "siemens_s7plus")


def _zero(value):
    return type(value) is int and value == 0


def _check_root85(report):
    """Root85 is an independent request after root-flush, never inferred from successful saving."""
    stages = report["stages"]
    save, f4 = stages["save"], stages["root85"]
    raw = report["original_root85"]
    _check(save.get("root_save_verified") is True and f4.get("native_check_passed") is True
           and _zero(f4.get("error_count")) and type(f4.get("warning_count")) is int
           and isinstance(f4.get("warnings"), list) and len(f4["warnings"]) == f4["warning_count"]
           and all(row.get("severity") == "warning" for row in f4["warnings"])
           and save["project_sha256"] == f4["project_sha256_before_worker"]
           and f4["project_sha256"] == report["project_sha256_after"]
           and raw.get("kind") == "project-check-original-root85"
           and all(raw.get(key) is True for key in (
               "original_full_project_worker_called", "original_worker_call_entered", "original_worker_returned",
               "native_check_passed", "error_warning_counts_known", "all_error_warning_records_covered"))
           and _zero(raw.get("original_worker_return_int32")) and _zero(raw.get("error_count"))
           and type(raw.get("warning_count")) is int and raw["warning_count"] == f4["warning_count"]
           and type(raw["state_after"].get("root_compile_valid_raw")) is int
           and raw["state_after"]["root_compile_valid_raw"] == 1
           and raw["project_sha256_before_worker"] == save["project_sha256"]
           and raw["project_sha256_after_worker"] == f4["project_sha256"],
           "Pro 原厂 Root85 未通过 worker、compile-valid、错误计数或持久化校验")
    return f4


def _read_receipts(report, out, dry_run):
    """Correlate artifacts to this invocation only. The skill already checked each native preimage."""
    records = report["requests"]
    phases = [row["phase"] for row in records]
    required = ["capabilities", "plan"] + (["selected_plan"] if "selected_plan" in phases else [])
    required += [] if dry_run else ["import", "memory", "save", "root85", "saved"]
    _check(len(set(phases)) == len(phases) and [p for p in phases if p in required] == required
           and len({r["request_id"] for r in records}) == len(records), "Pro 缺少独立阶段或请求被重复提交")
    for record in records:
        phase = record["phase"]
        if dry_run:
            _check(record["op"] == "engineering-edit-inspect", "Pro 预检不能包含原生写入")
        if phase not in ("plan", "selected_plan", "import", "save", "root85"):
            continue
        path = out / (phase + ".receipt.json")
        _check(path == Path(record["receipt"]).resolve(strict=True) and not path.is_symlink()
               and _sha(path) == record["receipt_sha256"], f"Pro {phase} 回执不属于本次请求")
        receipt = json.loads(path.read_bytes())
        _check(receipt.get("ok") is True and receipt["request_id"] == record["request_id"]
               and receipt["queue_request_sha256"] == record["queue_request_sha256"]
               and receipt["engineering_delivery_scope_sha256"] == report["scope_sha256"]
               and Path(receipt["actual_project"]).resolve() == Path(report["project"]).resolve()
               and receipt.get("native_result_may_be_partial", False) is False
               and receipt.get("native_outcome_unknown", False) is False, f"Pro {phase} 回执身份或状态异常")
        if phase in ("plan", "selected_plan"):
            [row] = receipt["action_preimages"]
            _check(row["kind"] == "device-s7plus-plan" and receipt["write_attempted"] is False,
                   "Pro 计划并非只读")
            original = row["before"]
            _check(original.get("naming_conflicts", []) == original.get("unsupported_types", []) == []
                   and all(type(original[k]) is int and original[k] == len(original["channels"])
                           for k in ("selected_count", "requested_count") if k in original),
                   "Pro 原始计划存在冲突或遗漏选点")
            if phase == "plan" and "selected_plan" in phases:
                continue
            report["planned_channels"] = original["channels"]
            # Only the final authenticated plan can attest to the selected CPU.
            plan = report["stages"]["plan"]
            for key in ("root_aliases", "live_project_key", "selected_project_keys", "store_preflight"):
                _check(key not in plan or plan[key] == original.get(key), "Pro 根别名与原始计划回执不符")
                if key in original:
                    plan[key] = original[key]
        elif phase == "import":
            [row] = receipt["direct_action_results"]
            _check(row["action_id"] == "device-s7plus-import" and receipt["root_save_requested"] is False
                   and row["result"]["explicit_child_flushes_requested"] is False, "Pro 导入提前保存")
        elif phase == "root85":
            f4 = _worker(out, dict(op="verify_root85", project=report["project"], receipt=str(path),
                                   receipt_sha256=record["receipt_sha256"],
                                   saved_sha=report["stages"]["save"]["project_sha256"]))
            _check(f4 == report["stages"]["root85"], "Root85 原始结果与汇总不一致")
            report["original_root85"] = receipt["direct_action_results"][0]["result"]["actions"][0]["apply"]
    return report


class ProBridge:
    """Bound native client. A runner(command, **options) substitutes recorded receipts in tests."""

    SYNC = "sync-plc-online sync"
    CATALOG = "catalog"
    DEVICES = "device-catalog"
    COMMENTS = "data-edit"
    DRIVER = "siemens-s7plus"

    @classmethod
    def from_binding(cls, binding, runner=None, *, catalog_only=False):
        return cls(binding, runner=runner, catalog_only=catalog_only)

    def __init__(self, binding, *, runner=None, catalog_only=False):
        self.project = _binding(binding, "online_pro")
        self.binding = binding
        self.catalog_only = catalog_only
        self.expected_sha = None if catalog_only else _sha(self.project)
        self.device, self.cpu = binding.hmi_device, binding.plc_cpu
        self.policy = binding.s7plus_direction_policy
        opts = binding.hmi_options
        _check(not any(k in opts for k in ("resume_report", "activate_candidate", "no_compile", "no_save")),
               "Pro 不支持 Stu 恢复、激活或跳过保存及原厂检查")
        self.scope = Path(opts.get("scope_config") or "")
        self.pin = opts.get("scope_sha256")
        _check(self.scope.is_absolute() and isinstance(self.pin, str) and re.fullmatch("[0-9a-f]{64}", self.pin)
               and _sha(self.scope) == self.pin, "请提供已核验的 Pro scope_config 与 scope_sha256")
        self.identity = opts.get("device_identity")
        _check(self.identity is None or _target_ok(self.identity, self.device), "Pro 设备路径或 UID 无效")
        self._catalog_identity = None
        self._empty_root_aliases = None
        self.root_aliases = {}
        self.available_project_keys = {}
        self.capabilities = {}
        self._capability_editor = None
        self._status_hashes = None
        self.cache_receipt = Path(opts["cache_receipt"]).resolve(strict=True) if not catalog_only and opts.get("cache_receipt") else None
        self.cache = Path(opts["aglink_cache"]).resolve(strict=True) if not catalog_only and opts.get("aglink_cache") else None
        if self.cache_receipt and not self.cache:
            self.cache = (self.cache_receipt.parent / json.loads(
                self.cache_receipt.read_bytes())["cache"]["file"]).resolve(strict=True)
        self.cache_sha = _sha(self.cache) if self.cache else None
        self.batch_size = opts.get("batch_size", 2000)
        _check(type(self.batch_size) is int and 1 <= self.batch_size <= 0x7fffffff, "Pro 批大小必须为 32 位正整数")
        self.prepare = opts.get("prepare_empty_g2")
        if self.prepare is not None:
            _check(isinstance(self.prepare, str) and Path(self.prepare).is_absolute()
                   and Path(self.prepare) == self.project,
                   "prepare_empty_g2 需显式重复指定同一隔离副本绝对路径")
        self.evidence_dir = Path(opts.get("evidence_dir") or tempfile.gettempdir()).resolve()
        self.runner = runner or self._run
        self.last_evidence = self.editor = None
        self.uncertain = False

    def _long_engine(self):
        """The live catalog is mandatory. Disk selection and connection may only restrict it."""
        from .s7_cache import _local

        editor = self.editor
        engine = (editor or {}).get("engine_sha256")
        if not engine or not re.fullmatch("[0-9a-f]{64}", engine):
            return None
        bootstrap = editor["bridge_bootstrap_scope_sha256"]

        def matches(active, *, require_dll=False):
            if (active["sha256"] != engine or active["engine_scope_sha256"] != self.pin
                    or active["bootstrap_scope_sha256"] != bootstrap):
                return False
            if require_dll or "assembly" in active:
                dll = Path(active["assembly"])
                return (dll.is_absolute() and dll.suffix.lower() == ".dll"
                        and _sha(_local(dll)) == engine)
            return True

        try:
            raw = _local(self.scope).read_bytes()
            if hashlib.sha256(raw).hexdigest() != self.pin:
                return None
            scope = json.loads(raw)
            if not isinstance(scope, dict) or scope.get("engine_sha256", engine) != engine:
                return None
            if "runtime_root" in scope:
                root = Path(scope["runtime_root"])
                if not root.is_absolute() or not matches(
                        json.loads(_local(root / "active-engine.json").read_bytes()), require_dll=True):
                    return None
            options = self.binding.hmi_options
            if "connection" in options:
                path = Path(options["connection"])
                if not path.is_absolute():
                    return None
                conn = json.loads(_local(path).read_bytes())
                target = conn["target"]
                if (conn["family"] != "pro" or conn["status"] != "connected"
                        or Path(conn["scope_config"]) != self.scope or conn["scope_sha256"] != self.pin
                        or conn.get("engine_sha256", engine) != engine
                        or not matches(conn["active_engine"])
                        or target["pid"] != editor["process_id"]
                        or target["creation_filetime"] != editor["creation_filetime"]
                        or target["ui_thread"] != editor["native_thread_id"]):
                    return None
                if "queue_liveness" in conn:
                    probe = conn["queue_liveness"]
                    live = probe["receipt"]
                    if (probe["verified"] is not True or live["engine_sha256"] != engine
                            or live["engineering_delivery_scope_sha256"] != self.pin
                            or live["bridge_bootstrap_scope_sha256"] != bootstrap
                            or live["process_id"] != editor["process_id"]
                            or any(k in live and live[k] != editor[k] for k in
                                   ("creation_filetime", "native_thread_id", "editor_image_sha256"))):
                        return None
            return editor["engine_sha256"]
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return None

    def _check_names(self, tags):
        if check_online_budget("mcgs_pro", tags, engine_sha256=(self.editor or {}).get("engine_sha256"),
                               capabilities=getattr(self, "capabilities", {})):
            _check(self.editor == self._capability_editor and self._long_engine() is not None, PRO_LEGACY_REASON)

    def _pin_editor(self, folder):
        """Pass scope_for() a narrow connection pin, including on scope-only bindings."""
        editor = self.editor
        pin = dict(family="pro", status="connected", scope_config=str(self.scope), scope_sha256=self.pin,
                   target=dict(pid=editor["process_id"], ui_thread=editor["native_thread_id"],
                               creation_filetime=editor["creation_filetime"]),
                   active_engine=dict(sha256=editor["engine_sha256"], engine_scope_sha256=self.pin,
                                      bootstrap_scope_sha256=editor["bridge_bootstrap_scope_sha256"]))
        path = folder / "editor-pin.json"
        with path.open("x", encoding="utf-8") as output:
            json.dump(pin, output, ensure_ascii=False)
        return path

    def build_command(self, directory, *, dry_run=True, editor_pin=None):
        _check(type(dry_run) is bool and self.cache, "在线新增需要原厂 AGLink 缓存")
        folder = Path(directory).resolve()
        selection = (["--connection", str(editor_pin)] if editor_pin is not None
                     else ["--scope-config", str(self.scope)])
        device = ["--device=" + self.device] if self.device.startswith("-") else ["--device", self.device]
        argv = [*bridge_command(_skill_root()), "sync-plc-online", "sync", "--family", "pro",
                "--driver", self.DRIVER, *selection, "--scope-sha256", self.pin,
                "--project", str(self.project), *device, "--aglink-cache", str(self.cache),
                "--tags-file", str(folder / "tags.json"), "--out-dir", str(folder / "sync"),
                "--batch-size", str(self.batch_size), "--timeout", "180"]
        if self.cpu:
            argv += ["--tia-plc", self.cpu]
        if self.identity:
            argv += ["--device-path-file", str(folder / "identity.json")]
        if self.policy == "native":
            argv.extend(["--s7plus-direction-policy", "native"])
        if dry_run:
            argv.append("--dry-run")
        elif self.prepare:
            argv.extend(["--prepare-empty-g2", self.prepare])
        return argv

    def _run(self, command, *, tags=None, dry_run=True):
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(dir=self.evidence_dir, prefix="pro-online-")).resolve()
        self.last_evidence = folder
        if command == self.DEVICES:
            return _worker(folder, dict(op=command, project=str(self.project), scope=str(self.scope), pin=self.pin,
                                        catalog_only=self.catalog_only))
        if command == self.CATALOG:
            selection = dict(tags, cache=str(self.cache), sha=self.cache_sha,
                             receipt=str(self.cache_receipt) if self.cache_receipt else None) if tags else None
            return _worker(folder, dict(op="catalog", project=str(self.project), device=self.device, cpu=self.cpu,
                                        identity=self.identity, scope=str(self.scope), pin=self.pin, selection=selection))
        if command == self.COMMENTS:
            return _worker(folder, dict(op="comments", project=str(self.project), device=self.device,
                                        identity=self.identity, scope=str(self.scope), pin=self.pin,
                                        editor=self.editor, expected_sha=self.expected_sha, edits=tags, dry_run=dry_run))
        _check(command == self.SYNC, "未知的 Pro 操作")
        for filename, value in (("tags.json", tags), ("identity.json", self.identity)):
            (folder / filename).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        # The skill verifies the pinned session on its first read-only
        # capability request, before any preparation, import or save.
        editor_pin = self._pin_editor(folder) if self.editor else None
        argv = self.build_command(folder, dry_run=dry_run, editor_pin=editor_pin)
        env = dict(os.environ, TMP=str(folder), TEMP=str(folder), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        argv, _ = bridge_transport(argv, env)
        _check(_sha(self.scope) == self.pin and _sha(self.project) == self.expected_sha
               and _sha(self.cache) == self.cache_sha, "Pro scope、工程或 AGLink 在调用前变化")
        proc = subprocess.run(argv, cwd=folder, shell=False, capture_output=True, stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=3600,
                              env=env)
        if proc.stderr:
            (folder / "stderr.log").write_bytes(proc.stderr)
        out = folder / "sync"
        if proc.returncode:
            raise RuntimeError(f"Pro 同步未确认，请核对原请求，禁止重放 {out}")
        report = json.loads((out / "online_sync_report.json").read_bytes())
        _check(report == json.loads(proc.stdout), "Pro 同步回执与命令输出不符")
        return _read_receipts(report, out, dry_run)

    def _call(self, command, **options):
        _check(not self.catalog_only or command == self.DEVICES, "无指纹模式仅支持只读设备发现")
        if self.uncertain:
            raise RuntimeError("上次 Pro 请求未确认，请核对原请求 ID 和 SHA，禁止重放")
        self.uncertain = True
        before = None if self.catalog_only else _sha(self.project)
        _check(_sha(self.scope) == self.pin and before == self.expected_sha, "Pro scope 或工程前像已变化")
        connection = self.binding.hmi_options.get("connection") if self.editor is None else None
        pinned = Path(connection).read_bytes() if connection else None
        try:
            report = self.runner(command, **options)
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Pro 请求超时，禁止重放。请核对原请求 {self.last_evidence}") from exc
        _check(isinstance(report, dict) and report.get("ok") is True
               and report.get("native_outcome_unknown", False) is False
               and report.get("native_result_may_be_partial", False) is False
               and not report.get("errors") and not report.get("transport_state")
               and report.get("scope_sha256") == self.pin == _sha(self.scope)
               and report["project_sha256_before"] == before
               and (report.get("catalog_only") is True and report.get("write_attempted") is False
                    and report["project_sha256_after"] is None if self.catalog_only else
                    report.get("project_sha256_after") == _sha(self.project))
               and (command not in (self.DEVICES, self.CATALOG) or
                    report["project_sha256_after"] == before and report.get("write_attempted", False) is False),
               f"Pro 请求结果、scope 或工程身份不符，禁止重放 {self.last_evidence}")
        editor = report.get("editor")
        _check(isinstance(editor, dict) and all(type(editor.get(k)) is int and editor[k] > 0
                   for k in ("process_id", "creation_filetime", "native_thread_id"))
               and all(isinstance(editor.get(k), str) and re.fullmatch("[0-9a-f]{64}", editor[k]) for k in
                       ("engine_sha256", "editor_image_sha256", "bridge_bootstrap_scope_sha256"))
               and (self.editor is None or self.editor == editor), "Pro 进程或引擎身份发生变化")
        _check(isinstance(report.get("project"), str) and Path(report["project"]).is_absolute()
               and "\0" not in report["project"], "Pro 工程回执路径无效")
        other = report.get("other_project", False)
        actual = report.get("actual_project") if other else report["project"]
        _check(type(other) is bool and isinstance(actual, str) and Path(actual).is_absolute()
               and "\0" not in actual and ".." not in Path(actual).parts
               and (other or "actual_project" not in report or Path(report["actual_project"]) == Path(actual))
               and (not other or (Path(report["project"]) == self.project
               and report.get("write_attempted") is False and Path(actual) != self.project)),
               "Pro 实际工程回执不完整或矛盾")
        if Path(actual) != self.project:
            _check(command in (self.DEVICES, self.CATALOG) and self.editor is None, "Pro 工程在会话中发生变化")
            if connection:
                _check(Path(connection).read_bytes() == pinned, "Pro 连接回执在核验期间发生变化")
                receipt = json.loads(pinned)
                target = receipt["target"]
                _check(receipt["scope_sha256"] == self.pin and Path(receipt["scope_config"]) == self.scope
                       and all(type(target[k]) is int for k in ("pid", "creation_filetime"))
                       and target.get("ui_thread", editor["native_thread_id"]) == editor["native_thread_id"]
                       and (target["pid"], target["creation_filetime"]) ==
                       (editor["process_id"], editor["creation_filetime"]), "Pro 连接的 PID 或创建时间已变化")
            raise ValueError("PRO_OTHER_PROJECT")
        self.editor = dict(editor)
        self.expected_sha = report["project_sha256_after"]
        return report

    def device_catalog(self):
        r = self._call(self.DEVICES)
        _check(r["project_sha256_before"] == r["project_sha256_after"] and isinstance(r.get("rows"), list),
               "读取 McgsPro 设备目录时工程已变化")
        self.uncertain = False
        return r["project_sha256_after"], r["rows"]

    def catalog(self, *, selection=None):
        from engine.adapters.hmi.driver_registry import verify_ui_driver

        r = self._call(self.CATALOG, tags=selection) if selection else self._call(self.CATALOG)
        self.incoming_paths = r.get("incoming_paths")
        self.saved_members = r.get("saved_members") or {}
        if self.incoming_paths is not None:
            _check(selection and self.cache_sha and r.get("incoming_cache_sha256") == self.cache_sha
                   and isinstance(self.incoming_paths, dict), "Pro 新树与所选缓存不符")
        _check(self._status_hashes is None or r.get("status_hashes") == self._status_hashes,
               "Pro 独立回读的全局通讯状态对象发生变化")
        self._status_hashes = r.get("status_hashes")
        target = r["target"]
        self.capabilities = r.get("stages", {}).get("capabilities", {})
        self._capability_editor = dict(self.editor)
        self.root_aliases = dict(r.get("root_aliases") or {})
        if r.get("root_alias"):
            _check(self.root_aliases.get(r["cpu"], r["root_alias"]) == r["root_alias"], "Pro 当前 CPU 根别名冲突")
            self.root_aliases[r["cpu"]] = r["root_alias"]
        _check(all(isinstance(v, str) and v.strip() for v in (*self.root_aliases, *self.root_aliases.values()))
               and len({v.casefold() for v in self.root_aliases.values()}) == len(self.root_aliases)
               and len({k.casefold() for k in self.root_aliases}) == len(self.root_aliases),
               "Pro 根别名或 CPU 身份不唯一")
        _check(_target_ok(target, self.device) and (not self.identity or target == self.identity)
               and (not self.cpu or self.cpu.split("/")[-1].casefold() == r["cpu"].casefold()) and r["project_sha256_after"] == r["project_sha256_before"],
               "Pro 设备、CPU 或目录前像不符")
        verify_ui_driver(self.binding, target["uid"])
        self.identity = target
        self.cpu = self.cpu or r["cpu"]
        self.device = target["path"][-1]
        variables, records = r["variables"], r["channels"]
        self._existing_names = set(variables)
        _check(isinstance(variables, dict) and isinstance(records, dict)
               and len({v["native_id"] for v in variables.values()}) == len(variables)
               and all(name == v["name"].casefold() and type(v["native_id"]) is int
                       and 0 <= v["native_id"] < 0xffffffff and type(v["native_type"]) is int
                       for name, v in variables.items()), "Pro 变量目录不完整")
        scalars = set()
        rows = []
        for index, (tag, row) in enumerate(records.items()):
            name, var_id = row["var_name"], row["var_id"]
            var = variables.get(name.casefold())
            _check(tag and row["vector_index"] == row["ch_index"] == index
                   and type(row["scalar_index"]) is int and row["scalar_index"] >= 0
                   and row["scalar_index"] not in scalars and type(row["var_type"]) is int
                   and row["var_type"] in (1, 2, 3) and type(row["rw_dir"]) is int and row["rw_dir"] in (0, 1, 2)
                   and type(var_id) is int and ((not name and var_id == 0xffffffff)
                   or (var and var["native_id"] == var_id and var["native_type"] == row["var_type"]
                       and var["name"] == name)), f"Pro 在线目录索引、类型或绑定不符 {tag}")
            scalars.add(row["scalar_index"])
            rows.append(dict(hmi_channel_path=tag, symbolic_path=tag, hmi_var_name=name,
                             hmi_var_id=var_id if name else None, mcgs_kind=row["var_type"],
                             comment=var.get("comment") if var else None,
                             references=None, rw_dir=None))
        self.available_paths = r.get("available_paths", list(records))
        self.available_project_keys = r.get("available_project_keys", {})
        if "available_project_keys" in r:
            owners = self.available_project_keys
            _check(isinstance(owners, dict) and set(owners) == set(self.available_paths)
                   and len({path.casefold() for path in self.available_paths}) == len(self.available_paths)
                   and all(key in self.root_aliases and native_root(path, owner=self.root_aliases[key])
                           for path, key in owners.items())
                   and all(row["scalar_index"] < len(self.available_paths)
                           and self.available_paths[row["scalar_index"]] == path
                           and row.get("project_key") == owners[path] for path, row in records.items()),
                   "Pro 原生标量、通道与 CPU 归属不符")
        elif any("project_key" in row for row in records.values()):
            _check(all(row.get("project_key") in self.root_aliases
                       and native_root(path, owner=self.root_aliases[row["project_key"]])
                       for path, row in records.items()), "Pro 通道 CPU 归属不完整")
            self.available_project_keys = {path: row["project_key"] for path, row in records.items()}
        self._empty_root_aliases = None
        if self.cache_sha and not rows:
            _check(isinstance(r["cpu"], str) and r["cpu"].strip(), "Pro 空设备缺少已核实的 CPU 身份")
            alias = self.root_aliases.get(r["cpu"]) or next((native_root(path)
                     for path in self.available_paths if "." in path), r["cpu"])
            _check(isinstance(alias, str) and alias.strip(), "Pro 空设备根别名无效")
            self._empty_root_aliases = self.root_aliases or {r["cpu"]: alias}
        self._catalog_identity = (tuple(target["path"]), target["uid"])
        self.uncertain = False
        return rows, variables, records

    def comments(self, edits, *, dry_run):
        for edit in edits:
            notes.comment(edit["comment"])
        _check(edits and self.editor and self.identity and self._catalog_identity ==
               (tuple(self.identity["path"]), self.identity["uid"]), "Pro 注释修改须先核对同会话设备目录")
        self._check_names([{"var_name": edit["alias"]} for edit in edits])
        report = self._call(self.COMMENTS, tags=edits, dry_run=dry_run)
        stages = report["stages"]
        _check(report.get("target") == self.identity and report.get("dry_run") is dry_run
               and report.get("committed") is (not dry_run) and report.get("comment_plan") == edits
               and "data-edit" in stages["capabilities"]["compiled_kinds"], "Pro 注释目标、能力或回执不符")
        if dry_run:
            _check(report["project_sha256_after"] == report["project_sha256_before"], "Pro 注释预检改变了工程")
        else:
            _check_root85(report)
            _check(report["project_sha256_before"] != report["project_sha256_after"]
                   and stages["memory"]["readback_ok"] is True and stages["saved"]["readback_ok"] is True,
                   "Pro 注释内存或保存后回读不符")
        self.uncertain = False
        return report

    def sync(self, tags, *, dry_run, before_counts):
        """Only explicit new symbols. An unavailable G2 preview grants no permission to save."""
        from engine.adapters.hmi.driver_registry import verify_ui_driver

        # A caller-supplied device_identity is only a selector. The live
        # catalogue must establish the UID before dispatching the sync.
        _check(tags and self.identity and type(dry_run) is bool and self.cache and _sha(self.cache) == self.cache_sha,
               "缺少已核验的 Pro 目录、选点或原厂缓存")
        _check(self._catalog_identity == (tuple(self.identity["path"]), self.identity["uid"]),
               "Pro 同步前须核验原生设备目录中的路径和驱动 UID")
        verify_ui_driver(self.binding, self.identity["uid"])
        aliases = self.root_aliases or self._empty_root_aliases or {}
        if self._empty_root_aliases is not None or len(aliases) > 1 or self.available_project_keys:
            target = self.cpu.rsplit("/", 1)[-1].casefold()
            _check((self._empty_root_aliases is None or before_counts[0] == 0)
                   and all(_selected_path(t["tag"], target, aliases, self.available_project_keys) for t in tags),
                   "Pro 原生路径与已核实的 CPU 根别名不符")
        if not dry_run and self.prepare:
            _check(before_counts[0] == 0, "G2 准备仅允许零通道隔离副本")
        self._check_names(tags)
        r = self._call(self.SYNC, tags=tags, dry_run=dry_run)
        _check(r.get("family") == "pro" and r.get("driver") == self.DRIVER and r["device"] == self.device
               and r["dry_run"] is dry_run and r["automatic_retry"] is False
               and r["status"] == ("planned" if dry_run else "verified")
               and _sha(self.cache) == self.cache_sha, "Pro 同步类型或状态异常")
        stages = r["stages"]
        baseline, plan = stages["baseline"], stages["plan"]
        if self._empty_root_aliases is not None or len(aliases) > 1 or self.available_project_keys:
            key = plan.get("live_project_key")
            expected = {cpu.casefold(): root for cpu, root in aliases.items()}
            aliases = plan.get("root_aliases") or {}
            selected = plan.get("selected_project_keys") or ([key] if key else [])
            _check(len(selected) == 1 and selected[0].casefold() == self.cpu.rsplit("/", 1)[-1].casefold()
                   and (not key or key.casefold() == selected[0].casefold())
                   and aliases.get(selected[0]) and aliases[selected[0]] == expected.get(selected[0].casefold())
                   and len({v.casefold() for v in aliases.values()}) == len(aliases)
                   and all(row.get("project_key") == selected[0] for row in r["planned_channels"]
                           if len(aliases) > 1 or len(expected) > 1 or self.available_project_keys or "project_key" in row),
                   "Pro 空设备或在线计划回执的 CPU 或 PLC 根别名不符")
        new_names = {t["var_name"].casefold() for t in tags} - self._existing_names
        _check(baseline["target"] == self.identity
               and (baseline["channel_count"], baseline["variable_count"]) == before_counts
               and plan["cache_sha256"] == self.cache_sha and plan["changed"] is True
               and _zero(plan["planned_rebindings"]) and all(type(plan.get(k)) is int and plan[k] == len(tags)
                   for k in ("selected_count", "planned_channels_added"))
               and type(plan.get("planned_variables_created")) is int
               and plan["planned_variables_created"] == len(new_names),
               "Pro 基线、缓存或新增计划不符")
        rows = {row["tag"]: row for row in r["planned_channels"]}
        _check(len(tags) == len(rows) == len(r["planned_channels"]) and all(
            t["tag"] in rows and rows[t["tag"]]["var_name"] == t["var_name"]
            and rows[t["tag"]]["existing_channel"] is False and type(rows[t["tag"]]["create_variable"]) is bool
            and type(rows[t["tag"]]["rw_dir"]) is int and rows[t["tag"]]["rw_dir"] in (0, 1, 2)
            and ("rw_dir" not in t or rows[t["tag"]]["rw_dir"] == t["rw_dir"]) for t in tags),
            "Pro 选点、别名或方向证据不符")
        created = [r["var_name"].casefold() for r in rows.values() if r["create_variable"]]
        _check(len(created) == len(new_names) and set(created) == new_names, "Pro 复用或创建的变量与预期不符")
        if dry_run:
            _check(r["project_sha256_before"] == r["project_sha256_after"]
                   and not {"prepare_empty_g2", "import", "save", "root85", "saved"}.intersection(stages)
                   and (plan.get("apply_available") is True or (
                       plan.get("apply_available") is False and plan.get("requires_empty_g2_preparation") is True
                       and before_counts[0] == 0)), "Pro 预检发生写入或缺少可用性证据")
        else:
            prepared = stages.get("prepare_empty_g2")
            _check((not self.prepare and prepared is None) or
                   (self.prepare and prepared and prepared["verified"] is True
                    and prepared["isolated_copy"] == self.prepare and prepared["save_attempted"] is True),
                   "Pro 空设备准备未授权或回执不符")
            n, m = before_counts
            imported = stages["import"]
            _check(plan.get("apply_available") is True and r["project_sha256_before"] != r["project_sha256_after"]
                   and all(type(imported[k]) is int for k in ("channels_added", "variables_created",
                                                           "verified_scalar_indices"))
                   and imported["channels_added"] == len(tags) and imported["variables_created"] == len(new_names)
                   and imported["verified_scalar_indices"] == n + len(tags)
                   and all(stages[k]["readback_ok"] is True and stages[k]["channel_count"] == n + len(tags)
                           and stages[k]["variable_count"] == m + len(new_names) for k in ("memory", "saved")),
                   "Pro 导入、内存或保存后全量回读失败")
            _check_root85(r)
        self.uncertain = False
        return r


def _path_root(path, aliases, owners):
    if path in owners:
        root = aliases.get(owners[path])
        _check(root and native_root(path, owner=root), "Pro 原生通道与 CPU 归属冲突")
        return root
    root = native_root(path)
    if not root and len(aliases) == 1:
        root = native_root(path, owner=next(iter(aliases.values())))
    _check(root, "Pro 原生路径缺少明确的 CPU 归属")
    return root


def _selected_path(path, target, aliases, owners):
    root = _path_root(path, aliases, owners)
    return any(cpu.casefold() == target and root == alias for cpu, alias in aliases.items())


def _worker_map(paths, manifest, *, root=None, saved=None):
    with tempfile.TemporaryDirectory(prefix="pro-map-") as work:
        _skill()[1].write_manifest(Path(work) / "source.json", manifest)
        return _worker(Path(work), dict(op="map", paths=paths, root=root, saved=saved))


def _catalog(bridge, manifest, selected=(), overrides=None):
    if selected and manifest and getattr(bridge, "cache_sha", None):
        rows, variables, records = bridge.catalog(selection=dict(manifest=manifest,
                                                                  symbols=[r["symbol"] for r in selected]))
    else:
        rows, variables, records = bridge.catalog()
    aliases = getattr(bridge, "root_aliases", {}) or getattr(bridge, "_empty_root_aliases", None) or {}
    target = getattr(bridge, "cpu", "").rsplit("/", 1)[-1].casefold()
    alias = next((v for k, v in aliases.items() if k.casefold() == target), None)
    owners = getattr(bridge, "available_project_keys", {})
    # Include groups without bound channels, using only the saved tree's
    # decoded owners. A dotted alias can itself contain a branch marker.
    groups = {path[len(alias) + 1:].partition(".")[0] for path, key in owners.items()
              if alias and aliases.get(key) == alias}
    if manifest:
        paths = list(bridge.available_paths) if selected else list(records)
        roots = {_path_root(path, aliases, owners) for path in records}
        if not aliases and len(roots) == 1:
            alias = next(iter(roots))
        _check(alias or not (aliases or len(roots) > 1), "有多个 PLC 根节点，请按 CPU 指定目标")

        def planned_path(path, *, explicit):
            root = _path_root(path, aliases, owners)
            if path in owners or root in aliases.values():
                return path
            # Detached trees can still spell a registered display alias as
            # its CPU name. Never rewrite the known root of a sibling.
            mapped = next((v for k, v in aliases.items() if root.casefold() == k.casefold()), None)
            if mapped is None and not explicit and len(aliases) == 1:
                mapped = alias
            return mapped + path[len(root):] if mapped else path

        if selected and bridge._empty_root_aliases:
            paths = [planned_path(path, explicit=True) for path in paths]
        # Filter before projecting folders or matching symbols. A sibling
        # with the same DB and leaf name must retain its raw selector.
        if alias:
            paths = [path for path in paths if _path_root(path, aliases, owners) == alias]
        incoming = getattr(bridge, "incoming_paths", None)
        if selected and incoming is not None:
            owners = dict(owners)
            key = next((k for k in aliases if k.casefold() == target), None)
            for item in selected:
                entry = incoming.get(item["symbol"])
                _check(entry and key and entry["project_key"].casefold() == target
                       and native_root(entry["path"], owner=alias)
                       and native_root(entry["raw"], owner=entry["source_root"])
                       and owners.get(entry["path"], key) == key
                       and owners.get(item["tag"], key) == key, "Pro 选点缺少新树目标 CPU 归属")
                path = entry["path"]
                # Never replace an explicit sibling path merely because both
                # CPUs have a DB and leaf with the same symbol.
                if item["tag"] not in (path, entry["raw"], key + path[len(alias):]):
                    _check(item["symbol"] not in (overrides or {}) and native_root(item["tag"], owner=key),
                           "Pro 指定路径与新树目标 CPU 不符")
                owners[path] = key
                item["tag"] = path
        elif selected and rows and overrides and bridge.binding.hmi_options.get("native_paths_file"):
            saved = _worker_map(paths, manifest, root=alias)
            projected = pro_paths(overrides, (
                SimpleNamespace(hmi_channel_path=path, symbolic_path=saved[path])
                for path in records if path in saved), root_alias=alias)
            for item in selected:
                item["tag"] = projected.get(item["symbol"], item["tag"])
        for item in selected:
            item["tag"] = planned_path(item["tag"], explicit=bool(overrides))
            _check((len(aliases) <= 1 or item["tag"] in owners)
                   and (not alias or _path_root(item["tag"], aliases, owners) == alias),
                   "Pro 选点根不属于当前 CPU")
        extra = [] if incoming is not None else [t["tag"] for t in selected]
        saved = getattr(bridge, "saved_members", None)
        mapping = _worker_map(list(dict.fromkeys(paths + extra)), manifest, root=alias,
                              **({"saved": saved} if saved else {}))
        if incoming is not None:
            for item in selected:
                _check(mapping.setdefault(item["tag"], item["symbol"]) == item["symbol"],
                       "Pro 新旧目录的原生符号不一致")
        for row in rows:
            path = row["hmi_channel_path"]
            row["symbolic_path"] = mapping.get(path, path)
        # Only full manifest matches can select a path. A matching table and
        # tag under an unproven folder can veto a guessed root-level path.
        by_symbol = {}
        unresolved = set()
        if selected:
            for path in paths:
                if path in mapping:
                    by_symbol.setdefault(mapping[path], []).append(path)
                elif (root := _path_root(path, aliases, owners)) and path[len(root):].casefold().startswith(".tags."):
                    parts = re.split(r'\.(?=(?:[^"]*"[^"]*")*[^"]*$)', path[len(root) + 6:])
                    if len(parts) > 2:
                        unresolved.add((root + ".Tags." + ".".join(parts[-2:])).casefold())
        for item in selected:
            symbol = item["symbol"]
            choices = by_symbol.get(symbol, [])
            if incoming is not None:
                _check(not choices or choices == [item["tag"]], "Pro 新旧目录的符号路径冲突")
            elif choices and symbol not in (overrides or {}):
                _check(len(choices) == 1, f"Pro 原厂路径不唯一 {symbol}")
                item["tag"] = choices[0]
            elif not choices:
                _check(item["tag"].casefold() not in unresolved, f"Pro 原厂路径不唯一或缺少文件夹证据 {symbol}")
            if bridge._empty_root_aliases is not None:
                _check(_selected_path(item["tag"], target, aliases, owners), "Pro 选点根与空设备不符")
            _check(mapping.get(item["tag"]) == symbol, "Pro 原厂路径与采集 PLC 符号不符")
        if selected and incoming is not None:
            bridge.available_project_keys = owners
    return _channels(rows, alias, groups), variables, records


def read_online(binding, *, raw_root=None, runner=None):
    """Inspect an existing Pro queue. No editor startup, attach, save or native check."""
    bridge = ProBridge.from_binding(binding, runner=runner)
    return _catalog(bridge, _manifest(binding, raw_root) if raw_root else None)[0]


def read_inventory(binding, *, raw_root=None, runner=None):
    """Join a target's G2 channels to the entire Pro ObjData catalogue.

    The on-disk reference scanner cannot attest to live unsaved consumers.
    Unknown coverage always stays explicit, never authorizing real cleanup.
    """
    from collections import defaultdict
    from engine.core.hmi_reference_scanner import VariableReferenceReport, scan_hmi_references
    from engine.core.reconciler import HmiVariableRecord

    status_id = None
    scan = None
    if binding.hmi_mode == "offline_mcp":
        target = _binding(binding, "offline_mcp")
        sha = _sha(target)
        with tempfile.TemporaryDirectory(prefix="pro-inventory-") as work:
            channels, info = _offline(binding, Path(work), target, sha, raw_root, inventory=True)
            rows = info["variables"]
            status_id = info["status_object_id"]
            scan = scan_hmi_references(Path(work) / "input.MCP", skill_root=_bundled_root())
            _check(scan.project_family == "Pro" and scan.project_sha256 == sha == _sha(target),
                   "Pro 引用扫描与目录前像不一致")
    else:
        bridge = ProBridge.from_binding(binding, runner=runner)
        channels, catalog, _ = _catalog(bridge, _manifest(binding, raw_root) if raw_root else None)
        rows = list(catalog.values())
        _check(_sha(bridge.project) == bridge.expected_sha, "Pro 在线目录读取期间工程已变化")
    by_name = {row["name"].casefold(): row for row in rows}
    _check(len(rows) == len(by_name) == len({row["native_id"] for row in rows}),
           "Pro 变量目录存在重复名称或 ID")
    bound = defaultdict(list)
    for ch in channels:
        if ch.hmi_var_name:
            row = by_name.get(ch.hmi_var_name.casefold())
            _check(row and row["name"] == ch.hmi_var_name and row["native_id"] == ch.hmi_var_id
                   and row["native_type"] == ch.mcgs_kind, "Pro 通道与 ObjData 身份不符")
            bound[ch.hmi_var_id].append(ch.hmi_channel_path)
            _check(ch.comment == row.get("comment"), "Pro 通道与实时库注释不一致")
    variables, refs = [], {}
    for key, row in by_name.items():
        name, ident = row["name"], row["native_id"]
        paths = tuple(bound[ident])
        report = scan.variables.get(key) if scan else None
        system = (ident == status_id or row.get("is_system") is True or name.startswith("$")
                  or bool(report and report.is_system))
        if report:
            _check(report.var_name == name and report.var_id == ident, "Pro 引用归属与 ObjData 不符")
            # Preserve device-qualified edges from every other device.
            local = {f"{binding.hmi_device}:{p}": p for p in paths}
            edges = tuple(local.get(p, p) for p in report.device_channels)
            refs[key] = replace(report, is_system=system, device_channels=edges,
                                scan_complete=report.scan_complete and scan.scan_complete)
        else:
            gap = "Pro:online reference graph unavailable" if not scan else "Pro:missing ObjData reference row"
            refs[key] = VariableReferenceReport(name, ident, system, paths, (), False, (gap,))
        variables.append(HmiVariableRecord(name, ident, row["native_type"], row.get("comment") or "",
                                           system, paths))
    return channels, variables, refs


def _select_online(binding, items):
    overrides = binding.hmi_options.get("native_paths", {})
    selected = []
    for item in items:
        tag = item.new_tag
        path = overrides.get(tag.symbolic_path) or native_path(binding, tag)
        entry = dict(symbol=tag.symbolic_path, tag=path, var_name=item.hmi_var_name)
        direction = _tia_direction(tag)
        if binding.s7plus_direction_policy == "tia" or direction != 2:
            entry["rw_dir"] = direction
        selected.append(entry)
    _check(len({row["tag"] for row in selected}) == len(selected), "指定的原生标签路径重复")
    return selected


def _attest_online(bridge, manifest):
    _check(bridge.cache and bridge.cache_sha, "在线同步需要同源 AGLink 缓存")
    with tempfile.TemporaryDirectory(prefix="pro-source-") as folder:
        _skill()[1].write_manifest(Path(folder) / "source.json", manifest)
        return _worker(Path(folder), dict(op="attest", cache=str(bridge.cache), sha=bridge.cache_sha,
                                          receipt=str(bridge.cache_receipt) if bridge.cache_receipt else None))


def _execute_online(binding, items, target, sha, raw_root, dry_run, backup, runner):
    check_online_budget("mcgs_pro", items)
    bridge = ProBridge.from_binding(binding, runner=runner)
    _check(bridge.expected_sha == sha, "Pro 执行前工程摘要变化")
    marker = bridge.evidence_dir / ("pro-pending-" + hashlib.sha256(
        os.path.normcase(str(target)).encode()).hexdigest() + ".json")
    if not dry_run and os.path.lexists(marker):
        raise FileExistsError(f"上次 Pro 写入待核实，禁止重放。请核对原请求及磁盘前后像 {marker}")
    manifest = _manifest(binding, raw_root, items)
    adds = [i for i in items if i.action == DiffAction.ADD]
    updates = [i for i in items if i.action == DiffAction.UPDATE_METADATA]
    source = _attest_online(bridge, manifest) if adds else "SimaticML"
    selected = _select_online(binding, adds)
    before, variables, prior = _catalog(bridge, manifest, selected, binding.hmi_options.get("native_paths"))
    _check(all(not variables[i.hmi_var_name.casefold()].get("is_system") for i in updates),
           "Pro 设备状态槽绑定的变量不能被改写")
    _upserts(updates, before, [], True)
    edits = [dict(alias=i.hmi_var_name, path=i.old_tag.hmi_channel_path, id=i.hmi_var_id,
                  kind=i.new_tag.mcgs_kind, before=variables[i.hmi_var_name.casefold()]["comment"],
                  comment=notes.comment(i.new_tag.comment)) for i in updates]
    for item, row in zip(adds, selected, strict=True):
        check_selection("mcgs_pro", binding.hmi_device, row["tag"], row["var_name"],
                        item.alias_locked, item.native_channel_path)
        existing = variables.get(item.hmi_var_name.casefold())
        _check(not existing or (item.alias_locked and existing["native_type"] == item.new_tag.mcgs_kind
                                and not existing.get("is_system")), "Pro 复用变量须明确同名、同类型且不属于系统槽位")
        previous = existing.get("comment", "") if existing else ""
        if item.new_tag.comment and notes.normalize_comment(previous) != notes.comment(item.new_tag.comment):
            edits.append(dict(alias=item.hmi_var_name, path=row["tag"], id=existing["native_id"] if existing else None,
                              kind=item.new_tag.mcgs_kind, before=previous, comment=notes.comment(item.new_tag.comment)))
    edits = _unique_comments(edits)
    occupied = {row.canonical_key.casefold() for row in before}
    _check(_sha(target) == sha and all(i.canonical_key.casefold() not in occupied
           and (i.alias_locked or i.hmi_var_name.casefold() not in variables) for i in adds), "Pro 前像变化、通道或变量别名已存在")
    tags = [{k: v for k, v in entry.items() if k != "symbol"} for entry in selected]
    counts = len(before), len(variables)
    plan = dict(comment_count=len(edits))
    if tags:
        preview = bridge.sync(tags, dry_run=True, before_counts=counts)
        planned = {row["tag"]: row for row in preview["planned_channels"]}
        _check(_sha(target) == sha and all(type(planned[s["tag"]]["native_type"]) is int
               and planned[s["tag"]]["native_type"] == i.new_tag.mcgs_kind for i, s in zip(adds, selected)),
               "Pro 预检后工程或变量类型不符")
        plan.update(preview["stages"]["plan"])
    if edits:
        bridge.comments(edits, dry_run=True)
    info = dict(simulated=False, execution_mode="online_pro", committed=False, native_compile_verified=False,
                project_sha256=sha, source_sha256=sha, aglink_sha256=bridge.cache_sha, source_attestation=source,
                direction_policy=binding.s7plus_direction_policy, plan=plan, automatic_retry=False,
                evidence_dir=str(bridge.last_evidence) if bridge.last_evidence else None)
    if dry_run:
        return before, [], info
    _check(not tags or plan["apply_available"] is True or bridge.prepare, "只读计划，需显式授权 prepare_empty_g2")
    _check_backup(target, sha, backup, online=True)
    bridge._check_names(tags)
    # Keep the guard beyond this Python object/process if the original request
    # times out or post-save verification fails. Resolve the original request
    # and reconcile disk contents before clearing it, never auto-replay.
    bridge.evidence_dir.mkdir(parents=True, exist_ok=True)
    with marker.open("x", encoding="utf-8") as stream:
        json.dump(dict(project=str(target), sha256=sha, scope_sha256=bridge.pin, backup_id=backup["backup_id"]),
                  stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    report = bridge.sync(tags, dry_run=False, before_counts=counts) if tags else None
    proof_dir = bridge.last_evidence
    after, current, records = _catalog(bridge, manifest) if tags else (before, variables, prior)
    _check(len(after) == len(before) + len(adds)
           and current.keys() - variables.keys() == {i.hmi_var_name.casefold() for i in adds} - variables.keys()
           and all(current.get(k) == value for k, value in variables.items())
           and all(k in records and all(records[k][f] == v for f, v in row.items() if f != "scalar_index")
                   for k, row in prior.items())
           and _sha(target) == bridge.expected_sha, "Pro 保存后独立目录增量不符")
    allocations = []
    selection = {r["tag"]: r for r in selected}
    for row in report["planned_channels"] if report else ():
        key = row["tag"]
        actual = records[key]
        _check(actual["rw_dir"] == row["rw_dir"] and actual["data_type"] == row["data_type"]
               and actual.get("project_key") == row.get("project_key") == planned[key].get("project_key")
               and planned[key]["native_type"] == row["native_type"] and planned[key]["rw_dir"] == row["rw_dir"],
               "Pro 在线类型或驱动方向读回与预检不同")
        allocations.append(dict(path=key, symbol=selection[key]["symbol"], hmi_name=row["var_name"], objdata_id=actual["var_id"],
                                kind=row["native_type"], driver_rw_dir=actual["rw_dir"]))
    for allocation in allocations:
        name = allocation["hmi_name"].casefold()
        if name in variables:
            allocation["preserved_comment"] = variables[name].get("comment") or ""
    if edits:
        # Pro S7Plus import owns its save/Root85 cycle. Only its verified readback can
        # supply stable ObjData IDs for data-edit. Keep a single no-replay marker.
        if report:
            info.update(import_evidence_dir=str(proof_dir) if proof_dir else None,
                        import_root85=report["stages"]["root85"], import_sha256=bridge.expected_sha)
        expected = dict(current)
        for row in edits:
            key = row["alias"].casefold()
            record = records[row["path"]]
            if row["id"] is None:
                row["id"] = current[key]["native_id"]
            _check(record["var_name"] == row["alias"] and record["var_id"] == row["id"]
                   and record["var_type"] == row["kind"] and current[key].get("comment") == row["before"],
                   "Pro 在线注释执行前 ID、类型或原文发生变化")
            expected[key] = dict(current[key], comment=row["comment"])
        requested_comments = {r["alias"].casefold(): r["comment"] for r in edits}
        for allocation in allocations:
            name = allocation["hmi_name"].casefold()
            if name in requested_comments:
                allocation["preserved_comment"] = requested_comments[name]
        report = bridge.comments(edits, dry_run=False)
        proof_dir = bridge.last_evidence
        after, current, final_records = _catalog(bridge, manifest)
        _check(current == expected and final_records == records and _sha(target) == report["project_sha256_after"],
               "Pro 注释独立目录回读不符")
        info.update(comment_count=len(edits), comment_operation="data-edit")
    upserts = _upserts(items, after, allocations, False)
    f4 = report["stages"]["root85"]
    info.update(project_sha256=report["project_sha256_after"], committed=True, native_compile_verified=True,
                errors=f4["error_count"], error_count=f4["error_count"], warning_count=f4["warning_count"], root85=f4,
                channel_count=len(after), variable_count=len(current), allocations=allocations,
                evidence_dir=str(proof_dir) if proof_dir else None, independent_readback=True)
    marker.unlink()
    return after, upserts, info


def execute_online(binding, items, *, raw_root, expected_sha256, dry_run=True, backup=None, run_id=None, runner=None):
    _binding(binding, "online_pro")
    return execute_real(binding, items, dry_run=dry_run, raw_root=raw_root, expected_sha256=expected_sha256,
                        backup=backup, run_id=run_id, runner=runner)


def _dispatch(request):
    # File codecs belong to the engine release. Keep the configured transport,
    # release pointer and live RPC client together even on a legacy install.
    op = request.get("op", "offline")
    live = op in ("catalog", "device-catalog", "verify_root85", "comments")
    scripts = (_skill_root() if live else _bundled_root()) / "scripts"
    sys.path[:0] = [str(scripts), str(_bundled_root() / "scripts/native")]
    if op == "offline":
        return _offline_worker(request)
    if op in ("catalog", "device-catalog", "verify_root85", "comments"):
        return _online_worker(request)
    import native_tool as native
    import mcs_device_s7plus as codec
    manifest = native.load(Path.cwd() / "source.json")
    if op == "map":
        from pro_s7plus_payload import table_manifest
        root = request.get("root")
        if not root:
            return _match_catalog(codec, request["paths"], table_manifest(manifest, request["paths"]))
        parts = {}
        for path in request["paths"]:
            _check(native_root(path, owner=root), "Pro 映射路径与已核实的根不符")
            parts[path] = [root, *re.split(r'\.(?=(?:[^"]*"[^"]*")*[^"]*$)', path[len(root) + 1:])]
        indexes = codec._index_manifest(table_manifest(manifest, parts))
        matched = {}
        for path, components in parts.items():
            candidates = codec._match_manifest(components, *indexes)
            _check(len(candidates) <= 1, f"在线通道映射不唯一 {path}")
            if candidates:
                matched[path] = candidates[0]["plc_tag"]
        if request.get("saved"):
            _merge_saved_symbols(codec, manifest, matched, request["saved"], parts)
        return matched
    _check(op == "attest", "未知 Pro 工作进程操作")
    from s7plus_native_source import _read_receipt
    cache, receipt = Path(request["cache"]), request["receipt"]
    proof = native.check_s7plus_manifest_source(manifest, receipt, None, cache)
    if receipt:
        _read_receipt(Path(receipt), None, cache)
    _check(proof and _sha(cache) == request["sha"], "Pro 缓存来源核验失败")
    return proof


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(_dispatch(json.loads(sys.stdin.buffer.read())), ensure_ascii=False))
