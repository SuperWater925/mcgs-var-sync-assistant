"""Explicit McgsStu modes. The default adapter never opens a real project.

offline_mcs uses hmi_options.tia_tags_manifest and cache_receipt (or an
aglink_cache pinned by the manifest). device_row defaults to 1. The installed
skill runs in an isolated interpreter without writing its own bytecode. Only
verified ADDs are supported. Mixed edits are dispatched via stu_inventory.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace

if __name__ == "__main__":
    # -I excludes both cwd and PYTHONPATH. Import the engine's own registry.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from engine.bridge_paths import bridge_root
from engine.adapters.hmi.tool_runner import bridge_command, run_json as _run
from engine.adapters.hmi.native_aliases import check_online_budget, check_selection, exact_s7_plan
from engine.adapters.hmi.stu_bindings import (aliases_match, binding_matches, cpu_key, creation_matches,
                                              device_candidates, freetag_validation, protected_ids, same_cpu,
                                              scoped_cpu, status_id)

PROOFS = ("before_roundtrip_exact", "after_roundtrip_exact", "inverse_exact", "tail_preserved",
          "protected_device_fields_exact", "existing_channel_and_objdata_records_exact")


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _driver_context(binding):
    """Only the four compatibility fields cross the isolated codec boundary."""
    return dict(hmi_platform=binding.hmi_platform, plc_platform=binding.plc_platform,
                hmi_mode=binding.hmi_mode, hmi_driver=binding.hmi_driver)


def _verify_archive_driver(request, ui_path):
    from engine.adapters.hmi.driver_registry import verify_ui_driver

    verify_ui_driver(SimpleNamespace(**request["driver_context"]), ui_path)


def _verify_stu_project(binding, expected_sha256=None):
    if binding.plc_platform == "tia_portal":
        from .driver_registry import verify_project_driver
        return verify_project_driver(binding, expected_sha256=expected_sha256)
    return binding


def _sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _path(value):
    path = Path(value).expanduser()
    path = path.parent.resolve() / path.name
    _check(path.suffix.lower() == ".mcs" and stat.S_ISREG(path.lstat().st_mode)
           and path.stat().st_size, "需要独立、非空的 McgsStu .MCS 文件")
    return path


def _ps(work, *args):
    return _run([*bridge_command(_skill_root()), *args], cwd=work)


def _skill_root():
    return bridge_root()


def _baseline(path, work, name, sha):
    result = _ps(work, "baseline", "-Project", path, "-Out", work / name)
    _check(result["source_unchanged"] is True and result["sha256"] == sha == _sha(path)
           and result["project_family"] == "Stu" and result["table_count"] > 0,
           "MCGSVER 家族、前像 SHA 或表基线不符")
    return result


def _native_paths(codec, tree, manifest, cpu=None):
    """Resolve the native PLC alias, quoting, folders, tag tables and array indices."""
    leaves, _ = codec._tree_paths(tree)
    indexes = codec._index_manifest(manifest)
    root = None
    if hasattr(codec, "select_root"):
        cpu = cpu or (manifest.get("plc") or {}).get("name")
        root = codec.select_root(tree, cpu).name
    paths = {}
    for path, parts in leaves.items():
        if root is not None and parts[0].casefold() != root.casefold():
            continue
        matches = codec._match_manifest(parts, *indexes)
        _check(len(matches) <= 1, f"PLC 清单路径不唯一 {path}")
        if matches:
            paths[path] = matches[0]["plc_tag"]
    _check(len({value.casefold() for value in paths.values()}) == len(paths), "原生设备路径存在歧义")
    return paths


def _empty_archive(codec, wd, name=None):
    """Accept only a byte-exact, never-imported single G2 device."""
    from engine.core.hmi_reference_scanner import _empty_s7plus
    import struct

    if hasattr(codec.WndDeviceArchive, "select"):
        archive = codec.checked_archive(wd).select(name)
        _check(not archive.device.driver.cache and not archive.device.channels
               and archive.encode() == wd, "空白 S7Plus 设备已有通道或回环不一致")
        return archive
    plain = codec.envelope.unpack_if_wrapped(wd)
    cur = codec.BinaryCursor(plain)
    header = cur.u32(), cur.u8(), cur.read(8), cur.read_mfc_string()
    _check(header[2] == struct.pack("<d", 12345.6)
           and header[3].value.startswith("MCGS-SET DOCUMENT") and cur.u16() == 1,
           "未识别的空白 S7Plus 设备文档")
    device = _empty_s7plus(cur)
    archive = codec.WndDeviceArchive(*header, device, wd, plain)
    _check(not cur.remaining and device.driver.project_list == (codec.SymbolProject("", 1),)
           and archive.encode_plain() == plain and archive.encode() == wd,
           "空白 S7Plus 工程标识或归档回环不符")
    return archive


def _seed_archive(codec, wd, manifest, options, vendor, work, cpu, *, name=None, alias=None):
    """Initialize the staged document from the actual native tree, never synthetic symbols."""
    from engine.adapters.hmi.s7_cache import native_tree
    from s7plus_native_source import _read_receipt

    archive = _empty_archive(codec, wd, name)
    if options.get("cache_receipt"):
        cache, evidence = _read_receipt(Path(options["cache_receipt"]), None, None)
        digest = evidence["cache_sha256"]
    else:
        cache = Path(options["aglink_cache"])
        digest = manifest["provenance"]["aglink_cache_sha256"]
    driver = archive.device.driver
    probe_root = cache.parent.parent / "probes" if cache.parent.parent.name == "s7plus" else None
    driver.cache, driver.tree = native_tree(cache, digest, vendor, work / "first-import", cpu,
                                           probe_root=probe_root)
    # Retain every detached PLC. Only the selected display name may be overridden.
    roots = driver.tree.by_name()[driver.tree.root].members
    key = cpu_key([m.type_name for m in roots], cpu)
    _check(key, "首次关联未找到唯一匹配的 CPU 工程键")
    selected = next(m for m in roots if m.type_name == key)
    selected.name = alias or selected.name or key
    _check(len({m.name.casefold() for m in roots}) == len(roots), "多个 CPU 的显示根重名")
    driver.project_list = tuple(codec.SymbolProject(m.type_name, 1) for m in roots)
    if hasattr(codec, "_attest_cpu"):
        codec._attest_cpu(driver.tree, manifest, archive.device)
    initialized = archive.encode()
    checked = codec.checked_archive(initialized)
    if hasattr(checked, "select"):
        checked.select(name)
    tree = checked.device.driver.tree
    _check(checked.device.driver.project_list == driver.project_list and
           [(m.type_name, m.name) for m in tree.by_name()[tree.root].members] == [(m.type_name, m.name) for m in roots],
           "首次导入后 CPU 工程键或显示根回读不符")
    # Inverse of the initial import. The stock planner will separately prove
    # the additive projection relative to this initialized, zero-channel image.
    original = _empty_archive(codec, wd, name).device.driver
    current = checked.device.driver
    current.cache, current.tree, current.project_list = original.cache, original.tree, original.project_list
    _check(checked.encode_plain() == archive.original_plain, "首次导入改变了受保护的设备字段")
    return initialized


def _read_export(export, codec, request, manifest, *, original=False):
    row = request["row"]
    _check(export.index["project_family"] == "Stu" and export.fp["fingerprints"], "需要 McgsStu 表导出")
    wd = export.blob("WndDevice", row, "lbObjects")
    od = export.blob("System", "ObjData", "lbContext")
    try:
        archive = codec.checked_archive(wd)
        if hasattr(archive, "select"):
            full_path = request.get("full_path")
            if isinstance(full_path, (list, tuple)) and full_path:
                archive.select(request["device"], selector=tuple(full_path))
            else:
                archive.select((request.get("device_path") or full_path or request["device"] or "").replace("\\", "/"))
            path, indices = archive._identity()
            _check(request.setdefault("selector", indices) == indices
                   and request.setdefault("selected_path", path) == path, "回读设备父路径或叶索引变化")
        device = archive.device
    except codec.CodecError as error:
        if str(error) != "unrecognized AGLINK cache signature":
            raise
        device = _empty_archive(codec, wd, request["device"]).device
    _check(device and (not request["device"] or device.name.value.casefold()
                       == request["device"].rsplit("/", 1)[-1].casefold()), "选定行中的 S7Plus 设备不匹配")
    _verify_archive_driver(request, device.ui_path.value)
    cpu, paths = "", {}
    if device.driver.cache:
        if hasattr(codec, "_attest_cpu"):
            codec._attest_cpu(device.driver.tree, manifest, device)
        requested = scoped_cpu(request["cpu"], (manifest or {}).get("plc"))
        grant = request.get("approved_cpu_rename") if original else None
        if grant is not None:
            _check(isinstance(grant, dict) and same_cpu(requested, grant.get("new_cpu"))
                   and grant.get("old_cache_sha256") == hashlib.sha256(device.driver.cache).hexdigest(),
                   "CPU 改名授权与选定目标或原始缓存不符")
            requested = grant.get("old_cpu")
        cpu = (codec.select_root(device.driver.tree, requested).type_name if hasattr(codec, "select_root")
               else device.driver.project_list[0].name)
        _check(not requested or same_cpu(cpu, requested), "S7Plus 设备 CPU 不匹配")
        if manifest:
            paths = _native_paths(codec, device.driver.tree, manifest, cpu)
    _, objects = codec.checked_objdata(od)
    codec._unique_channels(device)
    bound = codec._audit_bindings(device, objects)
    by_name = {obj.name.value.casefold(): obj for obj in objects}
    status = status_id(device.status, by_name)
    channels = []
    for ch in device.channels:
        tag, alias = ch.plc_tag.value, ch.hmi_name.value
        obj = by_name.get(alias.casefold())
        _check(binding_matches(ch, obj) if alias else (ch.obj_id, ch.bound_flag) == (0, 0),
               "S7Plus 通道名称、对象 ID 或类型不匹配")
        # Uncompiled native-import records can carry obj_id=0/bound_flag=0.
        # _audit_bindings checks type and compiled IDs. Always use the ObjData ID.
        channels.append(dict(hmi_channel_path=tag, symbolic_path=paths.get(tag, tag),
                             hmi_var_name=alias, hmi_var_id=obj.id if obj else None,
                             mcgs_kind=ch.obj_kind, rw_dir=ch.rw_dir, references=None,
                             comment=obj.comment.value if obj else None))
    meta = dict(device_row=row, device_name=device.name.value, ui_path=device.ui_path.value,
                cpu=cpu, channel_count=len(channels), empty_symbol_store=not device.driver.cache,
                variable_count=len(objects), bound_count=bound, table_count=len(export.fp["fingerprints"]), status_variable_id=status,
                project_sha256=export.index["sha256"], roundtrip_equal=True)
    return dict(channels=channels, receipt=meta), wd, od, device


def _shared_s7_plan(codec, *, selection, explicit_tags, **kwargs):
    """Create each alias once, then link additional paths in the same isolated image."""
    selected = set(explicit_tags)
    names = {c.path: c.hmi_name for c in selection.channels if c.path in selected}
    _check(len(selected) == len(explicit_tags) and names.keys() == selected, "原厂选点缺失或重复")
    unique = len({n.casefold() for n in names.values()})
    if unique < len(selected):
        kwargs["reuse_existing_obj"] = True
    plan = exact_s7_plan(codec, selection=selection, explicit_tags=explicit_tags, **kwargs)
    _check(plan.get("retired_channels") == [], f"仅新增禁止退役通道 {plan.get('retired_channels')!r}")
    # The codec can also reuse existing ObjData. Only objects newly allocated
    # in this transaction belong to an approved shared alias.
    rows = plan["allocated_objects"]
    ids = {r["name"]: (r["id"], r["kind"]) for r in rows if not r.get("reused")}
    _check(plan["allocated_object_count"] == len(ids) == len({i for i, _ in ids.values()}) == unique
           and len(rows) == len(selected) and {r["path"] for r in rows} == selected
           and all(r["name"] == names[r["path"]] and ids.get(r["name"]) == (r["id"], r["kind"])
                   for r in rows), "新增变量复用了既有对象或绑定身份与所选通道不符")
    return plan


def _prepare(export, wd, od, device, codec, native, request, manifest, work):
    """Use the skill's native selection, reversible planner and bounded manifest writer."""
    from s7plus_native_source import prepare_selection
    from sync_plc_to_hmi_offline import verify_stu_plan
    from engine.adapters.hmi.mcgs_stu_cleanup import _Archive, S7
    import mcs_device_freetag as ft

    options = request["options"]
    receipt = options.get("cache_receipt")
    cache = options.get("aglink_cache")
    _check(bool(cache) != bool(receipt), "离线新增需要同源 cache_receipt 或清单已固定摘要的 aglink_cache")
    attestation = native.check_s7plus_manifest_source(manifest, receipt, None, cache)
    # Never load libraries from an arbitrary directory embedded in a project.
    from engine.adapters.hmi.s7_cache import _vendor
    vendor = _vendor("mcgs_stu")
    initialized = not device.driver.cache
    baseline = _seed_archive(codec, wd, manifest, options, vendor, work, request["cpu"],
                             name=request.get("device_path") or request["device"],
                             alias=request.get("root_alias")) if initialized else wd
    selector = dict(selector=request["selector"]) if "selector" in request else {}
    approval = request.get("approved_cpu_rename")
    if approval is not None:
        _check(not initialized, "首次关联不能使用 CPU 改名授权")
    selection = prepare_selection(wd_raw=baseline, work_dir=work / "symbols", cache_receipt=receipt,
                                  aglink_cache=cache, tia_plc=request["cpu"], driver_dir=vendor,
                                  manifest=manifest, approved_cpu_rename=approval, **selector)
    if receipt:
        _check(native.s7plus_snapshot_matches(manifest, selection.provenance["staged_project_pre_post_sha256"]),
               "授权缓存与 TIA 快照不匹配")
    else:
        _check(hashlib.sha256(selection.cache).hexdigest() == manifest["provenance"]["aglink_cache_sha256"],
               "AGLink 缓存摘要变化")
    symbols = _native_paths(codec, selection.tree, manifest, request["cpu"])
    reverse = {symbol: path for path, symbol in symbols.items()}
    wanted = {}
    for item in request["selected"]:
        symbol = item["symbol"]
        _check(symbol in reverse, f"同源驱动中没有唯一的完整标签 {symbol}")
        check_selection("mcgs_stu", request["device"], reverse[symbol], item["alias"],
                        item["locked"], item["reviewed_path"])
        wanted[reverse[symbol]] = item
    _check(len(wanted) == len(request["selected"]), "重复的 PLC 选点")
    # Keep the approved spelling even when the CLI would shorten the name.
    selection = replace(selection, channels=tuple(
        replace(ch, hmi_name=wanted[ch.path]["alias"]) if ch.path in wanted else ch
        for ch in selection.channels))
    native.save(work / "selected.json", list(wanted))
    plan = _shared_s7_plan(codec, wd_raw=baseline, od_raw=od, selection=selection, manifest=manifest,
                           explicit_tags=list(wanted), direction_policy=request["policy"],
                           approved_cpu_rename=approval, **selector)
    verify_stu_plan(plan)
    _check(tuple(plan["device_indices"]) == request["selector"]
           and tuple(plan["device_path"]) == request["selected_path"], "新增计划设备身份与原始归档不符")
    proofs = plan["proofs"]
    _check(all(proofs.get(k) is True for k in PROOFS), "S7Plus 字节回环、逆向或保留证明不完整")
    allocations = plan["allocated_objects"]
    _check(plan["added_channel_count"] == len(allocations) == len(wanted)
           and plan["allocated_object_count"] == len({v["alias"].casefold() for v in wanted.values()})
           and {a["path"] for a in allocations} == wanted.keys() and plan["skipped_existing_count"] == 0,
           "离线动作超出精确新增范围或已有同名通道")
    for row in allocations:
        item = wanted[row["path"]]
        row["symbol"] = item["symbol"]
        _check(row["name"] == item["alias"] and row["kind"] == item["kind"]
               and (request["policy"] == "native" and item["access"] == "RW"
                    or row["access"] == {"RO": 0, "WO": 1, "RW": 2}[item["access"]]),
               f"对象别名、类型或权限与计划不同 {item['symbol']}")
    # The native planner writes the device comment, but leaves each new ObjData
    # note blank. Populate only the new records, then re-prove the byte inverse.
    if any(item["comment"] for item in wanted.values()):
        version, originals = codec.checked_objdata(od)
        previous = [o.encode() for o in originals]
        objects = list(originals)
        notes = {}
        for row in allocations:
            comment = wanted[row["path"]]["comment"]
            _check("\0" not in comment, "新增变量的注释包含空字符")
            if row["id"] in notes:
                _check(notes[row["id"]] == comment, "共享变量不能写入不同的注释")
                continue
            notes[row["id"]] = comment
            objects.append(codec.make_device_objdata_record(row["name"], row["kind"], row["id"], comment=comment))
        updated = codec.serialize_objdata_blob(od, version, objects)
        final_version, final = codec.checked_objdata(updated)
        kept = final[:len(originals)]
        _check(final_version == version and [o.encode() for o in kept] == previous
               and codec.serialize_objdata_blob(od, final_version, kept) == od
               and [o.encode() for o in final] == [o.encode() for o in objects],
               "写入新增注释时 ObjData 逆向或原记录校验不一致")
        checked = codec.checked_archive(plan["new_wd_raw"])
        if selector:
            checked.select(**selector)
        codec._audit_bindings(checked.device, final)
        plan["new_od_raw"] = updated
    projected = _Archive(plan["new_wd_raw"], plan["new_od_raw"], dict(request, driver=S7), native, codec, ft)
    projected.verify_s7_addition(wd, od, plan, allocations)
    identity = {key: plan[key] for key in (
        "device_name", "device_path", "device_indices", "driver_name", "ui_path", "proofs", "retired_channels",
        "before_stats", "after_stats", "before_obj_count", "after_obj_count", "added_channel_count",
        "allocated_object_count", "reused_object_count")}
    identity.update(project_family="Stu", project_version=export.index.get("project_version"),
                    device_row=request["row"], wnddevice_sha256=hashlib.sha256(projected.wd).hexdigest(),
                    objdata_sha256=hashlib.sha256(projected.od).hexdigest())
    patch = native.write_device_patch(export, request["row"], work / "patch", wd, od, plan,
                                      driver_family="siemens-s7plus")
    return Path(patch["manifest"]), dict(identity, allocations=allocations, source_attestation=attestation,
                                         initialized_symbol_store=initialized,
                                         aglink_sha256=selection.provenance["cache_sha256"],
                                         direction_policy=request["policy"])


def _match_catalog(codec, paths, manifest):
    """Join complete PLC components. A saved owner is a hard boundary, never a hint."""
    import re
    from engine.core.naming import native_roots
    from engine.adapters.hmi.mcgs_stu_cleanup import _complete_unit

    indexes = codec._index_manifest(manifest)
    detailed = isinstance(paths, dict)
    relative = set()
    if detailed:
        for group, index in zip(("tags", "blocks"), indexes, strict=True):
            for parts, entries in index.items():
                for row in entries:
                    prefix = int(bool(row.get("unit_name"))) + len(row.get("folder_path", ()))
                    relative.add((group, tuple(str(p).casefold() for p in parts[prefix:])))
    matched = {}
    for path in paths:
        owner = paths[path] if detailed else None
        roots = native_roots(path)
        candidates = []
        for root in roots:
            if owner and root != owner:
                continue
            parts = [root, *re.split(r'\.(?=(?:[^"]*"[^"]*")*[^"]*$)', path[len(root) + 1:])]
            rows = codec._match_manifest(parts, *indexes)
            _check(len(rows) <= 1, f"在线通道映射不唯一 {path}")
            if rows:
                row = rows[0]
                if not detailed or _complete_unit(row):
                    candidates.append((root, row["plc_tag"]))
            elif detailed and owner and len(parts) == 4 and parts[1].casefold() in ("tags", "blocks"):
                # An absent top-level member can retire only if it is not a
                # scoped declaration with the same relative identity.
                key = tuple(str(p).casefold() for p in codec._symbol_parts(parts[2:], native=True))
                if (parts[1].casefold(), key) not in relative:
                    candidates.append((root, None))
        if len(candidates) == 1:
            matched[path] = candidates[0] if detailed else candidates[0][1]
    return matched


def _offline_worker(request):
    # The skill imports siblings by absolute name. Isolate its module paths,
    # codec globals and vendor helper working directory from the server.
    sys.path.insert(0, str(_skill_root() / "scripts"))
    import native_tool as native
    import mcs_device_s7plus as codec
    import sync_plc_to_hmi_offline as offline

    work = Path.cwd()
    if "catalog_paths" in request:
        return _match_catalog(codec, request["catalog_paths"], native.load(work / "source.json"))
    if "cache_paths" in request:
        from engine.adapters.hmi.s7_cache import native_tree, _vendor
        manifest = native.load(work / "source.json")
        cache = Path(request["cache_paths"])
        native.check_s7plus_manifest_source(manifest, None, None, cache)
        cpu = codec.manifest_cpu_selector(manifest["plc"])
        _, tree = native_tree(cache, manifest["provenance"]["aglink_cache_sha256"],
                              _vendor(request["platform"]), work / "tree", cpu,
                              probe_root=request.get("probe_root"))
        return {symbol: path for path, symbol in _native_paths(codec, tree, manifest, cpu).items()}
    path = _path(request["project"])
    sha = request["sha"]
    manifest = native.load(work / "source.json") if (work / "source.json").exists() else None
    if request["selected"]:
        base = _baseline(path, work, "before", sha)
        export = native.Export(base["export_directory"])
    else:
        from engine.adapters.hmi.jet_inventory import JetInventory
        export = JetInventory(path, sha, "Stu")
    before, wd, od, device = _read_export(export, codec, request, manifest, original=True)
    _check(before["receipt"]["project_sha256"] == sha, "MCS 导出与源文件前像不符")
    if not request["selected"]:
        before["receipt"]["reader"] = "jet4"
        return before
    patch, proof = _prepare(export, wd, od, device, codec, native, request, manifest, work)
    delta = offline.siemens_expected_delta(patch, request["row"], sha)
    _check(len(delta) == 2 and all(delta[key][1].endswith(":" + proof[digest]) for key, digest in (
        (("WndDevice", request["row"], "lbObjects"), "wnddevice_sha256"),
        (("System", "ObjData", "lbContext"), "objdata_sha256"))), "增量补丁与已核验的归档内容不一致")
    out = work / "candidate.MCS"
    dry = request["dry_run"]
    applied = _ps(work, "apply", "-Project", base["snapshot"], "-Manifest", patch, "-Out", out,
                  *([] if dry else ["-Commit", "-ExportAfter", work / "committed"]))
    _check(applied["preflight_passed"] is True and applied["committed"] is (not dry)
           and applied["input_sha256"] == sha == _sha(path), "ACE 事务状态或源前像不符")
    if dry:
        before["receipt"].update(proof, preflight_passed=True, committed=False)
        return before

    # Reopen the isolated candidate and reread all twelve tables, independently
    # of ACE's own in-transaction and postcommit readbacks.
    after_sha = _sha(out)
    current = _baseline(out, work, "independent", after_sha)
    reread = native.Export(current["export_directory"])
    from engine.adapters.hmi.mcgs_stu_cleanup import _Archive, S7
    import mcs_device_freetag as ft

    verified = _Archive(reread.blob("WndDevice", request["row"], "lbObjects"),
                        reread.blob("System", "ObjData", "lbContext"),
                        dict(request, driver=S7), native, codec, ft)
    proof.update(verified.verify_s7_addition(wd, od, proof, proof["allocations"]))
    # A sibling window may use a FreeTag status sentinel.
    with freetag_validation(ft):
        audit = verified.audit(reread, request["row"])
    _check({key for table, key in export.rows if table == "WndDevice"}
           == {request["row"], *verified.other_windows}
           and all(window.original == export.blob("WndDevice", key, "lbObjects")
                   for key, window in verified.other_windows.items()), "其他设备窗口在新增时发生变化")
    expected_notes = {r["alias"]: r["comment"] for r in request["selected"]}
    for row in proof["allocations"]:
        obj = verified.ids[row["id"]]
        _check(obj.name.value == row["name"] and obj.comment.value == expected_notes[row["name"]],
               f"新增变量 ObjData 名称或注释未通过独立回读 {row['name']}")
        _check(obj.kind == row["kind"] and obj.kind in (1, 2, 3) and obj.tail == [0, 2, 0]
               and obj.suffix[4] == 1, f"新增变量的原厂类型或尾字段异常 {row['name']}")
    links = verified.verify_links(dict(removed_var_ids=[], removed_var_names=[], renamed_variables=[]))
    compare = _ps(work, "compare", "-Left", base["fingerprints"], "-Right", current["fingerprints"])
    _check(audit.get("supported_archives_roundtrip") is True, "候选 MCS 归档审计失败")
    offline.verify_siemens_commit(expected=delta, device_row=request["row"], apply=applied,
                                   audit=audit, compare=compare, input_sha256=sha, output_sha256=after_sha, plan=proof)
    result, _, _, _ = _read_export(reread, codec, request, manifest)
    result["receipt"].update(proof, **links, preflight_passed=True, committed=True,
                             checked_device_rows=sorted([request["row"], *verified.other_windows]),
                             supported_archives_roundtrip=True,
                             changes=compare["changes"], source_sha256=sha, independent_readback=True)
    return result


def _close_worker(connection, project, request_id):
    """Use the installed lifecycle implementation without modifying its CLI."""
    from argparse import Namespace
    sys.path.insert(0, str(_skill_root() / "scripts"))
    import stu_native_client as client

    target = _path(project)
    conn = client.Connection.read(Path(connection))
    layout, queue = client.bind(conn)
    args = Namespace(command=client.lifecycle.CLOSE, project=target, id=request_id, out=None, timeout=90)
    request = conn.request(args.command, target)
    digest = hashlib.sha256(queue.request_bytes(request, request_id, client=queue.load_client())).hexdigest()
    with Path("close-request.json").open("x", encoding="utf-8") as journal:
        json.dump(dict(request_id=request_id, request_sha256=digest, project=str(target)), journal)
    result = client.execute(args, conn, layout, queue)
    print(json.dumps(result, ensure_ascii=False))
    return (client.lifecycle.confirmed(result, args.command) and result.get("request_id") == request_id
            and result.get("queue_request_sha256") == digest)


if __name__ == "__main__":
    # Only generates an isolated candidate. Publishing is owned by the adapter.
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) == 6 and sys.argv[1] == "project-close-clean" and sys.argv[4] == "--id":
        raise SystemExit(0 if _close_worker(sys.argv[2], sys.argv[3], sys.argv[5]) else 2)
    if len(sys.argv) != 1:
        raise ValueError("无效的 Stu 工作进程参数")
    print(json.dumps(_offline_worker(json.loads(sys.stdin.buffer.read())), ensure_ascii=False))
    raise SystemExit(0)


# These imports are intentionally below the standalone worker entry point.
from engine.adapters.plc.simaticml import SimaticML, _skill
from engine.adapters.plc.tia_portal import _check_cpu, _validate
from engine.ir.models import DiffAction, HmiChannelSnapshot
from .base import Execution
from .mcgs_stu import StuBridge, McgsStuAdapter, StuMissingProjectKey, StuPlanConflict, _add_name, _plan_message


@dataclass
class RealExecution(Execution):
    receipt: dict


def _manifest(binding, raw_root, items=(), *, verify_cache=False):
    _, rules = _skill()
    raw = Path(raw_root).resolve()
    capture = json.loads((raw / "collector_receipt.json").read_bytes())
    preview = not items and binding.plc_filter.get("allow_unsaved") is True
    _validate(capture, "export", allow_unsaved=preview)
    cpu = _check_cpu(capture, binding.plc_cpu)
    project = dict(capture["project"], device_name=cpu, app_name=cpu)
    from .s7_cache import scan_manifest
    current = scan_manifest(raw, capture, allow_unsaved=True) if preview else scan_manifest(raw, capture)
    path = binding.hmi_options.get("tia_tags_manifest")
    cache = binding.hmi_options.get("aglink_cache")
    if not items and not (verify_cache and path and cache and not rules.collector_preview(capture)):
        return current

    if items:
        tags, *_ = SimaticML().read(raw, capture, binding.plc_filter)
        indexed = {tag.canonical_key: tag for tag in tags}
    for item in items:
        tag = indexed.get(item.canonical_key)
        reviewed = item.new_tag
        # Naming rules and user locks belong to the reviewed HMI mapping.
        # Recheck both before comparing every PLC field to the raw export.
        if reviewed and (reviewed.alias_locked or reviewed.hmi_var_name):
            _check(reviewed.hmi_var_name == _add_name(binding, item, reviewed), "待新增别名与选点不符")
            reviewed = replace(reviewed, alias_locked=False, hmi_var_name="")
        _check(tag and tag.eligibility == "eligible" and tag == reviewed
               and tag.symbolic_path == item.symbolic_path, "选点或采集内容已变化，请重新扫描")
    if not path:
        # Without a detached manifest, require the binding's actual project,
        # not a different export that happens to share the CPU name.
        _check(Path(project["path"]).resolve() == Path(binding.plc_project_path).resolve(),
               "采集工程与绑定不同，请提供同源的 tia_tags_manifest")
        return current
    attested = rules.load_manifest(Path(path).resolve(), tia_plc=cpu)
    scoped_cpu(cpu, attested["plc"])
    origin = attested["project"]
    plc = Path(binding.plc_project_path).resolve()
    from .s7_cache import snapshot_key
    key = snapshot_key(plc)
    hashes = attested["provenance"].get(key)
    _check(isinstance(hashes, dict) and (key == "snapshot_files_sha256"
           or "scan_manifest_sha256" in attested["provenance"]), "缺少同源 TIA 快照指纹")
    _check(Path(origin["path"]).resolve() == plc and hashes.get(plc.name) == _sha(plc)
           and all(project.get(k) is not None and project[k] == origin[k]
                   for k in ("saved_last_modified_utc", "tia_major_version")),
           "同源清单与绑定 PLC 或采集快照不符")
    if not items or "scan_manifest_sha256" in attested["provenance"]:
        from .s7_cache import _fingerprints
        _check(hashes == _fingerprints(plc), "S7Plus 原始采集清单或工程存储在扫描后发生变化")
    if "scan_manifest_sha256" in attested["provenance"]:
        _check(current["manifest_sha256"] == attested["provenance"]["scan_manifest_sha256"],
               "S7Plus 原始采集清单或工程存储在扫描后发生变化")

    # Independent Openness exports use different XML filenames and evidence
    # locations. Compare every normalized leaf, including offsets and flags.
    def semantics(manifest):
        locations = {"declaration_source", "source", "native_attributes",
                     "native_offset_sources", "external_flag_evidence"}
        rows = {t["plc_tag"]: {k: v for k, v in t.items() if k not in locations}
                for t in manifest["tags"]}
        _check(len(rows) == len(manifest["tags"]), "清单中存在重复 PLC 点")
        return rows

    _check(semantics(attested) == semantics(current), "同源清单与当前采集的符号或属性不一致")
    if not items:
        # A read has no selection probe. Rebuild the cache binding independently
        # and keep the XML inventory from this scan, including DB folder evidence.
        from .s7_cache import _local
        digest = _sha(_local(Path(cache)))
        _check(not binding.hmi_options.get("cache_receipt")
               and Path(project["path"]).resolve() == plc
               and digest == attested["provenance"].get("aglink_cache_sha256"),
               "AGLink 缓存摘要或工程快照与当前采集清单不符")
        pinned = dict(current, provenance=dict(current["provenance"], aglink_cache_sha256=digest))
        pinned.pop("manifest_sha256")
        return rules.normalize_manifest(pinned, tia_plc=cpu)
    return attested


def _reviewed_alias(binding, item):
    return item.alias_locked or bool(binding.hmi_options.get("naming_rules") or binding.plc_filter.get("naming_rules")
                                     or item.new_tag.normalized_key in binding.hmi_options.get("pending_aliases", {}))


def _offline(binding, target, sha, work, raw_root, items=(), dry_run=True):
    from engine.core.comments import checked_comment

    copied = work / "input.MCS"
    shutil.copyfile(target, copied)
    _check(_sha(copied) == sha, "复制 MCS 时工程已变化")
    if raw_root:
        source = _manifest(binding, raw_root, items)
        binding = replace(binding, plc_cpu=scoped_cpu(binding.plc_cpu, source.get("plc")))
        _skill()[1].write_manifest(work / "source.json", source)
    if items:
        binding = _verify_stu_project(binding, sha)
    options = binding.hmi_options
    row = str(options.get("window_key", options.get("device_row", 1)))
    _check(row.isdecimal(), "无效的 WndDevice 行号")
    path = options.get("full_path")
    request = dict(project=str(copied), sha=sha, device=binding.hmi_device, row=row,
                   device_path="/".join(path) if isinstance(path, (list, tuple)) else path,
                   full_path=path,
                   driver_context=_driver_context(binding),
                   cpu=binding.plc_cpu, policy=binding.s7plus_direction_policy, dry_run=dry_run,
                   root_alias=options.get("saved_root_alias"),
                   approved_cpu_rename=options.get("approved_cpu_rename") if items else None,
                   options={k: str(Path(options[k]).resolve()) for k in ("cache_receipt", "aglink_cache")
                            if options.get(k)},
                   selected=[dict(symbol=i.symbolic_path, alias=i.hmi_var_name,
                                  locked=_reviewed_alias(binding, i),
                                  reviewed_path=i.native_channel_path,
                                  kind=i.new_tag.mcgs_kind,
                                  access=("RO", "WO", "RW")[_tia_direction(i.new_tag)],
                                  comment=checked_comment(i.new_tag.comment)) for i in items])
    if not items:
        request["_binding"] = binding
    result = _worker(work, request)
    info = result["receipt"]
    if "ui_path" in info:
        from .driver_registry import verify_ui_driver
        verify_ui_driver(binding, info["ui_path"])
    _check(_sha(target) == sha and type(info.get("table_count")) is int and info["table_count"] > 0
           and info.get("device_row") == request["row"]
           and (not binding.hmi_device or info["device_name"].casefold() == binding.hmi_device.rsplit("/", 1)[-1].casefold())
           and info["roundtrip_equal"] is True
           and len(result["channels"]) == info["channel_count"], "离线回读范围或 MCS 前像不符")
    if items:
        _check(info.get("retired_channels") == [] and (dry_run or (
            info.get("existing_channel_and_objdata_records_exact") is True and info.get("sibling_bytes_exact") is True
            and info.get("original_channel_count") == info["channel_count"] - len(items)
            and info.get("original_variable_count") == info["variable_count"] - info["allocated_object_count"])),
            "缺少存量通道、变量或非目标设备独立保留证明")
    channels = [HmiChannelSnapshot(canonical_key="tia::" + ch["symbolic_path"], **ch)
                for ch in result["channels"]]
    _check(len({c.canonical_key.casefold() for c in channels}) == len(channels), "离线通道映射不唯一")
    info.update(simulated=False, native_compile_verified=False, execution_mode="offline_mcs")
    return channels, info


def _worker(work, request):
    if "_binding" in request:
        # A standalone read has no write preflight or inventory reader.
        binding = _verify_stu_project(request.pop("_binding"), request["sha"])
        # A Jet window can contain same-name leaves on different parent buses.
        # Take the key, leaf and complete path from the same verified selector.
        options = binding.hmi_options
        path = options.get("full_path")
        request.update(row=str(options.get("window_key", options.get("device_row", 1))),
                       device=binding.hmi_device, full_path=path,
                       device_path="/".join(path) if isinstance(path, (list, tuple)) else path)
    return _run([sys.executable, "-I", "-B", "-X", "utf8", Path(__file__).resolve()],
                cwd=work, payload=json.dumps(request))


def read_offline(binding, *, raw_root=None, plc_tags=None, inventory_reader=None):
    """Read a private copy. Pass the collector directory for exact TIA keys."""
    _check(binding.hmi_mode == "offline_mcs", "未启用 offline_mcs")
    if inventory_reader is not None:
        binding = _verify_stu_project(binding)
        inventory = inventory_reader.read_offline(binding, plc_tags=plc_tags)
        return inventory.channels, dict(inventory.receipt, variables=inventory.variables)
    target = _path(binding.hmi_project_path)
    sha = _sha(target)
    with tempfile.TemporaryDirectory(prefix="stu-read-") as work:
        return _offline(binding, target, sha, Path(work), raw_root)


def _check_backup(target, sha, backup, *, online=False, rotated_at_close=False):
    from engine.core.rollback import verify_backup

    _check(_path(target) == target, "MCS 目标不符")
    return verify_backup(target, sha, backup, online=online, rotated_at_close=rotated_at_close)


def _publish(target, candidate, before, after, backup, *, rotated_at_close=False):
    _check(before != after and _sha(candidate) == after, "候选 MCS 摘要不符或未产生增量")
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".stu-", delete=False) as stream:
        staged = Path(stream.name)
        try:
            with candidate.open("rb") as source:
                shutil.copyfileobj(source, stream)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        _check(_sha(staged) == after, "暂存 MCS 摘要不符")
        _check_backup(target, before, backup, rotated_at_close=rotated_at_close)
        _check(not os.path.lexists(target.with_suffix(".ldb")), "MCS 存在数据库锁，禁止离线置换")
        from engine.core.rollback import before_publication
        before_publication(target)
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)
    _check(_sha(target) == after, "置换后 MCS 摘要不符，请保留现场并核对备份")


def _approved_aliases(binding, items):
    from engine.core.comments import checked_comment
    aliases = {}
    for item in items:
        prior = aliases.setdefault(item.hmi_var_name.casefold(), item)
        if prior is item:
            continue
        _check(_reviewed_alias(binding, prior) and _reviewed_alias(binding, item)
               and prior.hmi_var_name == item.hmi_var_name and prior.new_tag.mcgs_kind == item.new_tag.mcgs_kind
               and checked_comment(prior.new_tag.comment) == checked_comment(item.new_tag.comment),
               "共享变量需要明确的相同别名、变量类型和一致的注释")
    return aliases


def _verified_adds(items, channels, allocations, dry_run, *, online=False):
    indexed = {ch.hmi_channel_path: ch for ch in channels}
    by_name, by_symbol, ids = {}, {}, {}
    for a in allocations:
        name, ident = a["name"], a["id"]
        _check(type(ident) is int and ids.setdefault(ident, name) == name
               and by_name.setdefault(name, a)["id"] == ident, "同一变量名与原生 ID 的对应关系不一致")
        ch = indexed.get(a["path"])
        symbol = a.get("symbol") or (ch.symbolic_path if ch else None)
        if symbol:
            by_symbol[name, symbol] = a
    _check(len(indexed) == len(channels) and len(allocations) == len(items)
           and len({a["path"] for a in allocations}) == len(items), "选点与实际新增范围不一致")
    upserts, seen = [], set()
    for item in items:
        tag = item.new_tag
        row = by_symbol.get((item.hmi_var_name, tag.symbolic_path), by_name.get(item.hmi_var_name))
        _check(row and row["path"] not in seen and row["kind"] == tag.mcgs_kind and type(row["access"]) is int
               and row["access"] in (0, 1, 2), "变量别名、类型或方向不符")
        seen.add(row["path"])
        actual = indexed.get(row["path"])
        if dry_run:
            _check(actual is None, "计划新增通道已存在")
            continue
        _check(actual and actual.canonical_key == tag.canonical_key and actual.hmi_var_name == row["name"]
               and type(actual.hmi_var_id) is int and actual.hmi_var_id == row["id"]
               and actual.mcgs_kind == row["kind"] and actual.rw_dir == row["access"]
               and (online or actual.comment is None or actual.comment == tag.comment),
               f"新增绑定回读不一致 {tag.symbolic_path}")
        # Retain the actual native preimage for the locale repair before commit.
        if online and actual.comment is not None and actual.comment != tag.comment:
            tag = replace(tag, comment=actual.comment, content_hash="")
        upserts.append(replace(tag, hmi_var_id=actual.hmi_var_id, hmi_var_name=actual.hmi_var_name,
                               hmi_channel_path=actual.hmi_channel_path, rw_dir=actual.rw_dir,
                               alias_locked=item.alias_locked))
    return upserts


def _execute_offline(binding, target, sha, raw_root, items, dry_run, backup, *, rotated_at_close=False):
    with tempfile.TemporaryDirectory(prefix="stu-patch-") as directory:
        work = Path(directory)
        channels, info = _offline(binding, target, sha, work, raw_root, items, dry_run)
        _check(info.get("retired_channels") == [], f"仅新增禁止退役通道 {info.get('retired_channels')!r}")
        _check(info.get("preflight_passed") is True and info.get("committed") is (not dry_run)
               and type(info.get("table_count")) is int and info["table_count"] > 0
               and info.get("direction_policy") == binding.s7plus_direction_policy
               and all(info.get("proofs", {}).get(key) is True for key in PROOFS), "离线补丁审计未通过")
        upserts = _verified_adds(items, channels, info["allocations"], dry_run)
        if not dry_run:
            changes = info.get("changes", [])
            expected = {("WndDevice", info.get("device_row", str(binding.hmi_options.get("device_row", 1))), "lbObjects"),
                        ("System", "ObjData", "lbContext")}
            _check(info.get("independent_readback") is True and info.get("supported_archives_roundtrip") is True
                   and len(changes) == 2 and all(row["action"] == "field_changed" for row in changes)
                   and {(row["table"], row["key"], row["field"]) for row in changes} == expected
                   and info.get("source_sha256") == sha, "缺少独立回读或归档审计")
            _publish(target, work / "candidate.MCS", sha, info["project_sha256"], backup,
                     rotated_at_close=rotated_at_close)
        return channels, upserts, info


def execute_real(binding, items, *, dry_run, raw_root, expected_sha256, backup=None, run_id=None,
                 rotated_at_close=False, retiring_channels=(), reuse=None):
    mode = binding.hmi_mode
    _check(not reuse or (mode == "online_stu" and not retiring_channels), "仅允许在旧通道移除后在线复用原变量")
    _check(not retiring_channels or (dry_run is True and mode == "online_stu"), "待删通道仅可用于只读预检")
    _check(mode in ("offline_mcs", "online_stu") and type(dry_run) is bool, "未显式启用真实模式")
    target = _path(binding.hmi_project_path)
    _check(raw_root and _sha(target) == expected_sha256, "缺少采集证据或真实工程前像已变化")
    details, adds = [], []
    for item in items:
        tag = item.new_tag
        detail = McgsStuAdapter.to_operation(item, "cascade_rename")
        detail.update(simulated=False, dry_run=dry_run, accepted=False)
        details.append(detail)
        if (item.action != DiffAction.ADD or item.old_tag or item.requires_reference_check
                or not tag or tag.eligibility != "eligible" or tag.external_visible is False
                or tag.external_accessible is False):
            detail["reason"] = "真实同步仅支持已核准的增量新增，冲突、改名及删除须另行核对"
            continue
        # Validate persisted names again before dispatching the write.
        _add_name(binding, item, tag)
        detail["accepted"] = True
        adds.append(item)
    info = dict(simulated=False, execution_mode=mode, native_compile_verified=False,
                project_sha256=expected_sha256, committed=False)
    channels, upserts = [], []
    if adds:
        _approved_aliases(binding, adds)
        _check(len({i.canonical_key.casefold() for i in adds}) == len(adds), "新增选点重复")
        if not dry_run:
            _check_backup(target, expected_sha256, backup, online=mode == "online_stu",
                          rotated_at_close=rotated_at_close)
        args = (binding, target, expected_sha256, raw_root, adds, dry_run, backup)
        if mode == "offline_mcs":
            channels, upserts, info = _execute_offline(*args, rotated_at_close=rotated_at_close)
        else:
            channels, upserts, info = _execute_online(*args, retiring_channels=retiring_channels, reuse=reuse)
        for detail, tag in zip((d for d in details if d["accepted"]), upserts):
            detail.update(var_id=tag.hmi_var_id, rw_dir=tag.rw_dir, tag=tag.hmi_channel_path)
    info.update(run_id=run_id, dry_run=dry_run)
    return RealExecution(channels, upserts, [], details, info)


def _catalog_owner(row, saved, binding):
    from engine.core.naming import native_root
    actual = saved.get(row.hmi_channel_path)
    _check(actual and actual[:3] == (row.hmi_var_id, row.hmi_var_name, row.mcgs_kind),
           "在线通道与已保存原生通道身份不一致，请先保存工程")
    cpu, root, scope = actual[5:]
    if not cpu or not root or not native_root(row.hmi_channel_path, owner=root):
        return
    row.native_cpu, row.native_root = cpu, root
    if scope == "foreign" or scope == "selected" and binding.plc_cpu and not same_cpu(cpu, binding.plc_cpu):
        row.native_scope = "foreign"
    elif scope == "selected" and same_cpu(cpu, binding.plc_cpu):
        alias = binding.hmi_options.get("saved_root_alias")
        if not alias or alias == root:
            row.native_scope = "selected"


def _online_catalog(binding, bridge, manifest, selected=(), *, records=None, catalogs=None, saved=None, published=None):
    identity = (manifest or {}).get("plc")
    cpu = scoped_cpu(binding.plc_cpu, identity)
    if cpu != binding.plc_cpu:
        binding = replace(binding, plc_cpu=cpu)
    if selected:
        _verify_stu_project(binding)
    device, data = bridge.catalogs() if catalogs is None else catalogs
    rows = McgsStuAdapter.from_catalogs(device, data, binding.hmi_device, cpu=binding.plc_cpu,
                                        options=binding.hmi_options)
    if records is not None:
        protected = protected_ids(device["devices"], data["records"])
        records.extend(dict(r, is_system=True) if r["native_id"] in protected else r for r in data["records"])
    for row in rows:
        row.native_scope = "unknown"
        if saved is not None:
            _catalog_owner(row, saved, binding)
        elif published and row.hmi_channel_path in published:
            row.native_cpu, row.native_root = published[row.hmi_channel_path]
            _check(same_cpu(row.native_cpu, cpu), "发布通道与采集 CPU 归属不符")
            row.native_scope = "selected"
    if manifest:
        from .s7_cache import match_catalog
        from .stu_bindings import root_alias
        from engine.core.naming import native_root
        short = cpu.rsplit("/", 1)[-1]
        options = binding.hmi_options
        alias = options.get("saved_root_alias") or root_alias(options.get("root_aliases"), cpu)
        selectors = options.get("native_paths", {})
        selector_paths = set(selectors.values())
        paths = [row.hmi_channel_path for row in rows] + [s["tag"] for s in selected]
        detailed = "tags" in manifest
        if detailed:
            # The codec returns the actual boundary as well as the exact symbol.
            # Only a decoded saved owner may prove an absent top-level member.
            paths = {row.hmi_channel_path: row.native_root or None for row in rows}
            for entry in selected:
                paths.setdefault(entry["tag"], None)
            for raw in selectors.values():
                paths.setdefault(raw, None)
        mapping = match_catalog(binding, paths, manifest)
        if mapping is None:
            with tempfile.TemporaryDirectory(prefix="stu-map-") as work:
                _skill()[1].write_manifest(Path(work) / "source.json", manifest)
                mapping = _worker(Path(work), dict(catalog_paths=paths))

        def resolved(path):
            value = mapping.get(path)
            if isinstance(value, (list, tuple)):
                return value
            return native_root(path), value

        index_digest = None
        for index, row in enumerate(rows):
            path = row.hmi_channel_path
            root, symbol = resolved(path)
            raw = selectors.get(symbol) if symbol else None
            if saved is None and row.native_scope == "unknown":
                # A positive PLC identity can also be proved by the exact
                # selected native selector. Never infer retirement this way.
                if symbol and cpu and root == (alias or short) and raw == path:
                    row.native_cpu, row.native_root, row.native_scope = cpu, root, "selected"
            if row.native_scope == "selected":
                if path not in mapping or root != row.native_root:
                    row.native_scope = "unresolved"
                elif not symbol:
                    if path in selector_paths or not detailed or not identity:
                        row.native_scope = "unresolved"
                    else:
                        from engine.core.reconciler import IndexedStuChannel, stu_index_digest
                        if index_digest is None:
                            index_digest = stu_index_digest(manifest["tags"])
                        row = rows[index] = IndexedStuChannel(**vars(row), manifest_sha256=index_digest)
                elif raw or options.get("native_paths_file"):
                    raw_root, raw_symbol = resolved(raw) if raw else (None, None)
                    if (not raw_root or raw_root not in (cpu, short, row.native_root) or raw_symbol != symbol
                            or raw[len(raw_root):] != path[len(root):]):
                        row.native_scope = "unresolved"
            row.symbolic_path = symbol if symbol and not row.occupancy_only else path
            row.canonical_key = "tia::" + row.symbolic_path
        for entry in selected:
            root, symbol = resolved(entry["tag"])
            _check(root and symbol == entry["symbol"], "在线原生路径与 PLC 符号不一致")
            entry["source_root"] = root
    _check(len({row.hmi_channel_path.casefold() for row in rows}) == len(rows), "在线通道路径不唯一")
    active = [row.canonical_key.casefold() for row in rows if not row.occupancy_only]
    _check(len(set(active)) == len(active), "在线通道映射不唯一")
    return rows, {record["name"].casefold() for record in data["records"]}


def read_online(binding, *, raw_root=None, records=None, saved_types=None):
    """Read an explicitly connected Stu session. Never starts the editor."""
    from engine.core.sync_trace import current_scan
    binding = _verify_stu_project(binding)
    bridge = StuBridge.from_binding(binding)
    manifest = _manifest(binding, raw_root) if raw_root else None
    trace = current_scan()
    if trace and manifest and isinstance(bridge, StuBridge) and binding.hmi_mode == "online_stu":
        if trace.prefetched_catalogs:
            origin, catalogs, _ = trace.prefetched_catalogs
            _check(origin == (binding.hmi_project_path, binding.hmi_device, binding.hmi_options["device_row"],
                              _sha(Path(binding.hmi_options["connection"]))), "并行读取后 Stu 连接或设备已变化")
        else:
            catalogs = bridge.catalogs()
    else:
        catalogs = bridge.catalogs()
    unsaved = catalogs[0].get("device_doc_dirty") != 0 or catalogs[1].get("data_module_dirty") != 0
    saved = None
    if not unsaved and saved_types and any(d.get("channels") for d in catalogs[0]["devices"]):
        saved = saved_types()
    rows = _online_catalog(binding, bridge, manifest, records=records, catalogs=catalogs, saved=saved)[0]
    if trace and not trace.snapshot_complete:
        trace.preimage = (binding, catalogs)
        trace.hmi_preview |= unsaved
    if records is not None and unsaved:
        records[:] = [dict(record, unsaved_preview=True) for record in records]
    return rows


def _selector_root(cpu, rows, selected, alias=None):
    """Only a decoded selected owner or an unambiguous selector may supply the root."""
    from engine.core.naming import native_root

    roots, foreign = {}, set()
    for ch in rows:
        if ch.occupancy_only:
            if ch.native_scope == "foreign" and ch.native_root:
                foreign.add(ch.native_root.casefold())
            continue
        head = native_root(ch.hmi_channel_path, owner=ch.native_root or None)
        if head:
            roots[head.casefold()] = head
    paths = []
    for entry in selected:
        path = entry["tag"]
        owner = entry.get("source_root")
        if not owner and alias and path[:len(alias)].casefold() == alias.casefold():
            candidate = path[:len(alias)]
            owner = native_root(path, owner=candidate)
        head = native_root(path, owner=owner)
        _check(cpu and head and head.strip() and "\0" not in head and head.casefold() not in foreign,
               "S7Plus 选点缺少有效 CPU 根、DB 或标签表路径")
        paths.append((head, path[len(head) + 1:]))
    requested = {head.casefold(): head for head, _ in paths}
    if alias:
        root = roots.get(alias.casefold(), alias)
    elif len(roots) == 1:
        root = next(iter(roots.values()))
    elif len(requested) == 1:
        key, name = next(iter(requested.items()))
        root = roots.get(key, name)
    else:
        root = roots.get(cpu.rsplit("/", 1)[-1].casefold())
    _check(root and root.strip() and "\0" not in root, "在线 S7Plus 工程的 CPU 根别名有歧义")
    for entry, (head, rest) in zip(selected, paths, strict=True):
        _check(head.casefold() not in roots or head.casefold() == root.casefold(),
               "选点属于另一台已绑定的 CPU，请核对根别名")
        entry["tag"] = root + "." + rest
    return {cpu: root}


def _check_add_plan(plan, tags, items, existing_count, *, reuse=None, cpu=None):
    if cpu:
        from .stu_python import matches_project_rows
        _check(matches_project_rows(plan, cpu), "S7Plus 新增计划中的逐行 CPU 归属不符")
    reuse = reuse or {}
    expected = {t["tag"]: (t["var_name"], i.new_tag.mcgs_kind, t["rw_dir"])
                for t, i in zip(tags, items, strict=True)}
    rows = plan.get("channels")
    _check(isinstance(rows, list) and len(rows) == len(expected) == len(items)
           and plan.get("channels_before_count") == existing_count
           and plan.get("selected_count") == plan.get("planned_channels_added") == len(items)
           and all(type(plan.get(k)) is int for k in ("planned_channels_added", "planned_variables_created",
                                                      "selected_count"))
           and plan["planned_variables_created"] == len({i.hmi_var_name.casefold() for i in items}) - len(reuse)
           and reuse.keys() <= {i.hmi_var_name for i in items}
           and creation_matches(rows, reuse)
           and all(r.get("existing_channel") is False
                   and type(r.get("native_type")) is int and type(r.get("rw_dir")) is int for r in rows)
           and {r["tag"]: (r["var_name"], r["native_type"], r["rw_dir"]) for r in rows} == expected,
           "S7Plus 预检新增范围、变量名、类型或方向与确认项不符")


def _approved_edges(channels, retiring):
    """Match a deletion approval to the current device, never just a tag name."""
    from engine.core.reconciler import protected_name

    if not retiring:
        return set()
    bound = {(c.hmi_channel_path, c.hmi_var_name, c.hmi_var_id, c.mcgs_kind, c.rw_dir)
             for c in channels if not protected_name(c.hmi_var_name)
             and type(c.hmi_var_id) is int and 0 <= c.hmi_var_id < 0xffffffff
             and type(c.mcgs_kind) is int and type(c.rw_dir) is int}
    return {edge for edge in retiring if edge in bound and all(type(v) is int for v in edge[2:])}


def _replacement_owner(plan, cpu):
    aliases = plan.get("root_aliases")
    owner = cpu_key(aliases, cpu) if isinstance(aliases, dict) else None
    persisted, live = plan.get("persisted_project_key"), plan.get("live_project_key")
    return bool(owner and same_cpu(persisted, live) and all(same_cpu(key, cpu) and cpu_key(aliases, key) == owner
                                                           for key in (persisted, live)))


def _check_retiring_conflicts(plan, approved, cpu):
    """Project only approved old edges out of the read-only native plan.

    The native planner checks *all* current channels before any deletion.
    Never mutate its receipt or turn it into permission to write. The saved
    post-delete state must still pass a fresh publishable, bound plan.
    """
    conflicts = plan.get("naming_conflicts")
    _check(approved and isinstance(conflicts, list) and conflicts and all(isinstance(c, dict) for c in conflicts),
           "缺少本次待移除通道或原厂预检明细，请重新对比")
    old = {(path, name) for path, name, *_ in approved}
    pending = [c for c in conflicts if c.get("reason") not in
               ("new_tree_would_orphan_channel", "existing_channel_type_mismatch")
               or (c.get("tag"), c.get("var_name")) not in old]
    if pending or plan.get("unsupported_types") != []:
        raise StuPlanConflict(_plan_message(dict(plan, naming_conflicts=pending), []))
    from .stu_python import publication_released
    _check(_replacement_owner(plan, cpu) and plan.get("operation_phase") == "build_channel_plan"
           and plan.get("apply_available") is False and plan.get("replacement_apply_available") is True
           and publication_released(plan, required=True),
           "重导预检缺少当前设备工程键或原厂发布准备证明，禁止先解绑保存")


def _projected_adds(channels, names, retiring, selected, *, reuse=None):
    """Only an exact reviewed edge can vacate a path or a name for a replacement."""
    from engine.core.reconciler import protected_name

    existing, approved = set(), _approved_edges(channels, retiring)
    reserved, surviving = set(names), set()
    if reuse:
        # check_reuse pins the exact catalog identity. The only allowable
        # overlap here is that row, and only after its prior channel is gone.
        allowed = {name.casefold() for name in reuse}
        _check(not retiring and len(allowed) == len(reuse) and allowed <= reserved
               and reuse.keys() <= {alias for _, _, alias in selected}
               and all(c.hmi_var_name.casefold() not in allowed for c in channels),
               "待复用变量不存在、未获批准或原通道仍在")
        reserved.difference_update(allowed)
    for c in channels:
        edge = (c.hmi_channel_path, c.hmi_var_name, c.hmi_var_id, c.mcgs_kind, c.rw_dir)
        keys = (c.canonical_key.casefold(), c.hmi_channel_path.casefold())
        existing.update(keys)
        if edge in approved:
            reserved.discard(c.hmi_var_name.casefold())
        else:
            surviving.update(keys)
    if approved:
        reserved.update(c.hmi_var_name.casefold() for c in channels
                        if c.hmi_channel_path.casefold() in surviving)
    overlap = False
    for key, path, alias in selected:
        keys = {key.casefold(), path.casefold()}
        name = alias.casefold()
        _check(not (keys & surviving or name in reserved or protected_name(alias)),
               f"新增通道或变量名与现有目录冲突 {path} / {alias}")
        if keys & existing or name in names:
            overlap = True
    if len(approved) != len(retiring):
        raise StuPlanConflict("Stu 待删除或替换的通道身份已改变，未写入工程。请重新对比后再同步。")
    return approved if overlap else set()


def _replacement_plan(bridge, tags, sha, approved=()):
    """Ask the same pinned worker to resolve leaves, without binding old names.

    The native client exits 2 for a read-only plan with conflicts. Only its
    own request ID and unchanged connection can attest such a receipt.
    """
    op = "device-s7plus-plan"
    bridge.NATIVE = {**bridge.NATIVE, op: op}
    bridge._warm_commands = {op}
    previous_dirs = {path: direction for path, _, _, _, direction in approved}
    # A retiring channel must not force the old access mode onto its replacement.
    change = any(t["tag"] in previous_dirs and previous_dirs[t["tag"]] != t["rw_dir"] for t in tags)
    options = dict(bridge._native_target(), cache_file=str(bridge.cache), import_all=False,
                   cpu=bridge.binding.plc_cpu, skip_existing_channels=not change,
                   tags=[{"tag": row["tag"], "rw_dir": row["rw_dir"]} for row in tags],
                   bind_variables=False, auto_create_variables=False)
    previous = bridge.last_evidence
    try:
        plan = bridge._call(op, spec=options)
    except RuntimeError:
        folder = bridge.last_evidence
        if not folder or folder == previous or not (folder / "stdout.json").is_file():
            raise
        plan = json.loads((folder / "stdout.json").read_bytes())
        if not isinstance(plan, dict) or plan.get("status") != "plan_conflicts":
            raise
        bridge._identity(plan, op)
    _check(bridge.last_evidence and plan.get("request_id") == bridge.last_evidence.name
           and plan.get("queue_automatic_retry") is False and plan.get("automatic_retry") is False
           and len(bytes.fromhex(plan["queue_request_sha256"])) == 32
           and _sha(bridge.connection) == bridge._connection_sha.hex() and _sha(bridge.project) == sha,
           "重导预检期间请求、连接或工程已变化，请重新扫描")
    _check("full_path" not in options or plan.get("full_path") == options["full_path"],
           "重导预检的设备父路径不符")
    bridge._verify_ui(plan["driver_path"])
    return plan


def _check_replacement_plan(plan, binding, approved, tags, items, aliases, count, cache_sha):
    _check(plan.get("ok") is True and plan.get("read_only") is True
           and all(plan.get(k) is False for k in ("write_attempted", "saved", "tree_published",
                                                 "native_result_may_be_partial"))
           and plan.get("native_outcome_unknown", False) is False
           and plan.get("device") == binding.hmi_device and aliases_match(plan.get("root_aliases"), aliases, binding.plc_cpu)
           and plan.get("aglink_loaded") is True and plan.get("cache_sha256") == cache_sha
           and plan.get("unsupported_types") == [] and plan.get("channels_before_count") == count
           and plan.get("existing_channels_preserved") == count
           and plan.get("planned_variables_created") == 0 and plan.get("selected_count") == len(items),
           "重导预检未核实当前设备、AGLink 符号树或受支持的类型")
    conflicts = plan.get("naming_conflicts")
    from .stu_python import matches_project_rows, publication_released
    _check(matches_project_rows(plan, binding.plc_cpu, require_owner=True), "重导预检中的逐行 CPU 归属不符")
    old = {p: n for p, n, *_ in approved}
    if plan.get("status") == "plan_conflicts":
        _check(plan.get("operation_phase") == "build_channel_plan", "原厂重导预检阶段不符，请重新对比")
        _check_retiring_conflicts(plan, approved, binding.plc_cpu)
    else:
        _check(plan.get("status") == "planned" and plan.get("operation_phase") == "complete"
               and plan.get("apply_available") is True and _replacement_owner(plan, binding.plc_cpu)
               and conflicts == [], "当前设备工程键或可写状态未通过原厂重导预检")
        _check(publication_released(plan, required=True), "重导预检发布资源未确认释放，禁止先解绑保存")
    rows = {r["tag"]: r for r in plan["channels"]}
    _check(len(rows) == len(plan["channels"]) == len(items), "原厂重导预检选点数量不符")
    expected_added = len(rows.keys() - old.keys())
    _check(plan.get("planned_channels_added", expected_added) == expected_added,
           "重导预检的新增通道数量不符，请重新对比")
    for tag, item in zip(tags, items, strict=True):
        path, name = tag["tag"], tag["var_name"]
        row, prior = rows.get(path), old.get(path)
        native = row.get("native_rw_dir") if row else None
        _check(row and type(native) is int and native in (2, tag["rw_dir"])
               and type(row.get("rw_dir")) is int and row["rw_dir"] == tag["rw_dir"],
               f"重导的目标读写方向超出原厂能力或与审批不一致 {path}")
        _check(row.get("existing_channel") is (prior is not None)
               and row.get("create_variable") is False and type(row.get("native_type")) is int
               and row["native_type"] == item.new_tag.mcgs_kind and row.get("var_name") == (prior or ""),
               f"原厂重导预检的路径、类型或旧绑定不符 {path}")
        # The unbound plan has no target alias. Recompute automatic names but
        # preserve explicit names byte-for-byte, as in the bound native planner.
        _check(name == _add_name(binding, item, item.new_tag) and len(name.encode("utf-16-le")) <= 512,
               f"重导变量名与审批不符或超出原厂长度限制「{name}」")


def _add_save_proof(saved, info):
    if "ids_reindexed" in saved or "channel_obj_ids_verified" in saved:
        from .stu_reindex import verify_save
        _check(verify_save(saved) is False, "Stu 在线新增后原有变量编号发生重排，禁止重放")
        info.update({key: saved[key] for key in ("channel_obj_ids_verified", "ids_reindexed",
                     "post_save_compile_ran", "post_save_compile_verified", "post_save_compile_errors")
                     if key in saved})


def _tia_direction(tag):
    import re
    accessible = getattr(tag, "external_accessible", None)
    _check(getattr(tag, "external_visible", None) is not False and accessible is not False,
           "PLC 符号不可访问或不可见")
    writable = (accessible is True and getattr(tag, "external_writable", None) is True
                and getattr(tag, "is_input", None) is not True
                and (getattr(tag, "address_area", None) or "").upper() not in ("I", "E")
                and not any(re.fullmatch(r"%?[IE][XBWDL]?\d*(?:\.\d+)?(?::P)?",
                                         (getattr(tag, k, None) or "").strip(), re.I)
                            for k in ("logical_address", "root_logical_address")))
    _check(tag.access != "WO" or writable, "只写通道缺少明确的 PLC 写入授权")
    return {"RO": 0, "WO": 1, "RW": 2}[tag.access] if writable else 0


def _execute_online(binding, target, sha, raw_root, items, dry_run, backup, *, retiring_channels=(), reuse=None):
    from engine.core.comments import checked_comment
    from .stu_comments import repair_import
    check_online_budget("mcgs_stu", items)
    for item in items:
        checked_comment(item.new_tag.comment)
    manifest = _manifest(binding, raw_root, items)
    binding = replace(binding, plc_cpu=scoped_cpu(binding.plc_cpu, manifest.get("plc")))
    bridge = StuBridge.from_binding(binding)
    # Manual and mixed submissions should use the same isolated CLI worker
    # as automatic ADD, even outside an immediate watcher scan.
    if isinstance(bridge, StuBridge):
        bridge._warm_reads = True
        bridge._warm_commands = {bridge.SYNC}
    cache_sha = manifest.get("provenance", {}).get("aglink_cache_sha256")
    if cache_sha:
        _check(bridge.cache and _sha(bridge.cache) == cache_sha, "在线 S7Plus 缓存摘要与清单不符")
    # Folder names and quoting are resolved by the detached native tree.
    from engine.core.naming import native_path
    selected = []
    for item in items:
        tag = item.new_tag
        path = item.native_channel_path or native_path(binding, tag)
        direction = _tia_direction(tag)
        selected.append(dict(symbol=tag.symbolic_path, tag=path, var_name=item.hmi_var_name, rw_dir=direction))
    from engine.core.sync_trace import current_scan
    trace = current_scan()
    before = None
    if trace and trace.auto_route and trace.preimage:
        previous, before = trace.preimage
        _check(previous == binding, "自动提交前设备、符号或连接配置变化，请重新扫描")
    prior_records = [] if reuse else None
    rows, names = _online_catalog(binding, bridge, manifest, selected, catalogs=before, records=prior_records)
    native_count = len(rows)
    catalogs = before or getattr(bridge, "_last_catalogs", None)
    if isinstance(catalogs, (tuple, list)):
        device, = device_candidates(catalogs[0]["devices"], binding.hmi_device, binding.hmi_options)
        native_count = device["channel_count"]
    reuse = reuse or {}
    if reuse:
        from .stu_python import check_reuse
        _check(cache_sha and isinstance(bridge, StuBridge), "原地复用需要同源符号缓存和原生在线连接")
        check_reuse(reuse, prior_records, {i.hmi_var_name: i.new_tag.mcgs_kind for i in items},
                    (before or bridge._last_catalogs)[0]["devices"])
    # _match_manifest resolves group + symbol components independently of the
    # display root. Keep that validated suffix byte-for-byte for native planning.
    aliases = _selector_root(binding.plc_cpu, rows, selected, binding.hmi_options.get("saved_root_alias")) if cache_sha else None
    for item, row in zip(items, selected, strict=True):
        check_selection("mcgs_stu", binding.hmi_device, row["tag"], row["var_name"],
                        _reviewed_alias(binding, item), item.native_channel_path)
    approved = _projected_adds(rows, names, retiring_channels, [
        (i.canonical_key, row["tag"], i.hmi_var_name) for i, row in zip(items, selected, strict=True)], reuse=reuse)
    _check(not retiring_channels or dry_run and cache_sha, "重导必须先核对只读 AGLink 快照")
    # A disjoint ADD can use a full bound native plan even when there are
    # pending removals. Keep those approvals for the conflict projection.
    retiring = approved or set(retiring_channels)
    if dry_run:
        _check(_sha(target) == sha, "在线工程在预检期间已改变")
    else:
        _check_backup(target, sha, backup, online=True)
    tags = [{k: entry[k] for k in ("tag", "var_name", "rw_dir")} for entry in selected]
    if cache_sha:
        _check(_sha(bridge.cache) == cache_sha, "在线预检期间符号缓存已变化")
        if isinstance(bridge, StuBridge):
            bridge.pin_sync(items, aliases=aliases, project_sha256=sha, catalogs=before)
            if reuse:
                _check(bridge._pin is not None and bridge._session and bridge._session[3],
                       "原地复用缺少已核验的 v2 会话或本次设备与实时库快照")
                bridge._pin["reuse"] = {n: tuple(v) for n, v in reuse.items()}
            if dry_run and not reuse and not retiring_channels and bridge._pin and bridge._pin.get("fast") is True and rows:
                # Only an immediate automatic ADD has a one-shot, pinned
                # preimage. The official 04 and all pre-import checks run
                # immediately before 05 in the committed command. Public
                # preflight, initialization and delayed applies run full 01–04.
                return rows, [], dict(execution_mode="online_stu", simulated=False,
                                      native_compile_verified=False, preflight_passed=False,
                                      committed=False, project_sha256=sha, project_closed=False, project_reopened=False)
    if approved:
        projection = _replacement_plan(bridge, tags, sha, approved)
        _check_replacement_plan(projection, binding, approved, tags, items, aliases, native_count, cache_sha)
        _check(_sha(bridge.cache) == cache_sha and _sha(target) == sha, "重导预检期间工程或缓存已变化")
        return rows, [], dict(execution_mode="online_stu", simulated=False, requires_replan=True,
                              native_compile_verified=False, preflight_passed=True, committed=False,
                              project_sha256=sha, project_closed=False, project_reopened=False)
    try:
        report = bridge.online(tags=tags, dry_run=dry_run)
    except StuMissingProjectKey as missing:
        # A read-only native plan is a candidate for an explicitly authorized
        # first import only if its entire request still matches this scan.
        plan = missing.plan
        _check(not rows and cache_sha and _sha(bridge.cache) == cache_sha == plan.get("cache_sha256")
               and aliases_match(plan.get("root_aliases"), aliases, binding.plc_cpu) and _sha(target) == sha,
               "设备工程键缺失且缓存、别名或工程前像不一致，请重新扫描")
        _check_add_plan(plan, tags, items, 0, reuse=reuse, cpu=binding.plc_cpu)
        raise
    except StuPlanConflict as conflict:
        plan = conflict.plan
        if not (dry_run and cache_sha and retiring and plan and plan.get("status") == "plan_conflicts"
                and plan.get("write_attempted") is False and plan.get("aglink_loaded") is True):
            raise
        _check(plan.get("cache_sha256") == cache_sha == _sha(bridge.cache)
               and aliases_match(plan.get("root_aliases"), aliases, binding.plc_cpu) and _sha(target) == sha
               and plan.get("existing_channels_preserved", native_count) == native_count,
               "混合预检的原厂缓存、根别名或工程已改变")
        _check_retiring_conflicts(plan, retiring, binding.plc_cpu)
        from .stu_python import matches_project_rows
        _check(plan.get("read_only") is True and plan.get("native_outcome_unknown", False) is False
               and all(plan.get(key) is False for key in ("saved", "tree_published", "native_result_may_be_partial"))
               and matches_project_rows(plan, binding.plc_cpu, require_owner=True),
               "混合重导缺少原厂只读计划或逐行 CPU 归属证明")
        _check_add_plan(plan, tags, items, native_count, reuse=reuse, cpu=binding.plc_cpu)
        return rows, [], dict(execution_mode="online_stu", preflight_passed=True,
                              requires_replan=True, native_compile_verified=False,
                              committed=False, project_sha256=sha, project_closed=False, project_reopened=False)
    plan = report["stages"]["04_device_s7plus_plan"]
    from .stu_python import publication_released
    _check(publication_released(plan, required=bool(retiring)), "在线预检发布资源未确认释放，禁止继续或重放")
    if cache_sha:
        _check(_sha(bridge.cache) == cache_sha == plan.get("cache_sha256"),
               "在线原厂回执的 AGLink 摘要不符，请核实工程状态")
        _check(aliases_match(plan.get("root_aliases"), aliases, binding.plc_cpu),
               "S7Plus 原厂计划中的 CPU 根别名与选点不一致，请重新扫描" if dry_run else
               "S7Plus 写入回执中的 CPU 根别名与选点不一致，请核对原请求，禁止重放")
        _check(same_cpu(plan.get("live_project_key"), binding.plc_cpu) and plan.get("apply_available") is True
               and (not retiring or _replacement_owner(plan, binding.plc_cpu)),
               "S7Plus 在线工程键与绑定 CPU 不一致或未确认可写")
        _check_add_plan(plan, tags, items, native_count, reuse=reuse, cpu=binding.plc_cpu)
    info = dict(execution_mode="online_stu", simulated=False, native_compile_verified=not dry_run,
                project_closed=False, project_reopened=False,
                errors=0 if not dry_run else None,
                preflight_passed=True, committed=not dry_run,
                project_sha256=_sha(target), cache_sha256=plan.get("cache_sha256"),
                evidence_dir=str(bridge.last_evidence) if bridge.last_evidence else None)
    if dry_run:
        _check(info["project_sha256"] == sha, "在线预检期间工程发生了变化")
        return rows, [], info
    if "compile_delta" in report["stages"]:
        delta = report["stages"]["compile_delta"]
        info.update(compile_delta=delta, errors=delta["errors_after"], new_errors=delta["new_errors"],
                    native_compile_verified=delta["errors_after"] == 0)
    _add_save_proof(report["stages"].get("07_project_save", {}), info)
    records = []
    readback = bridge.verified_catalogs(report, after=True) if isinstance(bridge, StuBridge) else None
    published = {}
    if cache_sha:
        # The checked plan owns precisely its new leaves, never a pre-existing
        # channel with a similar prefix or a sibling's display name.
        roots = plan["root_aliases"]
        owner = cpu_key(roots, binding.plc_cpu)
        published = {r["tag"]: (owner, roots[owner]) for r in plan["channels"]}
    after, new_names = _online_catalog(binding, bridge, manifest, records=records, catalogs=readback,
                                       published=published)
    if cache_sha:
        _check(_sha(target) == info["project_sha256"] and _sha(bridge.cache) == cache_sha
               and {r["name"]: r["native_id"] for r in records} == report.get("verified_variable_ids"),
               "保存后独立回读的工程、符号缓存或变量 ID 发生变化，禁止重放")
        prior = {c.hmi_channel_path: c for c in rows}
        _check({c.hmi_channel_path: c for c in after if c.hmi_channel_path in prior} == prior,
               "写后独立回读发现原有通道或绑定发生变化，禁止重放")
    created = len({i.hmi_var_name.casefold() for i in items}) - len(reuse)
    _check(len(after) == len(rows) + len(items) and len(new_names) == len(names) + created
           and new_names == names | {i.hmi_var_name.casefold() for i in items}
           and info["project_sha256"] != sha, "在线保存后未确认精确增量")
    if reuse:
        check_reuse(reuse, records, {i.hmi_var_name: i.new_tag.mcgs_kind for i in items})
        _check(records[:len(prior_records)] == prior_records and info.get("channel_obj_ids_verified") is True,
               "绑定后原有变量或其排列顺序发生变化，禁止重放")
    by_path = {ch.hmi_channel_path: ch for ch in after}
    planned = {row["tag"]: row for row in plan["channels"]}
    allocations = [dict(path=t["tag"], name=t["var_name"], id=by_path[t["tag"]].hmi_var_id,
                        kind=planned[t["tag"]]["native_type"], access=planned[t["tag"]]["rw_dir"])
                   for t in tags]
    verified = _verified_adds(items, after, allocations, False, online=True)
    info.update(channel_count=len(after), variable_count=len(records), added_channel_count=len(verified),
                allocated_object_count=created, created_variable_count=created,
                reused_variable_count=len(reuse), catalog_readback=True)
    verified = repair_import(binding, items, verified, after, info, backup,
                             getattr(bridge, "_session", None), bridge.last_evidence)
    return after, verified, info


def _released(project):
    """An absent Jet sidecar alone does not prove that the MCS is unlocked."""
    if os.name != "nt" or project.with_suffix(".ldb").exists():
        return False
    import ctypes as ct
    from ctypes import wintypes as wt
    api = ct.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
    api.CreateFileW.restype = wt.HANDLE
    api.CloseHandle.argtypes = [wt.HANDLE]
    handle = api.CreateFileW(str(project), 0x80000000, 0, None, 3, 0x80, None)
    if handle == wt.HANDLE(-1).value:
        return False
    api.CloseHandle(handle)
    return True


class IsolatedStu:
    """Own an isolated test editor from launch to exit. No adoption by PID."""

    def __init__(self, editor, project, *, expected_sha256):
        from engine.core.orchestrator import _stu_processes
        self.project = _path(project)
        self.editor = Path(editor).resolve(strict=True)
        temp = Path(tempfile.gettempdir()).resolve()
        _check(self.editor.name.casefold() == "mcgssetstu.exe" and self.project.is_relative_to(temp)
               and self.project.stat().st_nlink == 1 and _sha(self.project) == expected_sha256
               and not _stu_processes() and _released(self.project), "隔离启动的程序、工程或释放状态不符")
        self._closing = False
        self._sidecars = tuple(Path(str(self.project) + s) for s in (".bak", ".user.bak"))
        self._fresh = not any(os.path.lexists(p) for p in self._sidecars)
        self._child = subprocess.Popen([str(self.editor), str(self.project)], cwd=self.editor.parent,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.pid = self._child.pid
        self.created = _stu_processes()[self.pid]

    def _check_child(self, bridge):
        from engine.core.orchestrator import _stu_processes
        info = json.loads(Path(bridge.connection).read_bytes())
        target = info["target"]
        _check(self._child.poll() is None and self.pid == self._child.pid == target["pid"]
               and target["creation_filetime"] == self.created == _stu_processes().get(self.pid)
               and info.get("family") == "stu" and info.get("status") == "connected"
               and self.editor == Path(target["editor"]).resolve()
               and self.project == Path(bridge.project).resolve(), "拒绝操作非本工具启动的隔离 Stu")

    def _empty(self, bridge):
        self._check_child(bridge)
        state = bridge.closed_state()
        _check(state["process_id"] == self.pid and state["creation_filetime"] == self.created
               and _released(self.project), "原生工程根、进程或 MCS 独占读未通过")
        return state

    def reopen(self, bridge):
        """Keep verified auto-backups outside the recovery search path on this test copy."""
        self._check_child(bridge)
        _check(self._fresh and not self._closing, "仅允许重开启动前没有备份的隔离副本")
        self._fresh = False
        state = bridge.wait_until_ready(0)
        _check(state["process_id"] == self.pid and state["creation_filetime"] == self.created,
               "重开前的 Stu 会话已变化")
        before = _sha(self.project)
        generated = [p for p in self._sidecars if os.path.lexists(p)]
        _check(all(stat.S_ISREG(p.lstat().st_mode) and p.stat().st_nlink == 1
                   for p in generated), "隔离自动备份必须是独立的常规文件")
        digests = {p: _sha(p) for p in generated}
        # The native F4 check may compact the container. Only a full table
        # comparison may substitute for byte equality on this fresh test copy.
        from engine.core.orchestrator import _compare_closed_stu
        verified = {before}
        for path, digest in digests.items():
            if digest not in verified:
                _compare_closed_stu(self.project, path, before, digest)
                verified.add(digest)
        parked = []
        if generated:
            folder = Path(tempfile.mkdtemp(dir=self.project.parent, prefix="stu-auto-backups-"))
            for path in generated:
                saved = folder / path.name
                _check(_sha(path) == digests[path] and not path.is_symlink(), "隔离自动备份已发生变化")
                os.rename(path, saved)
                _check(_sha(saved) == digests[path], "自动备份移存时已发生变化")
                parked.append(dict(path=str(saved), sha256=digests[path],
                                   logical_comparison=digests[path] != before))
        _check(not any(os.path.lexists(p) for p in self._sidecars) and _sha(self.project) == before,
               "重开前隔离工程或自动备份已变化")
        return dict(bridge.reopen_project(), parked_backups=parked)

    def shutdown(self, bridge, *, timeout=3, reclaim_empty=False):
        """Only the retained child handle may be reclaimed, after a second proof."""
        _check(not self._closing and type(timeout) is int and 1 <= timeout <= 120
               and type(reclaim_empty) is bool, "已请求退出或参数无效")
        self._check_child(bridge)
        self._closing = True
        close = bridge.close_project_clean()
        self._empty(bridge)
        disk = _sha(self.project)
        outcome = bridge._request_exit(self.pid, self.created, self.editor, timeout)
        result = dict(close=close, file_released=True, closed_sha256=disk, normal_exit=outcome, forced=False)
        if not outcome["exited"] and self._child.poll() is None:
            if not reclaim_empty:
                return dict(result, exited=False)
            state = self._empty(bridge)
            _check(disk == _sha(self.project), "等待退出期间 MCS 发生变化")
            # Popen retains the original kernel handle, even if the PID gets reused.
            self._child.terminate()
            result.update(forced=True, empty_recheck=state)
        result["exit_code"] = self._child.wait(timeout=10)
        _check(_released(self.project) and _sha(self.project) == disk, "退出后文件仍被占用或内容变化")
        return dict(result, exited=True)
