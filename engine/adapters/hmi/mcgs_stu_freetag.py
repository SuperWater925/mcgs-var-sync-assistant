"""Inovance FreeTag bridge for a specifically selected Stu device.

The isolated worker deals only with staged MCS copies. The parent publishes a
candidate only after independent readback and a second preimage/backup check.
The online route requires an already connected editor and never launches one.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from engine.bridge_paths import bridge_root
from engine.adapters.hmi.tool_runner import bridge_command as _ps, run_json as _run
from engine.adapters.hmi.stu_bindings import binding_matches, freetag_validation, status_id
from engine.core.comments import checked_comment, normalize_comment

DRIVER = "Inovance_EVOs_Ethernet_FreeTag"
PROOFS = ("before_roundtrip_exact", "after_roundtrip_exact", "inverse_exact", "tail_preserved")
DIRECTIONS = ("RO", "WO", "RW")
TCODES = {0: "BOOL", 1: "SINT", 2: "USINT", 3: "INT", 4: "UINT", 5: "DINT", 6: "UDINT",
          7: "LINT", 8: "ULINT", 9: "REAL", 10: "LREAL", 11: "STRING", 12: "WSTRING",
          15: "BYTE", 16: "WORD", 17: "DWORD", 18: "LWORD"}


def _require(value, message):
    if not value:
        raise ValueError(message)


_NOT_PROVIDED = object()


def _table_count(export, expected=_NOT_PROVIDED):
    tables = export.fp.get("fingerprints")
    _require(isinstance(tables, dict) and {"System", "WndDevice"} <= tables.keys()
             and (expected is _NOT_PROVIDED or type(expected) is int and expected == len(tables)),
             "Stu 核心表缺失或表数与指纹不一致")
    return len(tables)


def _is_freetag(ui_path):
    from engine.adapters.hmi.driver_registry import classify_ui_driver
    if classify_ui_driver(ui_path).driver_id == "inovance_freetag":
        return True
    # Unknown vendor/version on a read-only catalog. Any mutation still
    # goes through the explicit driver compatibility check.
    module = str(ui_path or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
    return module.endswith(".ui") and "freetag" in re.sub(r"[\s._-]", "", module)


def _sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _symbol(name):
    # The driver spells multidimensional IEC array indices as a chain of brackets.
    return re.sub(r"(?<=\d)\]\[(?=-?\d)", ",", name)


def _check_types(codec, tree):
    for entry in tree.types:
        if entry.kind == 0:
            try:
                spec = codec.resolve_iec_type(entry.name)
            except codec.CodecError:
                # Unused extension rows have no binding to validate.
                if any(leaf.type_name == entry.name for leaf in tree.flatten()):
                    raise
                continue
            _require((entry.tcode, entry.byte_size) == (spec.tcode, spec.byte_size),
                     f"FreeTag IEC 类型码或字节数不匹配 {entry.name}")


def _decode(codec, wd, od, request):
    from engine.adapters.hmi.mcgs_stu_bridge import _verify_archive_driver

    device = request["device"]
    archive = codec.WndDeviceArchive.parse(wd, device, request.get("full_path"))
    if request.get("changes"):
        _verify_archive_driver(request, archive.ui_path.value)
    _check_types(codec, archive.type_tree)
    version, objects = codec.parse_objdata_blob(od)
    _require(_is_freetag(archive.ui_path.value) and archive.encode() == wd
             and codec.serialize_objdata_blob(od, version, objects) == od,
             "FreeTag 设备、驱动或归档回环不匹配")
    stats = archive.validate(objects)
    names = {o.name.value.casefold(): o for o in objects}
    status = status_id(archive.system_channel, names)
    rows = []
    leaves = {leaf.plc_tag: leaf for leaf in archive.type_tree.flatten()}
    for ch in archive.channels:
        leaf = leaves[ch.plc_tag.value]
        obj = names.get(ch.hmi_name.value.casefold())
        _require(ch.rw_dir in (0, 1, 2) and (not ch.hmi_name.value or binding_matches(ch, obj)),
                 "FreeTag 通道方向或绑定变量不一致")
        rows.append(dict(path=leaf.plc_tag, name=obj.name.value if obj else "", var_id=obj.id if obj else None,
                         kind=ch.obj_kind, tcode=leaf.tcode, type_name=leaf.type_name,
                         comment=obj.comment.value if obj else None,
                         rw_dir=ch.rw_dir, raw_id=ch.obj_id, bound_flag=ch.bound_flag))
    meta = dict(device_name=archive.dev_name.value, driver=archive.driver_name.value, ui_path=archive.ui_path.value,
                full_path=list(archive.leaf.path),
                variable_count=len(objects), channel_count=len(rows),
                bound_count=stats["bound_obj_id_channels"], unbound_count=stats["unbound_obj_id_channels"],
                resolved_by_name=sum(bool(r["name"]) for r in rows), roundtrip_equal=True, status_variable_id=status)
    return archive, version, objects, dict(rows=rows, receipt=meta)


def _verify_delta(result, expected, sha, after, row_key, preview, *, target=None):
    applied, audit, compared = result
    for key in ("preflight_passed", "committed", "all_unlisted_fields_unchanged",
                "all_original_rows_preserved", "all_written_values_reread_equal"):
        _require(applied.get(key) is True, f"ACE 缺少必要证明 {key}")
    _require(applied["input_sha256"] == compared["left_sha256"] == sha
             and applied["output_sha256"] == audit["input_sha256"] == compared["right_sha256"] == after
             and after != sha, "事务、审计及独立文件摘要不一致")
    checks = [d for d in audit.get("freetag_devices_checked", []) if str(d.get("row_key")) == row_key]
    # Stu audit raises if ObjData does not round-trip and reports object_count.
    # Its Pro-only objects_roundtrip_equal field is absent for Stu.
    if target is not None:
        checks = [target]
    _require((target is not None or audit.get("supported_archives_roundtrip") is True
              and audit.get("unsupported") == [])
             and audit.get("object_count") == preview["variable_count"] and len(checks) == 1
             and checks[0].get("channel_count") == preview["channel_count"]
             and checks[0].get("roundtrip_equal") is True,
             "FreeTag 或 ObjData 独立回读失败")
    changes = compared["changes"]
    actual = {(c["table"], str(c["key"]), c["field"]): (c["before"], c["after"])
              for c in changes if c["action"] == "field_changed"}
    _require(actual == expected and compared["count"] == len(changes) == len(expected),
             "独立全表差异超出补丁或与其指纹不符")


def _plan(native, codec, export, work, request, wd, od, decoded):
    """Merge only selected leaves, then prove reviewed aliases and comments too."""
    row = request["row"]
    old, _, objects, _ = decoded
    adds = {r["tag"]: r for r in request["changes"] if r["add"]}
    updates = {r["tag"]: r for r in request["changes"] if not r["add"]}
    old_channels = {c.plc_tag.value: c for c in old.channels}
    _require(not old_channels.keys() & adds.keys() and updates.keys() <= old_channels.keys(),
             "新增路径已存在或注释更新目标缺失")
    old_names = {o.name.value.casefold() for o in objects}
    _require(not old_names.intersection(r["name"].casefold() for r in adds.values()), "新增变量名与已有对象冲突")
    if adds:
        report = codec.plan_freetag_sync(
            wd_raw=wd, od_raw=od, xml_path=work / "symbols.xml", device_name=old.dev_name.value,
            full_path=old.leaf.path, explicit_tags=list(adds), xml_mode="incremental",
            hmi_name_overrides={path: r["name"] for path, r in adds.items()},
            bind_mode="native-import", rw_mode="from-xml",
            reuse_existing_obj=len({r["name"].casefold() for r in adds.values()}) < len(adds))
        _require(all(report["proofs"].get(k) is True for k in PROOFS)
                 and report["effective_xml_mode"] == "incremental" and report["bind_mode"] == "native-import"
                 and report["rw_mode"] == "from-xml" and report["added_channel_count"] == len(adds)
                 and report["allocated_object_count"] + report["reused_object_count"] == len(adds),
                 "FreeTag 原始增量证明或选点数量不符")
        candidate, data = report["new_wd_raw"], report["new_od_raw"]
    else:
        candidate, data = wd, od
    doc, version, new_objects, _ = _decode(codec, candidate, data, request)
    by_name = {o.name.value.casefold(): o for o in new_objects}
    _require(len(new_objects) == len(objects) + len({r["name"].casefold() for r in adds.values()}), "ObjData 实际增量不符")
    paths = {c.plc_tag.value for c in doc.channels}
    _require(paths == old_channels.keys() | adds.keys(), "不允许隐式增删其他路径")
    original_comments = {}
    protected = {o.id for o in objects if o.name.value.startswith("$") or getattr(o, "is_system", False)}
    if updates:
        # Status aliases need not resemble the device name. Include status
        # slots from other parents and windows before touching any comment.
        for key in export.fp["fingerprints"]["WndDevice"]:
            window = (old.window if str(key) == str(row) else
                      codec.StuWindow.parse(export.blob("WndDevice", key, "lbObjects")))
            for leaf in window.leaves:
                status = leaf.status
                if status.hmi_name.value and (obj := by_name.get(status.hmi_name.value.casefold())):
                    protected.add(obj.id)
                if status.obj_id not in (0, 0xffffffff):
                    protected.add(status.obj_id)
    for ch in doc.channels:
        path = ch.plc_tag.value
        obj = by_name.get(ch.hmi_name.value.casefold())
        if path in old_channels:
            original = old_channels[path]
            _require(replace(ch, ch_index=original.ch_index).encode() == original.encode(),
                     f"已有通道记录发生非预期变化 {path}")
            if path in updates:
                r = updates[path]
                _require(obj and obj.id not in protected
                         and (obj.id, obj.name.value, obj.kind, ch.rw_dir)
                         == (r["id"], r["name"], r["kind"], r["rw_dir"])
                         and normalize_comment(original_comments.get(obj.id, obj.comment).value) == r["old_comment"],
                         f"更新前像不符 {path}")
                original_comments.setdefault(obj.id, obj.comment)
                obj.comment = codec.obj_arch.new_string(r["comment"])
        else:
            r = adds[path]
            _require(obj.kind == r["kind"] and (ch.obj_id, ch.bound_flag, ch.rw_dir) == (0, 0, r["rw_dir"]),
                     f"原厂导入字段不符 {path}")
            ch.hmi_name = codec.MfcString.new(r["name"])
            obj.name = codec.obj_arch.new_string(r["name"])
            obj.comment = codec.obj_arch.new_string(r["comment"])

    new_wd = doc.encode()
    new_od = codec.serialize_objdata_blob(od, version, new_objects)
    # Do not rely on the preliminary proof after inserting the reviewed aliases.
    check, v, back, preview = _decode(codec, new_wd, new_od, request)
    _require(check.parent_tail.encode() == old.parent_tail.encode(), "CDevHalTcpip 尾部改变")
    check.type_tree, check.channels = old.type_tree, old.channels
    original_objects = back[:len(objects)]
    for obj in original_objects:
        if obj.id in original_comments:
            obj.comment = original_comments[obj.id]
    restored_od = codec.serialize_objdata_blob(od, v, original_objects)
    _require(native.wrapped_like(wd, native.unwrapped(check.encode())) == wd
             and native.wrapped_like(od, native.unwrapped(restored_od)) == od,
             "别名和注释合并后逆向字节还原失败")
    proofs = dict.fromkeys(PROOFS, True)
    plan = dict(new_wd_raw=new_wd, new_od_raw=new_od, proofs=proofs, added_channel_count=len(adds),
                updated_metadata_count=len(updates), bind_mode="native-import", rw_mode="from-xml")
    patch = native.write_device_patch(export, row, work / "patch", wd, od, plan, driver_family="inovance-freetag")
    return Path(patch["manifest"]), preview, proofs


def _worker(request):
    # -I -B, private cwd. Only the installed skill supplies codec imports.
    skill = Path(request["skill"])
    sys.path.insert(0, str(skill / "scripts"))
    import native_tool as native
    import mcs_device_freetag as codec
    with freetag_validation(codec):
        return _run_archive(request, skill, native, codec)


def _run_archive(request, skill, native, codec):
    from sync_plc_to_hmi_offline import siemens_expected_delta  # same two-field patch format

    work = Path.cwd()
    def ps(*args):
        return _run([*_ps(skill), *args], cwd=work)

    def baseline(path, folder, digest):
        info = ps("baseline", "-Project", path, "-Out", work / folder)
        export = native.Export(info["export_directory"])
        _require(info["source_unchanged"] is True and info["project_family"] == "Stu"
                 and info["sha256"] == digest == _sha(path) == export.index["sha256"]
                 and _table_count(export, info["table_count"]), "McgsStu 基线或指纹不完整")
        return info, export

    def blobs(export):
        return export.blob("WndDevice", request["row"], "lbObjects"), export.blob("System", "ObjData", "lbContext")

    if request.get("inspect_xml"):
        tree, access = codec.parse_symbolconfiguration_xml(work / "symbols.xml")
        _check_types(codec, tree)
        return [dict(path=r.plc_tag, kind=r.hmi_kind, tcode=r.tcode, type_name=r.type_name,
                     rw_dir=access[r.plc_tag]) for r in tree.flatten()]

    sha, row = request["sha"], request["row"]
    path = work / "source.MCS"
    if request["changes"]:
        base, export = baseline(path, "before", sha)
    else:
        from engine.adapters.hmi.jet_inventory import JetInventory
        export = JetInventory(path, sha, "Stu")
    wd, od = blobs(export)
    decoded = _decode(codec, wd, od, request)
    result = decoded[3]
    info = result["receipt"]
    info.update(table_count=_table_count(export), device_row=row, project_sha256=sha, source_sha256=sha,
                preflight_passed=False, committed=False)
    if not request["changes"]:
        info["reader"] = "jet4"
        return result
    patch, preview, proofs = _plan(native, codec, export, work, request, wd, od, decoded)
    expected = siemens_expected_delta(patch, row, sha)
    allowed = {("System", "ObjData", "lbContext")}
    if any(c["add"] for c in request["changes"]):
        allowed.add(("WndDevice", row, "lbObjects"))
    _require(expected.keys() == allowed, "补丁缺少预期字段或超出白名单")
    dry = request["dry_run"]
    out = work / "candidate.MCS"
    applied = ps("apply", "-Project", base["snapshot"], "-Manifest", patch, "-Out", out,
                 *([] if dry else ["-Commit", "-ExportAfter", work / "committed"]))
    _require(applied["preflight_passed"] is True and applied["committed"] is (not dry)
             and applied["input_sha256"] == sha == _sha(path), "ACE 事务预检或源摘要不符")
    info.update(proofs=proofs, preflight_passed=True, bind_mode="native-import", rw_mode="from-xml",
                xml_mode="incremental", planned_channel_count=len(preview["rows"]))
    added = {change["tag"] for change in request["changes"] if change["add"]}
    info["pending_native_bindings"] = [
        dict(path=r["path"], raw_obj_id=r["raw_id"], bound_flag=r["bound_flag"],
             resolved_var_id=r["var_id"]) for r in preview["rows"] if r["path"] in added
    ]
    if dry:
        result["preview"] = preview["rows"]
        return result
    after = _sha(out)
    independent, reread = baseline(out, "independent", after)
    audit = native.audit(reread)
    compared = ps("compare", "-Left", base["fingerprints"], "-Right", independent["fingerprints"])
    _, _, objects, actual = _decode(codec, *blobs(reread), request)
    _require(actual == preview and audit["input_sha256"] == after and audit["object_count"] == len(objects),
             "独立回读与候选或文件身份不符")
    # Generic audit may classify a versioned, compressed or multi-device
    # window as opaque. Supply the independently decoded target's proof.
    _verify_delta((applied, audit, compared), expected, sha, after, row, preview["receipt"],
                  target=actual["receipt"])
    ids = {r["var_id"] for r in actual["rows"] if r["path"] in added}
    _require(len(ids) == len({r["name"].casefold() for r in request["changes"] if r["add"]})
             and all(obj.kind in (1, 2, 3) and obj.tail == [0, 2, 0]
             and obj.suffix[4] == 1 for obj in objects if obj.id in ids), "FreeTag 新增变量原厂字段异常")
    _require(actual == preview, "提交后重新读取的通道或变量与候选不符")
    info.update(before_channel_count=info["channel_count"], before_variable_count=info["variable_count"])
    info.update(actual["receipt"], project_sha256=after, committed=True, independent_readback=True,
                supported_archives_roundtrip=True, changes=compared["changes"],
                all_unlisted_fields_unchanged=True, all_original_rows_preserved=True,
                all_written_values_reread_equal=True)
    result["rows"] = actual["rows"]
    return result


if __name__ == "__main__":
    print(json.dumps(_worker(json.loads(sys.stdin.buffer.read())), ensure_ascii=False))
    raise SystemExit(0)


from engine.adapters.plc.inovance_ifa import check_ifa_symbol_source, normalize_iec
from engine.ir.models import DiffAction, HmiChannelSnapshot
from engine.core.rollback import restore_backup
from .auto_route import assert_offline_available
from engine.core.execution import writable
from .driver_registry import local_project_path
from .mcgs_stu import StuBridge, _add_name
from .mcgs_stu_bridge import (RealExecution, _path, _check_backup, _publish, _driver_context,
                              _projected_adds, _add_save_proof)


def _channel(row):
    symbol = _symbol(row["path"])
    tc = row["tcode"]
    _require(tc in TCODES and type(tc) is int and type(row["rw_dir"]) is int
             and row["rw_dir"] in (0, 1, 2), f"未知 FreeTag 类型或方向 {symbol}")
    canonical, kind, length = normalize_iec(row.get("type_name") or TCODES[tc])
    if not row.get("type_name"):
        # Live directory has no IEC subtype for code 6, nor a string capacity.
        if tc == 6:
            canonical = ""
        length = None
    _require(kind == row["kind"] and (type(row["var_id"]) is int and row["name"]
                                     or row["var_id"] is None and not row["name"]),
             f"通道与变量绑定不符 {symbol}")
    return HmiChannelSnapshot(canonical_key="ifa::" + symbol, symbolic_path=symbol,
                              hmi_channel_path=row["path"], hmi_var_id=row["var_id"],
                              hmi_var_name=row["name"], canonical_type=canonical, mcgs_kind=kind,
                              access=DIRECTIONS[row["rw_dir"]], rw_dir=row["rw_dir"],
                              comment=row.get("comment"), string_length=length, references=None)


def _selected(items, xml, *, online=False):
    selected = []
    by_symbol = {_symbol(r["path"]): r for r in xml}
    _require(len(by_symbol) == len(xml), "XML 包含歧义路径")
    for item in items:
        tag, old = item.new_tag, item.old_tag
        add = item.action == DiffAction.ADD
        _require((add and old is None and not item.requires_reference_check and not item.hmi_references)
                 or (item.action == DiffAction.UPDATE_METADATA and old),
                 "FreeTag 仅支持经核准的新增和注释更新，禁止隐式删改或改名")
        _require(tag and tag.platform == "inovance_ifa" and tag.eligibility == "eligible"
                 and tag.external_visible is not False and tag.external_accessible is not False
                 and tag.canonical_key == item.canonical_key == "ifa::" + tag.symbolic_path
                 and tag.symbolic_path == item.symbolic_path, "PLC 路径或外部访问权限不符")
        leaf = by_symbol.get(tag.symbolic_path)
        _require(leaf and leaf["kind"] == tag.mcgs_kind and DIRECTIONS[leaf["rw_dir"]] == tag.access
                 and normalize_iec(leaf["type_name"]) == (tag.canonical_type, tag.mcgs_kind, tag.string_length),
                 f"选点类型或权限与符号 XML 不一致 {tag.symbolic_path}")
        if online:
            _require(tag.rw_dir in (None, leaf["rw_dir"]) and
                     (tag.access == "RO" or tag.external_writable is not False),
                     f"FreeTag 通道方向与 XML 不符 {tag.symbolic_path}")
            _require(not item.native_channel_path or item.native_channel_path == leaf["path"],
                     "FreeTag 原厂通道与批准的 PLC 路径不符")
        name = item.hmi_var_name
        comment = checked_comment(tag.comment)
        _require(name and name.strip() == name and "\0" not in name and not name.startswith("$"),
                 "无效变量名称或注释")
        if not add:
            _require(old.canonical_key == tag.canonical_key and old.hmi_var_name == name
                     and old.hmi_channel_path == leaf["path"] and old.mcgs_kind == tag.mcgs_kind
                     and old.canonical_type == tag.canonical_type and old.string_length == tag.string_length
                     and old.access == tag.access and normalize_comment(old.comment) != comment,
                     "注释更新不得同时改变路径、类型、权限或别名")
        selected.append(dict(tag=tag.symbolic_path if online else leaf["path"],
                             kind=tag.mcgs_kind, name=name, comment=comment,
                             add=add, id=None if add else old.hmi_var_id,
                             old_comment=None if add else normalize_comment(old.comment),
                             rw_dir=leaf["rw_dir"] if add else old.rw_dir))
    _require(selected and len({s["tag"].casefold() for s in selected}) == len(selected),
             "选择为空或存在重复路径")
    shared = {}
    for spec in selected:
        key = spec["name"].casefold()
        signature = spec["kind"], spec["comment"], spec["id"], spec["name"]
        _require(shared.setdefault(key, signature) == signature, "共享变量的类型、注释或身份不一致")
    return selected


def _verify_requested(channels, items, specs, *, pending_note=False):
    mapped = {_symbol(c.hmi_channel_path): c for c in channels}
    _require(len(mapped) == len(channels), "目标通道重复")
    result = []
    for item, row in zip(items, specs, strict=True):
        actual = mapped.get(_symbol(row["tag"]))
        _require(actual and actual.canonical_key == item.canonical_key
                 and actual.hmi_var_name == row["name"] and actual.mcgs_kind == row["kind"]
                 and actual.rw_dir == row["rw_dir"] and actual.canonical_type == item.new_tag.canonical_type
                 and actual.string_length == item.new_tag.string_length
                 and (pending_note or actual.comment == row["comment"])
                 and (row["add"] or actual.hmi_var_id == row["id"]), "选点未正确回读")
        result.append(replace(item.new_tag, hmi_channel_path=actual.hmi_channel_path,
                              hmi_var_id=actual.hmi_var_id, hmi_var_name=actual.hmi_var_name,
                              rw_dir=actual.rw_dir, alias_locked=item.alias_locked))
    return result


class McgsStuFreeTagBridge:
    """FreeTag operations on a resolved Stu route."""

    def __init__(self, *, skill_root=None, work_root=None, runner=None):
        self.skill = bridge_root(skill_root)
        self.root = Path(work_root or Path(tempfile.gettempdir()) / "PlcMcgsSync-M4-iFA").resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.runner = runner or _run
        self.last_receipt = {}
        self._uncertain = False

    @staticmethod
    def _target(binding, *, online=False, writing=True):
        _require(binding.hmi_platform == "mcgs_stu", "需要 McgsStu FreeTag 设备")
        mode = "online_stu" if online else "offline_mcs"
        _require(binding.hmi_mode == mode, f"FreeTag 需要已解析的 {mode} 绑定")
        writable(binding, required=writing)
        if not online:
            assert_offline_available(binding)
        return _path(local_project_path(binding.hmi_project_path))

    def _worker(self, work, **options):
        return _run([sys.executable, "-I", "-B", "-X", "utf8", Path(__file__).resolve()],
                    cwd=work, payload=json.dumps(dict(skill=str(self.skill), **options)))

    def _offline(self, binding, work, target, sha, changes, dry):
        from .driver_registry import stu_disk_binding
        binding = stu_disk_binding(binding)
        row = str(binding.hmi_options.get("device_row", 1))
        path = binding.hmi_options.get("full_path")
        _require(re.fullmatch(r"\d+", row), "无效的 iWndDevID")
        source = work / "source.MCS"
        shutil.copyfile(target, source)
        _require(_sha(source) == sha, "读取前工程发生变化")
        result = self._worker(work, row=row, sha=sha, device=binding.hmi_device, changes=changes,
                              dry_run=dry, driver_context=_driver_context(binding),
                              full_path=path)
        info = result["receipt"]
        if "ui_path" in info and changes:
            from .driver_registry import verify_ui_driver
            verify_ui_driver(binding, info["ui_path"])
        _require((not binding.hmi_device or info["device_name"].casefold() == binding.hmi_device.casefold())
                 and _is_freetag(info.get("ui_path") or info["driver"]) and info.get("device_row") == row
                 and (path is None or info.get("full_path") == list(path))
                 and info["table_count"] >= 2 and info["source_sha256"] == sha == _sha(target)
                 and info["roundtrip_equal"] is True and info["channel_count"] == len(result["rows"]),
                 "离线回执归属、核心表或源文件摘要不符")
        info.update(simulated=False, execution_mode="offline_mcs_freetag", native_compile_verified=False)
        return result

    def read_offline(self, binding) -> list[HmiChannelSnapshot]:
        self.last_receipt = {}
        from .driver_registry import verify_project_driver
        target = self._target(binding, writing=False)
        sha = _sha(target)
        # A fast live binding may still carry its logical row. Recheck the
        # physical key and complete parent chain against this exact file.
        binding = verify_project_driver(binding, expected_sha256=sha)
        with tempfile.TemporaryDirectory(dir=self.root) as name:
            result = self._offline(binding, Path(name), target, sha, [], True)
            channels = [_channel(r) for r in result["rows"]]
            self.last_receipt = result["receipt"]
            return channels

    def _stage(self, binding, items, work, xml_path, expected_sha256, backup, dry_run, *, online):
        target = self._target(binding, online=online)
        _require(type(dry_run) is bool and _sha(target) == expected_sha256, "请核实 MCS 前像及执行模式")
        _require(items and len({item.item_id for item in items}) == len(items), "选点为空或变更编号重复")
        for item in items:
            if item.action == DiffAction.ADD:
                _require(item.new_tag is not None, "FreeTag 新增缺少 PLC 点位")
                _add_name(binding, item, item.new_tag)
        if not dry_run:
            _check_backup(target, expected_sha256, backup, online=online)
        src = Path(xml_path).resolve(strict=True)
        _require(src.suffix.lower() == ".xml" and src.is_file(), "需要 FreeTag 符号 XML")
        staged = work / "symbols.xml"
        shutil.copyfile(src, staged)
        _require(_sha(staged) == _sha(src), "XML 在暂存期间改变")
        check_ifa_symbol_source(staged, binding.plc_cpu, source=src)
        if online and self.runner is _run:
            from .stu_daemon import read_stu_data
            xml = read_stu_data(work, self.skill, "freetag_xml")
        else:
            xml = self._worker(work, inspect_xml=True)
        return target, _selected(items, xml, online=online), xml

    def _receipt(self, items, channels, upserts, info, run_id, dry_run):
        info.update(run_id=run_id, dry_run=dry_run, simulated=False)
        details = [dict(item_id=item.item_id, action=item.action.value, accepted=True,
                        simulated=False, dry_run=dry_run, tag=item.symbolic_path,
                        var_name=item.hmi_var_name, var_id=None if dry_run else upserts[n].hmi_var_id)
                   for n, item in enumerate(items)]
        self.last_receipt = info
        return RealExecution(channels, [] if dry_run else upserts, [], details, info)

    def execute_offline(self, binding, items, *, xml_path, expected_sha256, backup=None,
                        dry_run=True, run_id=None) -> RealExecution:
        self.last_receipt = {}
        items = list(items)
        with tempfile.TemporaryDirectory(dir=self.root) as name:
            work = Path(name)
            target, specs, _ = self._stage(binding, items, work, xml_path, expected_sha256,
                                           backup, dry_run, online=False)
            result = self._offline(binding, work, target, expected_sha256, specs, dry_run)
            info = result["receipt"]
            _require(info["preflight_passed"] is True and info["committed"] is (not dry_run)
                     and all(info["proofs"].get(k) is True for k in PROOFS),
                     "FreeTag 增量四重证明不完整")
            channels = [_channel(c) for c in result["rows"]]
            preview = [_channel(c) for c in result["preview"]] if dry_run else channels
            upserts = _verify_requested(preview, items, specs)
            if not dry_run:
                _require(info.get("independent_readback") is True
                         and info.get("supported_archives_roundtrip") is True,
                         "缺少独立回读证明")
                assert_offline_available(binding)
                _publish(target, work / "candidate.MCS", expected_sha256, info["project_sha256"], backup)
                info.update(backup_id=backup["backup_id"], published=True)
            return self._receipt(items, channels, upserts, info, run_id, dry_run)

    def rollback(self, binding, backup, *, expected_sha256):
        """Explicit recovery after confirming that this is still the expected candidate."""
        target = self._target(binding)
        _require(_sha(target) == expected_sha256 and Path(backup["source_path"]) == target,
                 "目标工程或备份已变化")
        receipt = restore_backup(backup["manifest_path"], expected_source=target, expected_record=backup,
                                 expected_project_sha256=expected_sha256, expected_bak_sha256=backup["bak_sha256"])
        _require(receipt["sha256"] == _sha(target) == backup["source_sha256"], "回滚文件回读失败")
        self.last_receipt = dict(receipt, simulated=False, execution_mode="offline_mcs_freetag",
                                 native_compile_verified=False)
        return self.last_receipt

    def build_online_command(self, binding, directory, *, op="sync", options=None):
        """FreeTag sync mutates memory even with --no-save. Never call it for preview."""
        connection = binding.hmi_options.get("connection")
        _require(connection and Path(connection).is_absolute(), "缺少已有 Stu 连接回执的绝对路径")
        project = self._target(binding, online=True, writing=op in ("sync", "project-save"))
        common = ["--connection", str(connection), "--project", str(project),
                  "--timeout", "180"]
        command = [*_ps(self.skill), "sync-plc-online"]
        folder = Path(directory).resolve()
        if op == "sync":
            from .stu_bindings import device_selector
            target = device_selector(binding.hmi_device, binding.hmi_options)
            device = (["--device=" + target] if target.startswith("-") else ["--device", target])
            return [*command, "sync", *common, *device,
                    "--xml", str(folder / "symbols.xml"), "--tags-file", str(folder / "tags.json"),
                    "--out-dir", str(folder), "--skip-existing-channels", "--no-save"]
        _require(op in ("device-catalog", "data-catalog", "project-save"), "不支持的在线操作")
        output = ["--out", str(folder / "save.json")] if op == "project-save" else []
        return [*command, "call", *common, *output, "--op", op, "--id", "ifa-" + uuid4().hex,
                "--options-json", json.dumps(options or {}, ensure_ascii=False)]

    def read_online(self, binding, *, xml_path=None, records=None) -> list[HmiChannelSnapshot]:
        self.last_receipt = {}
        target = self._target(binding, online=True, writing=False)
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            session = _FreeTagSession(self, binding, Path(directory))
            if xml_path is not None:
                shutil.copyfile(xml_path, Path(directory) / "symbols.xml")
                session.use_xml(self._worker(Path(directory), inspect_xml=True))
            sha = _sha(target)
            rows, variables, _ = session.snapshot()
            if records is not None:
                records.extend(dict(native_id=v[0], native_type=v[1], comment=v[2], name=v[3])
                               for v in variables.values())
            _require(_sha(target) == sha, "读取期间 Stu 工程已改变")
            from engine.core.sync_trace import current_scan
            trace = current_scan()
            if trace and not trace.snapshot_complete and records is not None:
                trace.preimage = (binding, session._last_catalogs)
            self.last_receipt = dict(execution_mode="online_stu_freetag", simulated=False,
                                     native_compile_verified=False, committed=False, project_sha256=sha,
                                     channel_count=len(rows), variable_count=len(variables),
                                     protected_variable_ids=sorted(session.protected_ids))
            return rows

    def execute_online(self, binding, items, *, xml_path, expected_sha256, backup=None,
                       dry_run=True, run_id=None, retiring_channels=(), reuse=None) -> RealExecution:
        """ADD or rebind a previously verified, now detached variable. Never replay a write."""
        _require(not self._uncertain, "存在未核实的在线写入结果，请按原请求回执核查，禁止重放")
        _require(reuse is None or isinstance(reuse, dict) and not (reuse and retiring_channels),
                 "FreeTag 原地复用必须在旧通道移除并保存后单独核验")
        reuse = dict(reuse or {})
        self.last_receipt = {}
        items = list(items)
        if any(i.action == DiffAction.UPDATE_METADATA for i in items):
            # Comments use the ID-preserving data editor. Never submit them
            # to the driver's channel-import operation.
            if xml_path:
                check_ifa_symbol_source(Path(xml_path).resolve(strict=True), binding.plc_cpu)
            from .stu_comments import comment_executor
            additions = [i for i in items if i.action == DiffAction.ADD]

            def append(**kw):
                return self.execute_online(binding, additions, xml_path=xml_path,
                                           expected_sha256=expected_sha256, run_id=run_id,
                                           retiring_channels=retiring_channels, reuse=reuse, **kw)

            with tempfile.TemporaryDirectory(dir=self.root) as folder:
                execute = comment_executor(binding, items, dict(snapshot_sha256=expected_sha256, run_id=run_id),
                                           Path(folder), add=append if additions else None)
                result = execute(dry_run=True)
                if not dry_run:
                    result = execute(dry_run=False, backup=backup)
                self.last_receipt = result.receipt
                return result
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            work = Path(directory)
            target, specs, xml = self._stage(binding, items, work, xml_path, expected_sha256,
                                             backup, dry_run, online=True)
            session = _FreeTagSession(self, binding, work)
            session.use_xml(xml)
            _require(not retiring_channels or dry_run is True, "在线新增提交前必须完成待删通道清理")
            before = session.snapshot(retiring_channels=retiring_channels, reuse=reuse, specs=specs)
            channels, variables, _ = before
            _projected_adds(channels, variables, retiring_channels, [
                (i.canonical_key, session.xml[r["tag"]]["path"], r["name"])
                for i, r in zip(items, specs, strict=True)], reuse=reuse)
            _require(_sha(target) == expected_sha256, "预检期间工程已改变")
            info = dict(execution_mode="online_stu_freetag", simulated=False,
                        project_closed=False, project_reopened=False,
                        preflight_passed=True, requires_replan=bool(retiring_channels),
                        direction_policy="from-xml", plc_read_only_count=sum(i.new_tag.access == "RO" for i in items),
                        project_sha256=expected_sha256, native_compile_verified=False, committed=False)
            if dry_run:
                return self._receipt(items, channels, [], info, run_id, True)
            _check_backup(target, expected_sha256, backup, online=True)
            evidence = self.root / ("online-" + uuid4().hex)
            evidence.mkdir()
            shutil.copyfile(work / "symbols.xml", evidence / "symbols.xml")
            _require(_sha(work / "symbols.xml") == _sha(evidence / "symbols.xml"), "在线符号 XML 暂存不符")
            # EnsureScalarVariable also writes a supplied comment on an existing
            # object. Rebind without modifying it and let repair_import patch only
            # an approved change after the ID, index and binding have been proven.
            tags = []
            for r in specs:
                tag = dict(tag=r["tag"], var_name=r["name"], native_type=r["kind"])
                if r["name"] not in reuse:
                    tag["comment"] = r["comment"]
                tags.append(tag)
            (evidence / "tags.json").write_text(json.dumps(tags, ensure_ascii=False), encoding="utf-8")
            session.work = evidence
            info.update(evidence_dir=str(evidence), backup_id=backup["backup_id"])
            self.last_receipt = info
            self._uncertain = True
            try:
                # The native import counts the complete device vector, including
                # a protected status row when the editor exposes one.
                compile_delta = session.import_and_check(len(items), session.native_channel_count, len(variables), len(reuse),
                                                         distinct=len({r["name"].casefold() for r in specs}))
                memory = session.snapshot()
                session.verify(before, memory, specs)
                _verify_requested(memory[0], items, specs, pending_note=True)
                _check_backup(target, expected_sha256, backup, online=True)
                # Do not force a rewrite/compaction of an unchanged ObjData table.
                created = len({r["name"].casefold() for r in specs}) - len(reuse)
                saved = session._call("project-save", spec={"save_device": True, "save_data": created > 0})
                session._check_save(saved, data=created > 0)
                _add_save_proof(saved, info)
                current = session.snapshot()
                session.verify(before, current, specs)
                _require(current == memory, "保存后通道或变量与 F4 后的目录不同")
                upserts = _verify_requested(current[0], items, specs, pending_note=True)
                after = _sha(target)
                _require(after != expected_sha256, "未能验证 Stu 工程落盘")
                if compile_delta:
                    info.update(compile_delta=compile_delta, new_errors=compile_delta["new_errors"])
                errors = compile_delta["errors_after"] if compile_delta else 0
                info.update(project_sha256=after, native_compile_verified=errors == 0, errors=errors,
                            committed=True, catalog_readback=True, independent_readback=False,
                            created_variable_count=created, reused_variable_count=len(reuse),
                            allocated_object_count=created,
                            channel_count=len(current[0]),
                            variable_count=len(current[1]))
                # The native data-edit setter requires a clean, saved data module.
                # An existing object retains its comment if the PLC supplied none.
                for n, tag in enumerate(upserts):
                    if tag.hmi_var_name in reuse and not tag.comment_available:
                        note = current[1][tag.hmi_var_name.casefold()][2]
                        upserts[n] = replace(tag, comment=normalize_comment(note), content_hash="")
                from .stu_comments import repair_import
                upserts = repair_import(binding, items, upserts, current[0], info, backup,
                                        session._session, evidence)
                notes = {c.hmi_var_id: normalize_comment(c.comment) for c in current[0]}
                _require(all(not item.new_tag.comment_available or
                             notes[tag.hmi_var_id] == tag.comment == spec["comment"]
                             for item, tag, spec in zip(items, upserts, specs, strict=True)),
                         "FreeTag 新增变量注释未通过最终回读")
            except Exception as error:
                info.update(outcome_unknown=True, automatic_retry=False, committed=False,
                            native_compile_verified=False)
                raise RuntimeError(f"在线写入后未完成验收，禁止重放。请核对 {evidence}。{error}") from error
            self._uncertain = False
            return self._receipt(items, current[0], upserts, info, run_id, False)


class _FreeTagSession(StuBridge):
    """Share the bound Stu identity and paginated data-catalog checks, not the S7Plus selector."""
    def __init__(self, bridge, binding, work):
        super().__init__(self.invoke)
        self.bridge, self.binding, self.work = bridge, binding, work
        self.project, self.device = binding.hmi_project_path, binding.hmi_device
        self.connection = Path(binding.hmi_options.get("connection") or "")
        _require(self.connection.is_absolute() and self.connection.is_file(), "未提供已连接的 Stu 回执")
        self.connection_sha = _sha(self.connection)
        self.xml = None

    def use_xml(self, leaves):
        self.xml = {_symbol(r["path"]): r for r in leaves}
        _require(len(self.xml) == len(leaves), "FreeTag XML 含歧义路径")

    def _identity(self, receipt, operation):
        super()._identity(receipt, operation)
        _require(all(type(receipt.get(k)) is int and receipt[k] > 0
                     for k in ("process_id", "thread_id", "creation_filetime"))
                 and all(re.fullmatch("[0-9a-fA-F]{64}", receipt.get(k) or "")
                         for k in ("engine_sha256", "engineering_delivery_scope_sha256")),
                 "Stu 引擎身份回执不完整")

    def invoke(self, op, *, spec=None):
        _require(_sha(self.connection) == self.connection_sha, "连接回执在操作中已改变")
        argv = self.bridge.build_online_command(self.binding, self.work, op=op, options=spec)
        if op == "project-save":
            pending = dict(request_id=argv[argv.index("--id") + 1], project=self.project,
                           connection_sha256=self.connection_sha, automatic_retry=False)
            (self.work / "save_request.json").write_text(json.dumps(pending), encoding="utf-8")
        if self.bridge.runner is _run:
            from engine.core.errors import process_json
            from .stu_daemon import run_stu
            from .stu_python import direct_argv
            command = direct_argv(*argv[argv.index("-File") + 1:])
            env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
            env.pop("PLCMCGSSYNC_STU_REVIEW", None)
            env.pop("PLCMCGSSYNC_STU_KEY", None)
            proc = run_stu(command, cwd=self.work, env=env, timeout=900 if op == "sync" else 210)
            response = process_json(proc, stage=f"Stu FreeTag {op}")
        else:
            response = self.bridge.runner(argv, cwd=self.work)
        if op == "project-save" and not (self.work / "save.json").exists():
            (self.work / "save.json").write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")
        _require(_sha(self.connection) == self.connection_sha, "连接回执在操作中已改变")
        return response

    def snapshot(self, *, retiring_channels=(), reuse=None, specs=()):
        devices = self._call("device-catalog", spec={"include_channels": True})
        rows = devices["devices"]
        _require(devices.get("read_only") is True and not devices.get("write_attempted")
                 and len(rows) == devices.get("device_count") == devices.get("total_device_count"),
                 "FreeTag 设备目录不完整")
        from .stu_bindings import device_candidates
        binding = getattr(self, "binding", None)
        options = getattr(binding, "hmi_options", {})
        if getattr(self, "_target_path", None):
            options = dict(options, full_path=self._target_path)
        matches = [d for d in device_candidates(rows, self.device, options)
                   if d.get("is_tag_device") and _is_freetag(d.get("ui_path"))]
        _require(len(matches) == 1, "设备或驱动不匹配，或有多个同名设备，请指定完整设备路径")
        dev = matches[0]
        if binding is not None:
            StuBridge._pin_device_path(self, dev)
        self.device = dev["name"]
        if binding is not None and getattr(binding, "hmi_device", self.device) != self.device:
            self.binding = replace(binding, hmi_device=self.device)
        if binding is not None and writable(binding):
            self._verify_ui(dev["ui_path"], module=dev.get("ui_module"))
        self.native_channel_count = len(dev["channels"])
        self.native_bound_count = sum(bool(ch.get("var_name")) for ch in dev["channels"])
        _require(self.native_channel_count == dev.get("channel_count")
                 and dev.get("bound_channel_count", self.native_bound_count) == self.native_bound_count,
                 "FreeTag 通道目录不完整")
        catalog = self.data_catalog()
        self._last_catalogs = devices, catalog
        records = catalog["records"]
        if reuse:
            from .stu_python import check_reuse
            _require(not catalog.get("data_module_dirty"), "请先保存要复用变量的实时数据库")
            check_reuse(reuse, records, {s["name"]: s["kind"] for s in specs}, rows)
        self.bound_name_count = len({c["var_name"].casefold() for c in dev["channels"] if c["var_name"]})
        variables = {r["name"].casefold(): (r["native_id"], r["native_type"], r.get("comment"),
                                          r["name"], r["index"], r.get("unit"), r.get("initial_text"))
                     for r in records}
        channels, seen, indices, metadata = [], set(), set(), []
        status = None
        _require(len(variables) == len(records), "FreeTag 实时库含歧义名称")
        from .stu_bindings import protected_ids, valid_vector_indices
        _require(valid_vector_indices(dev["channels"]), "FreeTag 通道位置缺失或重复")
        self.protected_ids = protected_ids(rows, records)
        for ch in dev["channels"]:
            path, alias = ch["tag_name"], ch["var_name"]
            # BatchLinkChannels addresses the native vector. Saved channel
            # numbers are distinct identities, and may retain gaps after delete.
            pos = ch["ch_index"]
            _require(type(pos) is int and pos not in indices and (0 <= pos <= 0x7fffffff or pos == -2)
                     and (not alias or alias.casefold() in variables), "FreeTag 通道索引或绑定不完整")
            indices.add(pos)
            var_id, kind, comment, name, *_ = (variables[alias.casefold()] if alias
                                              else (None, ch["var_type"], None, ""))
            _require(type(ch["var_type"]) is int and kind == ch["var_type"], "FreeTag 绑定类型不匹配")
            if pos == -2:
                _require(not alias or kind in (1, 2), "FreeTag 通讯状态槽类型不符")
                status = dict(ch)
                continue
            symbol = _symbol(path)
            _require(path and symbol.casefold() not in seen, "FreeTag 路径缺失或重复")
            seen.add(symbol.casefold())
            metadata.append((path, ch.get("extra_name"), ch.get("comment"), pos, ch["vector_index"]))
            leaf = self.xml.get(symbol) if self.xml is not None else None
            if (path, alias, var_id, kind, ch["rw_dir"]) in retiring_channels:
                leaf = None
            elif leaf and (leaf["kind"] != kind or leaf["tcode"] != ch["data_type"]):
                # An unrelated channel may be missing or have a new PLC
                # type. Report the actual HMI subtype without borrowing XML.
                leaf = None
            channels.append(_channel(dict(path=path, name=name, var_id=var_id, kind=kind, comment=comment,
                                          type_name=leaf["type_name"] if leaf else None,
                                          tcode=ch["data_type"], rw_dir=ch["rw_dir"])))
        others = [(d["name"], d.get("ui_path"), d.get("channels")) for d in rows if d is not dev]
        # Preserve the entire protected row through import, F4 and save while
        # excluding it from the PLC symbol list and XML-leaf lookup.
        others.extend((status, metadata))
        return channels, variables, others

    @staticmethod
    def verify(before, after, specs):
        old, variables, others = before
        current, records, remaining = after
        by_path = {c.hmi_channel_path: c for c in current}
        prior = {c.hmi_channel_path for c in old}
        _require(others[:-1] == remaining[:-1] and others[-1] == [r for r in remaining[-1] if r[0] in prior]
                 and all(by_path.get(c.hmi_channel_path) == c for c in old)
                 and len(current) == len(old) + len(specs), "其他通道发生改变或增量范围不符")
        _require(records.keys() == variables.keys() | {r["name"].casefold() for r in specs}
                 and all(records[k] == v for k, v in variables.items()), "已有变量发生改变或新增变量不符")

    def import_and_check(self, count, previous, variables, reused=0, *, distinct=None):
        report = self.invoke("sync")
        _require(report.get("ok") is True and report["device"] == self.device and not report["errors"]
                 and Path(report["project"]).resolve() == Path(self.project).resolve(), "在线同步回执身份不符")
        stages = report["stages"]
        _require(stages["capabilities"]["ok"] is True and "project_save" not in stages, "预期未保存的导入")
        imported = stages["device_freetag_import"]
        self._identity(imported, "device-freetag-import")
        self._verify_ui(imported["ui_path"], module=imported.get("ui_module"))
        created = (count if distinct is None else distinct) - reused
        # The native count covers *all* distinct variable names encountered
        # across the device vector, including preserved bindings and status.
        if reused:
            _require(type(imported.get("reused_variable_count")) is int
                     and imported["reused_variable_count"] == self.bound_name_count + reused
                     and imported.get("preserved_binding_count") == previous,
                     "FreeTag 复用对象或保留绑定数与批准范围不符")
        _require(imported.get("status") == "imported_unsaved" and imported.get("operation_phase") == "complete"
                 and imported["device_name"] == self.device
                 and all(imported.get(k) is True for k in ("xml_loaded_and_parsed", "tag_tree_updated", "write_attempted"))
                 and all(imported.get(k) is False for k in ("read_only", "automatic_retry", "project_saved",
                                                           "device_module_saved", "data_module_saved"))
                 and imported["channels_before_count"] == previous
                 and imported["channels_after_add_count"] == imported["channels_after_count"] == previous + count
                 and imported["bound_channels_after_count"] == self.native_bound_count + count
                 and imported["total_data_count"] == variables + created
                 and imported["requested_tag_count"] == imported["added_or_updated_channel_request_count"] == count
                 and type(imported.get("created_variable_count")) is int
                 and imported["created_variable_count"] == created and imported["skipped_existing_channel_count"] == 0,
                 "原厂 FreeTag 增量或保存时机不符")
        _require(stages["compile"].get("ok") is True, "未取得 F4 成功回执")
        original = json.loads((self.work / "05_compile.json").read_text(encoding="utf-8-sig"))
        self._identity(original, "compile")
        _require(all(original.get(k) == value for k, value in stages["compile"].items()),
                 "原厂 F4 回执与汇总不符")
        baseline, delta = stages.get("compile_before"), stages.get("compile_delta")
        if baseline is not None:
            self._identity(baseline, "compile")
        self._check_compile(original, baseline, delta)
        read = stages["readback_verify"]
        _require(read.get("readback_ok") is True and read["channels_before"] == previous
                 and read["channels_after"] == previous + count
                 and read["bound_channels_after"] == self.native_bound_count + count
                 and read["total_variables_after"] == variables + created
                 and all(read.get(k) == [] for k in ("missing_requested_tags", "unbound_requested_tags",
                                                      "missing_bound_variables", "broken_old_bindings")),
                 "FreeTag 在线全量回读不符")
        return delta if baseline is not None else None
