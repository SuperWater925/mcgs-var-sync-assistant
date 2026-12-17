"""Confirmation-only McgsStu cleanup. Never launch an editor or change the PLC.

Read-only inspection and ACE commits run in an isolated interpreter against a
private staging copy. Only the parent may publish an independently verified file.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, fields, replace
from pathlib import Path
import json
import os
import re
import shutil
import struct
import sys
import tempfile
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from engine.bridge_paths import bridge_root
from engine.adapters.hmi.mcgs_stu import StuBridge
from engine.adapters.hmi.mcgs_stu_bridge import RealExecution, _path, _check_backup, _publish, _released, _empty_archive
from engine.adapters.hmi.mcgs_stu_freetag import _run, _ps, _sha, _symbol, _check_types, _table_count
from engine.adapters.hmi.stu_bindings import (binding_matches as _binding_matches, freetag_validation,
                                              same_cpu, scoped_cpu, status_id)
from engine.adapters.plc.inovance_ifa import normalize_iec
from engine.adapters.plc.simaticml import _TYPES
from engine.core.reconciler import (
    HmiVariableRecord, ReconcileAction, ReconcileItem, _system, business_scanned, validate_cleanup_references,
    IndexedStuChannel, _as_channel, stu_index_digest,
)
from engine.core.rollback import restore_backup
from engine.ir.models import CanonicalTagIR, DiffItem, HmiChannelSnapshot, JsonModel

S7 = "siemens-s7plus"
FT = "inovance-freetag"
DELETE = "delete_channel_and_variable"
ORPHAN = "delete_variable"
REBIND = "rebind_channel_path"
UPDATE = "update"
CASCADE = "cascade_rename"
KEEP = "keep_hmi_alias"
OBJ = ("System", "ObjData", "lbContext")
PROOFS = ("before_roundtrip_exact", "after_roundtrip_exact", "inverse_exact", "tail_preserved")


def _require(ok, message):
    if not ok:
        raise ValueError(message)


@dataclass
class CleanupInventory(JsonModel):
    channels: list[HmiChannelSnapshot]
    variables: list[HmiVariableRecord]
    reference_map: dict
    receipt: dict

    def __post_init__(self):
        self.channels = [_as_channel(c) for c in self.channels]
        self.variables = [HmiVariableRecord(**v) if isinstance(v, dict) else v for v in self.variables]


def _s7_manifest(tags):
    """Keep the PLC owner and exact segments when rebuilding a detached index."""
    return dict(schema="mcgs-plc-tags/v1", driver_family=S7, tags=[
        dict(plc_tag=t.symbolic_path, symbol_parts=t.symbol_parts, gvl=t.container_name,
             container_kind=t.container_kind, db_number=t.db_number, unit_name=t.unit_name,
             folder_path=list(t.folder_path)) for t in tags if t.symbol_parts])


def _complete_unit(row):
    unit = row.get("unit_name")
    symbol = row["plc_tag"]
    if unit:
        return symbol.startswith(unit + "/")
    # A slash inside the declared PLC identifier is literal. An additional
    # unit qualifier without the corresponding structural field is not.
    return ("/" not in symbol or "/" in (row.get("gvl") or "")
            or any(isinstance(part, str) and "/" in part for part in row["symbol_parts"]))


def _identifier_patterns(names):
    return {key: re.compile(r"(?<![\w$])" + re.escape(key) + r"(?!\w)") for key in names if key}


def _matching_names(raw, patterns):
    """Decode each field once per encoding, even for a large deletion batch."""
    remaining = set(patterns)
    for encoding, offsets in (("utf-16le", (0, 1)), ("utf-8", (0,)), ("gb18030", (0,))):
        for offset in offsets:
            if not remaining:
                return
            text = raw[offset:].decode(encoding, errors="replace").casefold()
            for key in tuple(remaining):
                if key in text and patterns[key].search(text):
                    remaining.remove(key)
                    yield key


def _contains_name(raw, name):
    return any(_matching_names(raw, _identifier_patterns([name.casefold()])))


def _operation_cpu(request):
    cpu = request.get("cpu")
    mixed = request.get("mixed") or {}
    for key in ("manifest", "retirement_manifest"):
        manifest = mixed.get(key)
        if manifest is not None:
            _require(key != "retirement_manifest" or manifest.get("plc"), "退役清单缺少 CPU 身份")
            cpu = scoped_cpu(cpu, manifest.get("plc"))
    return cpu


class _Archive:
    """One editable span and the exact preimage of every surrounding device."""

    def __init__(self, wd, od, request, native, s7, ft):
        self.native, self.s7, self.ft = native, s7, ft
        self.wd, self.od = wd, od
        self.version, self.objects = s7.checked_objdata(od)
        self.ids, self.names = ft.obj_arch.validate_objects(self.objects)
        self.peer = b""
        self.peer_count = 0
        self.driver = request["driver"]
        self.approved_cpu_rename = request.get("approved_cpu_rename")
        self.root_owners = {}
        self.selected_root = None
        self.selected_cpu = _operation_cpu(request) if self.driver == S7 else None
        self.foreign_paths = set()
        self._scope_index = None
        self.leaves = {}
        self.empty_symbols = False
        self.full_path = request.get("full_path")
        if self.driver == S7:
            self.window = ft.StuWindow.parse(wd)
            name = request["device"]
            if name and "/" in name:
                self.full_path = self.full_path or name
                name = name.rsplit("/", 1)[-1]
            leaf = self.window.select(name, self.full_path,
                                      predicate=lambda x: s7.is_s7plus_ui(x.ui_path.value))
            self.leaf = leaf
            header = self.window.header
            self.prefix = struct.pack("<IBd", *header[:3]) + header[3].encode() + b"\x01\x00"
            try:
                payload = s7.DriverPayload.parse(leaf.payload)
                self.device = d = s7.S7PlusDevice(
                    0, leaf.name, leaf.driver, leaf.fields, leaf.ui_path, *leaf.parameters, leaf.status,
                    tuple(leaf.channels), payload, int.from_bytes(leaf.trailer, "little"))
            except s7.CodecError:
                if leaf.channels:
                    raise
                token = struct.pack("<HHH", 0xffff, 0, len(leaf.kind)) + leaf.kind
                body = b"".join((token, leaf.name.encode(), leaf.driver.encode(), leaf.fields, leaf.ui_path.encode(),
                                  struct.pack("<IIBI", *leaf.parameters), leaf.status.encode(),
                                  struct.pack("<II", 0, len(leaf.payload)), leaf.payload, leaf.trailer or bytes(2)))
                self.device = d = _empty_archive(s7, self.prefix + body).device
                self.empty_symbols = True
            if not self.empty_symbols:
                roots = s7.plc_roots(d.driver.tree)
                self.root_owners = {root.name: root.type_name for root in roots}
                cpu = self.selected_cpu
                if roots and cpu:
                    root = s7.select_root(d.driver.tree, cpu)
                    _require(same_cpu(root.type_name, cpu), "不能按显示别名推断 CPU 工程归属")
                    self.selected_root = root.name
            self.name, self.status = d.name.value, d.status
            for parts, typ, _ in (() if self.empty_symbols else d.driver.tree.iter_members()):
                path = ".".join(parts)
                _require(path not in self.leaves, "重复的设备符号路径")
                self.leaves[path] = (parts, typ)
        else:
            _require(self.driver == FT, "不支持的驱动")
            self.device = d = ft.WndDeviceArchive.parse(wd, request["device"], self.full_path)
            self.window, self.leaf = d.window, d.leaf
            self.name, self.status = d.dev_name.value, d.system_channel
            _check_types(ft, d.type_tree)
            d.validate(self.objects)
            self.leaves = {leaf.plc_tag: (None, leaf) for leaf in d.type_tree.flatten()}
        self.full_path = self.leaf.path
        if len(self.window.leaves) > 1 or self.leaf.parent:
            self.peer = self.window.plain[:self.leaf.start] + self.window.plain[self.leaf.end:]
        self.protected = (d.driver.encode() if self.driver == S7 else d.parent_tail.encode(),
                          self.peer, self.status.encode())
        _require(self.encode() == wd, "设备或 WndDevice 字节回环不符")
        self.channels = list(d.channels)
        self.by_path = {}
        self.bound = defaultdict(list)
        self.protected_ids = set()
        self.peer_ids = set()
        indices = set()
        for ch in self.channels:
            path = ch.plc_tag.value
            _require(path and path not in self.by_path and ch.ch_index >= 0 and ch.ch_index not in indices
                     and self.leaves.get(path, (None, None))[1] is not None,
                     f"设备通道序号重复、路径缺失或为占位符 {path}")
            indices.add(ch.ch_index)
            self.by_path[path] = ch
            if self.driver == S7 and self.leaves[path][0][0] != self.selected_root:
                self.foreign_paths.add(path)
            if not ch.hmi_name.value and (ch.obj_id, ch.bound_flag) in ((0, 0), (0xffffffff, -1)):
                continue
            obj = self.names.get(ch.hmi_name.value.casefold())
            _require(_binding_matches(ch, obj) and ch.rw_dir in (0, 1, 2), f"原始绑定无法核实 {path}")
            self.bound[obj.id].append(path)
            if path in self.foreign_paths:
                self.protected_ids.add(obj.id)
        self.foreign_signatures = (d.driver.tree.bound_signatures(self.foreign_paths)
                                   if self.foreign_paths else {})
        self._protect_peers(self.window, self.leaf)
        self.other_windows = {}
        ident = status_id(self.status, self.names)
        if ident is not None:
            self.protected_ids.add(ident)
            self.bound[ident].append(self.status.plc_tag.value or "通讯状态")

    def _protect_peers(self, window, selected=None):
        for leaf in window.leaves:
            if leaf is selected:
                continue
            self.peer_count += len(leaf.channels)
            for ch in (leaf.status, *leaf.channels):
                name = ch.hmi_name.value
                ids = set()
                if name and (obj := self.names.get(name.casefold())):
                    ids.add(obj.id)
                if ch.obj_id not in (0, 0xffffffff) and ch.obj_id in self.ids:
                    ids.add(ch.obj_id)
                for ident in ids:
                    if ch is leaf.status or getattr(ch, "ch_index", None) == -2:
                        self.protected_ids.add(ident)
                    else:
                        self.peer_ids.add(ident)
                    self.bound[ident].append(f"{'/'.join(leaf.path)}:{ch.plc_tag.value}")

    def encode(self):
        if self.driver == FT:
            return self.device.encode()
        return self.window.replace(self.leaf, self.device.status, self.device.channels, self.device.driver.encode())

    def variable(self, obj):
        name = obj.name.value
        system = (obj.kind not in (1, 2, 3) or name.startswith("$") or getattr(obj, "is_system", False)
                  or obj.id in self.protected_ids)
        return HmiVariableRecord(name, obj.id, obj.kind, obj.comment.value, system, tuple(self.bound[obj.id]))

    def channel(self, ch, indexes=None):
        path = ch.plc_tag.value
        parts, leaf = self.leaves[path]
        obj = self.names.get(ch.hmi_name.value.casefold())
        owner = {}
        snapshot = HmiChannelSnapshot
        if self.driver == S7:
            root = parts[0]
            scope = ("unknown" if self.selected_root is None else
                     "selected" if root == self.selected_root else "foreign")
            matches = self.s7._match_manifest(parts, *indexes) if indexes and scope == "selected" else []
            _require(len(matches) <= 1, f"PLC 标识无法唯一解析 {path}")
            table_keys = []
            if scope == "selected" and indexes:
                if matches and not _complete_unit(matches[0]):
                    scope, matches = "unresolved", []
                elif not matches and (self._disputed_scope(parts, indexes, table_keys) or self._needs_scope(parts)):
                    scope = "unresolved"
            owner = dict(native_cpu=self.root_owners[root], native_root=root, native_scope=scope)
            if table_keys or scope == "selected" and indexes and not matches:
                snapshot = IndexedStuChannel
                owner.update(manifest_sha256=self._scope_digest, disputed_table_keys=table_keys)
            # An HMI-only read can confirm a binding preimage, but cannot
            # establish that an unmapped symbol disappeared from the PLC.
            if scope in ("unknown", "unresolved") or (scope == "selected" and indexes is None):
                owner["unresolved_parts"] = list(self.s7._symbol_parts(parts[2:], native=True))
            symbol = matches[0]["plc_tag"] if matches else path
            canonical = _TYPES.get(leaf.name.upper(), leaf.name)
            length = None
            key = "tia::" + symbol
        else:
            symbol = _symbol(path)
            canonical, kind, length = normalize_iec(leaf.type_name)
            _require(kind == ch.obj_kind, "FreeTag 变量类型与驱动不符")
            key = "ifa::" + symbol
        return snapshot(canonical_key=key, symbolic_path=symbol, hmi_channel_path=path,
                        hmi_var_id=obj.id if obj else None, hmi_var_name=obj.name.value if obj else "",
                        mcgs_kind=ch.obj_kind, canonical_type=canonical, string_length=length,
                        comment=obj.comment.value if obj else None,
                        rw_dir=ch.rw_dir, access=("RO", "WO", "RW")[ch.rw_dir], references=None, **owner)

    @staticmethod
    def _needs_scope(parts):
        # A.B.C can mean either a folder/unit or a nested PLC member. A
        # missing manifest match cannot prove which container was exported.
        return len(parts) != 4 or parts[1].casefold() not in ("blocks", "tags")

    def _disputed_scope(self, parts, indexes, table_keys=None):
        """Use partial identities only to veto retirement, never to match a new binding."""
        def folded(segments):
            return tuple(p.casefold() if isinstance(p, str) else p for p in segments)

        if self._scope_index is not indexes:
            self._scope_index = indexes
            self._scope_digest = stu_index_digest(
                row for index in indexes for members in index.values() for row in members)
            self._relative_symbols = set()
            self._table_members = defaultdict(lambda: defaultdict(set))
            for group, index in zip(("tags", "blocks"), indexes, strict=True):
                for key, rows in index.items():
                    for row in rows:
                        unit = int(bool(row.get("unit_name")))
                        prefix = unit + len(row.get("folder_path", ()))
                        relative = folded(key[prefix:])
                        self._relative_symbols.add((group, relative))
                        if group == "tags":
                            # The table is not part of a TIA tag's PLC key. Keep the
                            # unit and the entire structured member, including indices.
                            for depth in {unit, prefix}:
                                identity = folded(key[:depth]), relative[1:]
                                self._table_members[depth][identity].add("tia::" + row["plc_tag"].casefold())
        group = parts[1].casefold()
        if group == "tags":
            candidates = set()
            # Skip one native segment before expanding indices: even a table
            # whose name ends in "[1]" is a single node in the saved tree.
            for depth, members in self._table_members.items():
                if len(parts) <= depth + 3:
                    continue
                scope = folded(self.s7._symbol_parts(parts[2:depth + 2], native=True))
                symbol = folded(self.s7._symbol_parts(parts[depth + 3:], native=True))
                candidates.update(members.get((scope, symbol), ()))
            if candidates:
                if table_keys is not None:
                    table_keys.extend(sorted(candidates))
                return True
        relative = self.s7._symbol_parts(parts[2:], native=True)
        return (group, folded(relative)) in self._relative_symbols

    def verify_other_roots(self, tree):
        owners = {m.name: m.type_name for m in self.s7.plc_roots(tree)}
        _require(all(owners.get(alias) == cpu for alias, cpu in self.root_owners.items())
                 and (not self.foreign_paths or
                      tree.bound_signatures(self.foreign_paths) == self.foreign_signatures),
                 "非目标 CPU、根别名或原通道符号身份发生变化")

    def verify_foreign_bindings(self, actual):
        if not self.foreign_paths:
            return
        self.verify_other_roots(actual.device.driver.tree)

        def records(archive):
            return [ch.encode() for ch in archive.channels if ch.plc_tag.value in archive.foreign_paths]

        _require(self.foreign_paths == actual.foreign_paths and records(self) == records(actual),
                 "非目标 CPU 的通道字节或顺序变化")
        for path in self.foreign_paths:
            obj = self.names.get(self.by_path[path].hmi_name.value.casefold())
            if obj:
                _require(obj.id in actual.ids and actual.ids[obj.id].encode() == obj.encode(),
                         "非目标 CPU 的变量或绑定发生变化")

    def audit(self, export, row):
        report = self.native.audit(export)
        # The generic audit may report a device as opaque. Its complete
        # channel envelope is verified separately here for every window.
        _require(report["object_count"] == len(self.objects) and report["input_sha256"] == export.index["sha256"],
                 "ObjData 数量或归档身份无法核实")
        rows = {key for table, key in export.rows if table == "WndDevice"}
        _require(rows == set(export.fp["fingerprints"]["WndDevice"]) and row in rows, "设备行清单不完整")
        for key in sorted(rows - {row}):
            window = self.ft.StuWindow.parse(export.blob("WndDevice", key, "lbObjects"))
            self.other_windows[key] = window
            self._protect_peers(window)
        return report

    def _windows(self):
        yield self
        for other in self.other_windows.values():
            if isinstance(other, _Archive):
                yield other

    def verify_compiled_ids(self):
        """Check the actual WndDevice tail, before channel() resolves aliases.

        S7Plus and FreeTag share DeviceChannel. A fresh, uncompiled import
        may have (0, 0) on disk; that suffices for inventory but does not
        prove v2 persisted an F4 binding. Only the separate status slot may
        use the factory sentinel. Unbound channels have no object ID to attest.
        """
        checked = 0
        for window in self._windows():
            status = window.status
            # Older archives store a separate status field with index 0.
            # Its structural position is authoritative on disk.
            _require(not status.hmi_name.value or status.bound_flag == -1,
                     "通讯状态槽绑定异常")
            # Also checks the alias/kind for a named 0xffffffff status.
            status_id(status, self.names)
            for ch in window.channels:
                if not ch.hmi_name.value and (ch.obj_id, ch.bound_flag) in ((0, 0), (0xffffffff, -1)):
                    continue
                obj = self.names.get(ch.hmi_name.value.casefold())
                _require(obj and obj.name.value.casefold() == ch.hmi_name.value.casefold() and obj.kind == ch.obj_kind
                         and ch.bound_flag == -1 and 0 <= ch.obj_id < 0xffffffff and ch.obj_id == obj.id,
                         f"设备 {window.name} 通道 {ch.plc_tag.value} 未编译或原始变量编号与实时库不一致")
                checked += 1
        return dict(channel_obj_ids_verified=True, compiled_channel_count=checked,
                    zero_dangling_channels=True, dangling_channel_count=0)

    def verify_s7_addition(self, wd, od, plan, allocations):
        """Compare the physical leaf and all original records to the unseeded input."""
        _require(self.driver == S7 and plan.get("retired_channels") == [],
                 f"仅新增禁止退役通道 {plan.get('retired_channels')!r}")
        s7 = self.s7
        before = s7.checked_archive(wd).select(selector=tuple(plan["device_indices"]))
        old = before.device
        index = next(i for i, leaf in enumerate(self.window.leaves) if leaf is self.leaf)
        _require(before._identity() == (tuple(self.full_path), (index,))
                 and list(self.full_path) == plan["device_path"] and self.name == plan["device_name"]
                 and self.device.ui_path.value == plan["ui_path"] and self.status.encode() == old.status.encode(),
                 "新增前后设备路径、索引、驱动或通讯状态变化")
        version, objects = s7.checked_objdata(od)
        s7._audit_bindings(old, objects)
        count = len(old.channels)
        if count:
            paths = s7._unique_channels(old)
            saved = old.driver.tree.bound_signatures(paths)
            _require(len(saved) == count and saved == self.device.driver.tree.bound_signatures(paths),
                     "新增改变了存量符号层级、数组或标量身份")
        _require(len(self.channels) == count + len(allocations) and len(allocations) == plan["added_channel_count"]
                 and all(a.encode() == b.encode() for a, b in zip(old.channels, self.channels[:count], strict=True)),
                 "新增改变了存量通道顺序、方向、参数或绑定")
        _require(self.version == version and len(self.objects) == len(objects) + plan["allocated_object_count"]
                 and s7.serialize_objdata_blob(od, version, self.objects[:len(objects)]) == od,
                 "新增改变了原始 ObjData ID、内容或顺序")
        # Revert only authorized driver fields, keeping all other bytes from
        # the candidate, including the entire parent and sibling envelopes.
        inverse = s7.DriverPayload.parse(self.leaf.payload)
        rename = s7.checked_cpu_rename(old.driver, inverse.cache, self.approved_cpu_rename, inverse.tree)
        roots = {m.type_name.casefold(): m.name for m in s7.plc_roots(inverse.tree)}
        for member in s7.plc_roots(old.driver.tree):
            key = rename.new_cpu if rename and rename.old_cpu == member.type_name else member.type_name
            _require(roots.get(key.casefold()) == member.name, "存量 CPU 根或显示别名未按授权保留")
        _require(inverse.project_list == s7.project_list_for(old.driver, inverse.tree, rename=rename),
                 "存量 CPU 顺序或工程标志变化")
        inverse.cache, inverse.tree = old.driver.cache, old.driver.tree
        inverse.project_list = old.driver.project_list
        restored = self.window.replace(self.leaf, self.status, self.channels[:count], inverse.encode())
        _require(restored.startswith(s7.envelope.MARKER) == wd.startswith(s7.envelope.MARKER)
                 and s7.envelope.pack_like(wd, s7.envelope.unpack_if_wrapped(restored)) == wd,
                 "新增改变了非目标设备、网络或受保护的归档字段")
        new_ids = {o.id for o in self.objects[len(objects):]}
        _require(new_ids == {a["id"] for a in allocations}, "新增变量 ID 范围不符")
        for ch, row in zip(self.channels[count:], allocations, strict=True):
            obj = self.ids[row["id"]]
            _require(ch.plc_tag.value == row["path"] and ch.ch_index == row["ch_index"]
                     and ch.hmi_name.value == obj.name.value == row["name"]
                     and ch.rw_dir == row["access"] and ch.obj_kind == obj.kind == row["kind"]
                     and ch.obj_id == ch.bound_flag == 0, "新增通道顺序、方向或变量绑定不符")
        return dict(original_channel_count=count, original_variable_count=len(objects),
                    existing_channel_and_objdata_records_exact=True, sibling_bytes_exact=True)

    def verify_links(self, proof):
        """Rejoin each channel by name and ID, including protected rows and status links."""
        removed = set(proof["removed_var_ids"])
        names = {name.casefold() for name in proof["removed_var_names"]}
        _require(not removed.intersection(self.ids) and not names.intersection(self.names),
                 "实时库仍有待删对象或复用了刚删除的名称、ID")
        checked = 0
        for window in self._windows():
            for ch in (window.status, *window.channels):
                name = ch.hmi_name.value
                if not name and (ch.obj_id, ch.bound_flag) in ((0, 0), (0xffffffff, -1)):
                    continue
                obj = self.names.get(name.casefold())
                _require(_binding_matches(ch, obj, status=ch is window.status)
                         and obj.id not in removed and name.casefold() not in names,
                         f"设备 {window.name} 仍有悬空通道或 ID 错配：{ch.plc_tag.value}")
                checked += 1
        # A peer can be an opaque driver. Its common envelope, IDs and
        # names are known even when its private binding flags are not.
        renamed = {r["var_id"] for r in proof["renamed_variables"] if r["old_name"] != r["new_name"]}
        affected = removed | renamed
        names.update(r["old_name"].casefold() for r in proof["renamed_variables"] if r["var_id"] in renamed)
        for window in (self.window, *self.other_windows.values()):
            if isinstance(window, _Archive):
                continue
            for leaf in window.leaves:
                if leaf is self.leaf:
                    continue
                for ch in (leaf.status, *leaf.channels):
                    _require((ch.obj_id in (0, 0xffffffff) or ch.obj_id not in affected)
                             and ch.hmi_name.value.casefold() not in names, "其他设备仍绑定待删除或改名的变量")
        for change in proof["renamed_variables"]:
            ident, new = change["var_id"], change["new_name"]
            ch = self.by_path.get(change["new_path"])
            _require(ch and ch.hmi_name.value == self.ids[ident].name.value == new
                     and sorted(self.bound[ident]) == sorted(change.get("bound_paths", [change["new_path"]]))
                     and all(self.by_path[p].hmi_name.value == new for p in self.bound[ident]),
                     "级联改名后通道、变量名或 ID 不符")
        return dict(zero_dangling_channels=True, dangling_channel_count=0, checked_channel_bindings=checked)

    def references(self, export, variables, audit):
        """Cross-check selected names in the staged database, independent of the caller's map.

        This bounded static scan reports business usage separately from
        protected device links. Only the former can be manually overridden.
        """
        if not variables:
            return {}
        names = {v.var_name.casefold(): v for v in variables}
        patterns = _identifier_patterns(names)
        hits = defaultdict(set)
        unknown = []
        gaps = defaultdict(set)
        # Device edges were joined by alias and ID during archive parsing.
        # Neither the PLC symbol store nor a driver's private binary state
        # is a script reference to a similarly named HMI variable.
        ids = {v.var_id: key for key, v in names.items()}
        # Omit only the defining CString of each verified ObjData row.
        # Preserve comments, alarms and grouped members for business scanning.
        obj_data = b"".join(o.encode()[len(o.name.encode()):] for o in self.objects)
        for key, v in names.items():
            obj = self.ids[v.var_id]
            if obj.alarm_extension or obj.members:
                hits[key].add("ObjData/报警或组索引")
            if not v.bound_channels and obj.suffix[4]:
                gaps[key].add("未解析的设备关联标志")
        for obj in self.objects:
            for member in obj.members:
                key = member.value.casefold()
                if key in names:
                    hits[key].add(f"ObjData/变量组/{obj.name.value}")
        id_columns = {"Alarm": ("iDataObjID", "iRelatePointID"), "Data": ("iDataID", "ArgvObjID"),
                      "DDEConnection": ("iDataID",), "DDEConnectionPoint": ("iDataID",)}
        for (table, row), record in export.rows.items():
            for column in id_columns.get(table, ()):
                if column not in record:
                    unknown.append(f"{table}/{column}")
                elif record[column] is not None:
                    val = record[column]
                    if type(val) is not int:
                        unknown.append(f"{table}/{column}")
                    elif val in ids:
                        hits[ids[val]].add(f"{table}/{row}/{column}")
            for field, value in record.items():
                if field in ("table", "row_key"):
                    continue
                if (table, row, field) == OBJ:
                    raw = obj_data
                elif table == "WndDevice" and field == "lbObjects":
                    continue
                elif isinstance(value, dict) and "file" in value:
                    raw = self.native.unwrapped(export.blob(table, row, field))
                elif isinstance(value, str):
                    raw = value.encode("utf-16le")
                elif value is None or type(value) in (int, bool, float):
                    continue
                else:
                    unknown.append(f"{table}/{row}/{field}")
                    continue
                for key in _matching_names(raw, patterns):
                    hits[key].add(f"{table}/{row}/{field}")
        return {key: dict(var_name=v.var_name, var_id=v.var_id, is_system=v.is_system,
                          device_channels=list(v.bound_channels), external_references=sorted(hits[key]),
                          scan_complete=not unknown and not gaps[key], uncovered_areas=sorted(set(unknown) | gaps[key]),
                          project_sha256=export.index["sha256"], scope="offline_static_tables")
                for key, v in names.items()}

    def s7_path(self, tag):
        """Match the full native path or a unique, structured PLC symbol."""
        if not tag.symbol_parts and tag.symbolic_path in self.leaves:
            path = tag.symbolic_path
        else:
            manifest = _s7_manifest([tag])
            _require(manifest["tags"] and _complete_unit(manifest["tags"][0]), "同树 PLC 软件单元身份不完整")
            indexes = self.s7._index_manifest(manifest)
            matches = [p for p, (parts, leaf) in self.leaves.items()
                       if leaf and len(parts) >= 2 and parts[0] == self.selected_root
                       and self.s7._match_manifest(parts, *indexes)]
            _require(len(matches) == 1, f"同树 PLC 符号缺失或歧义 {tag.symbolic_path}")
            path = matches[0]
        _require(self.leaves[path][0][0] == self.selected_root and (
                 not tag.hmi_channel_path or path == tag.hmi_channel_path), "新 PLC 符号与原生路径或 CPU 不匹配")
        return path

    def rebind_target(self, ch, tag, xml, changing=(), symbols=None):
        """Require the same native PLC and type, never derive an address from an alias."""
        old = ch.plc_tag.value
        if symbols:
            new = symbols["destinations"][old]
            _require(not tag.hmi_channel_path or tag.hmi_channel_path == new, "新缓存与改绑目标路径不同")
        else:
            new = self.s7_path(tag) if self.driver == S7 else tag.hmi_channel_path or tag.symbolic_path
        _require(new and new.casefold() not in {p.casefold() for p in self.by_path if p not in changing}
                 and tag.mcgs_kind == ch.obj_kind and tag.eligibility == "eligible"
                 and tag.external_accessible is not False and tag.external_visible is not False
                 and tag.access == ("RO", "WO", "RW")[ch.rw_dir]
                 and not (tag.external_writable is False and tag.access != "RO")
                 and tag.canonical_type == self.channel(ch).canonical_type,
                 "改绑目标已占用、类型不符或访问不一致")
        if self.driver == S7:
            parts, typ = self.leaves[old]
            leaves = symbols["leaves"] if symbols else self.leaves
            dest, target = leaves.get(new, (None, None))
            _require(tag.platform == "tia_portal" and tag.canonical_key == "tia::" + tag.symbolic_path
                     and dest and target and dest[0].casefold() == parts[0].casefold()
                     and dest[1].casefold() in ("blocks", "tags")
                     and typ == target and (target.access == ch.rw_dir
                                            or symbols and target.access == 2 and ch.rw_dir == 0)
                     and ("[" in old) == ("[" in new), "S7Plus 同源树未证实改绑路径或类型")
        else:
            _require(tag.platform == "inovance_ifa" and tag.canonical_key == "ifa::" + tag.symbolic_path
                     and _symbol(new) == tag.symbolic_path and xml is not None,
                     "FreeTag 改绑须提供核实的同源新符号 XML")
            updated, access = self.ft.parse_symbolconfiguration_xml(xml)
            _check_types(self.ft, updated)
            rows = updated.flatten()
            leaves = {r.plc_tag: r for r in rows}
            _require(len(leaves) == len(rows), "新符号 XML 包含重复路径")
            hits = [path for path in leaves if _symbol(path) == tag.symbolic_path]
            _require(len(hits) == 1, "FreeTag 改绑目标缺失或不唯一")
            new = hits[0]
            other = leaves[new]
            _require(other.hmi_kind == ch.obj_kind and access[new] == ch.rw_dir and
                     normalize_iec(other.type_name) == (tag.canonical_type, tag.mcgs_kind, tag.string_length),
                     "FreeTag 目标符号不匹配")
        return new

    def _ft_scalar(self, path):
        """Resolve a scalar field, including structure and FB array elements."""
        node = self.device.type_tree
        table = node.by_name()
        record = table[node.root_name]
        remaining = path
        while remaining:
            # Application names and group names can themselves contain
            # dots. Match real declared fields before splitting paths.
            candidates = [fld for fld in record.fields if remaining == fld.name or
                          remaining.startswith((fld.name + ".", fld.name + "["))]
            _require(len(candidates) == 1, "FreeTag 结构字段缺失或无法唯一定位")
            field = candidates[0]
            indices, _, remaining = remaining[len(field.name):].partition(".")
            _require(re.fullmatch(r"(?:\[-?\d+(?:,-?\d+)*\])*", indices), "FreeTag 数组下标格式无效")
            record = table[field.type_name]
            values = [int(i) for i in re.findall(r"-?\d+", indices)]
            while record.kind == 1:
                dims = record.dims
                _require(dims and len(values) >= len(dims) and
                         all(lo <= i <= hi for i, (lo, hi) in zip(values, dims)), "FreeTag 数组下标越界")
                values = values[len(dims):]
                record = table[record.elem_type]
            _require(not values, "FreeTag 数组维数不符")
        _require(record.kind == 0, "目标不是 FreeTag 标量")
        return field

    def _check_retirement_manifest(self, op, indexes):
        """Join the pinned PLC export to each approved path of a mixed deletion."""
        revoked = op["revoked_by_path"]
        missing = []
        for path in op["approved_channel_paths"]:
            _require(path in self.by_path and path not in self.foreign_paths, "禁止删除其他 CPU 的通道")
            parts = self.leaves[path][0]
            rows = self.s7._match_manifest(parts, *indexes)
            if not rows:
                _require(path not in revoked and not self._disputed_scope(parts, indexes),
                         "退役通道的 PLC 身份或分组已变化")
                missing.append(path)
                continue
            _require(len(rows) == 1 and _complete_unit(rows[0]), "PLC 撤权清单无法唯一匹配通道")
            row = rows[0]
            flags = row.get("external_flags") or {}
            accessible, visible = flags.get("ExternalAccessible"), flags.get("ExternalVisible")
            _require(row.get("support_status") != "pending_validation"
                     and (accessible is False or visible is False), "PLC 仍有存活或待核实的共享通道")
            if path in revoked:
                tag = revoked[path]
                _require(tag.symbolic_path == row["plc_tag"] and tag.external_accessible is accessible
                         and tag.external_visible is visible, "撤权证据与采集清单不符")
            else:
                # A coalesced DiffItem can retain only its primary new_tag.
                # Recover a peer's own proof, never copy the primary's flags.
                revoked[path] = CanonicalTagIR(
                    canonical_key="tia::" + row["plc_tag"], symbolic_path=row["plc_tag"],
                    symbol_parts=row["symbol_parts"], container_kind=row["container_kind"],
                    container_name=row["gvl"], unit_name=row.get("unit_name"),
                    folder_path=row.get("folder_path", []), db_number=row.get("db_number"),
                    external_accessible=accessible, external_visible=visible, hmi_channel_path=path)
        op["missing_channel_paths"] = tuple(missing)

    def _verify_retirement(self, op):
        """Validate each reason against the decoded preimage, including manual selections."""
        var, channel = op["variable"], op["channel"]
        paths = self.bound[var.var_id]
        _check_delete_scope(paths, op.get("approved_channel_paths", ()))
        _require(tuple(paths) == var.bound_channels, "实际设备绑定与退役证据不一致")
        if not paths:
            _require(op["mode"] == ORPHAN and not op.get("revoked_by_path")
                     and not op.get("missing_channel_paths"), "孤立变量仍有通道退役证据")
            return
        revoked = op.get("revoked_by_path", {})
        primary = op.get("revoked")
        if primary is not None:
            _require(channel is not None, "缺少撤权的原通道")
            if "revoked_by_path" not in op and len(paths) == 1:
                revoked = {channel.hmi_channel_path: primary}
            _require(isinstance(revoked, dict) and revoked.get(channel.hmi_channel_path) == primary,
                     "主通道与逐通道撤权证据不一致")
        missing = op.get("missing_channel_paths", ())
        _require(isinstance(revoked, dict) and isinstance(missing, (tuple, list))
                 and all(isinstance(p, str) for p in missing) and len(set(missing)) == len(missing)
                 and set(missing).isdisjoint(revoked) and set(revoked).union(missing) <= set(paths),
                 "逐通道退役证据重复或越界")
        if self.driver == S7:
            if op.get("source_cpu"):
                _require(same_cpu(self.selected_cpu, op["source_cpu"])
                         and same_cpu(self.root_owners.get(self.selected_root), op["source_cpu"]),
                         "退役清单与保存树 CPU 归属不符")
            _require(self.selected_root and (channel is None or (
                     channel.native_scope == "selected" and channel.native_root == self.selected_root
                     and channel.native_cpu == self.root_owners[self.selected_root]
                     and channel.hmi_channel_path in paths)), "缺少原通道 CPU 归属证明")
            _require(not missing or not channel or not channel.unresolved_parts,
                     "无清单的原生通道不能证明 PLC 变量已消失")
        seen_keys = set()
        for path in paths:
            if self.driver == S7:
                _require(path in self.by_path and path not in self.foreign_paths, "禁止删除其他 CPU 的通道")
                if self._needs_scope(self.leaves[path][0]):
                    _require(path in revoked, "禁止删除未核实的软件单元或分组通道")
                _require(path in missing or path in revoked, "缺少逐通道清单退役证据")
            if path in revoked:
                tag = revoked[path]
                _require(op["mode"] == DELETE and isinstance(tag, CanonicalTagIR)
                         and tag.eligibility in ("eligible", "excluded")
                         and (tag.external_accessible is False or tag.external_visible is False)
                         and tag.normalized_key not in seen_keys, "软件单元或分组通道的撤权证据无效或重复")
                seen_keys.add(tag.normalized_key)
                if self.driver == S7:
                    _require(tag.platform == "tia_portal" and tag.canonical_key == "tia::" + tag.symbolic_path
                             and tag.symbol_parts and self.s7_path(tag) == path,
                             "被撤权的 PLC 符号与原通道或软件单元分组不符")
                else:
                    _require(tag.symbolic_path == _symbol(path), "被撤权的 PLC 符号与原通道不符")

    def project(self, operations, xml, *, symbols=None, updates=()):
        """Project changes into memory; compare every non-target channel and object."""
        import copy
        from engine.adapters.hmi.stu_updates import project_updates, undo_channel, undo_object
        if self.driver == S7:
            for item in updates:
                _require(item.old_tag.hmi_channel_path not in self.foreign_paths
                         and item.old_tag.hmi_var_id not in self.protected_ids, "禁止修改其他 CPU 或共享受保护变量")
        original_tree = copy.deepcopy(self.device.type_tree) if self.driver == FT else None
        updated_objects, updated_channels, changes = project_updates(self, updates, xml, symbols)
        remove, drop, rename = set(), set(), {}
        renames, aliases = [], {}
        reserved = set(self.names)
        for op in operations:
            if op["mode"] == CASCADE:
                reserved.discard(op["variable"].var_name.casefold())
        changing = {p for op in operations for p in (
            op["variable"].bound_channels if op["mode"] in (DELETE, ORPHAN)
            else (op["channel"].hmi_channel_path,))}
        _require(changing.isdisjoint(updated_channels), "同一通道不能同时更新与删除或改绑")
        changing.update(updated_channels)
        for op in operations:
            var, channel, mode = op["variable"], op["channel"], op["mode"]
            _require(not self.variable(self.ids[var.var_id]).is_system
                     and (mode == REBIND or var.var_id not in self.peer_ids),
                     "受保护的设备或通讯状态存在关联，不能修改")
            if mode in (DELETE, ORPHAN):
                self._verify_retirement(op)
                remove.add(var.var_id)
                # A nominal orphan can still have links. Derive the full set
                # from the decoded archive, never from a supplied primary path.
                for path in self.bound[var.var_id]:
                    ch = self.by_path.get(path)
                    _require(ch and ch.hmi_name.value.casefold() == var.var_name.casefold() and path not in drop,
                             "设备关联不能安全联删，禁止删除实时库变量")
                    if self.driver == FT:
                        self._ft_scalar(path)
                    drop.add(path)
                continue
            _require(channel and mode in (REBIND, CASCADE), "缺少待改名的设备通道")
            path = channel.hmi_channel_path
            _require(path not in self.foreign_paths, "禁止改绑其他 CPU 的通道")
            ch = self.by_path[path]
            new = self.rebind_target(ch, op["target"], xml, changing, symbols)
            _require(new.casefold() not in {p.casefold() for p in rename.values()}, "重复改绑目标")
            rename[path] = new
            if mode == CASCADE:
                from engine.core.naming import native_name
                driver = "inovance_freetag" if self.driver == FT else "siemens_s7plus"
                alias = native_name("mcgs_stu", driver, self.name, new)
                _require(path in self.bound[var.var_id] and all(p in self.by_path for p in self.bound[var.var_id]),
                         "级联改名存在其他设备关联")
                _require(alias.casefold() not in reserved,
                         f"实时库变量名称冲突：{alias}")
                reserved.add(alias.casefold())
                renames.append(dict(var_id=var.var_id, old_name=var.var_name, new_name=alias,
                                    old_path=path, new_path=new,
                                    bound_paths=[new if p == path else p for p in self.bound[var.var_id]]))
                if alias != var.var_name:
                    aliases[var.var_id] = alias
        if self.driver == FT and rename:
            tree, _ = self.ft.parse_symbolconfiguration_xml(xml)
            self.ft.merge_from_xml_tree(self.device.type_tree, tree, set(rename.values()))
        # Group membership is encoded by name, not ID. Only a manual grant
        # for this exact variable may change its incoming group links.
        manual = {op["variable"].var_id for op in operations if op.get("manual") is True}
        groups = {}
        for group in self.objects:
            if not group.members:
                continue
            members = []
            for member in group.members:
                ident = self.names[member.value.casefold()].id
                if ident in aliases or ident in remove:
                    _require(ident in manual and group.kind == 0xffffffff,
                             f"变量仍被变量组「{group.name.value}」引用，请核对后勾选")
                    if ident in remove:
                        continue
                    member = self.ft.obj_arch.new_string(aliases[ident])
                members.append(member)
            if members != group.members:
                suffix = group.suffix.copy()
                suffix[6] = len(members)
                groups[group.id] = replace(group, members=members, suffix=suffix)
        survivors = [replace(o, name=self.ft.obj_arch.new_string(aliases[o.id])) if o.id in aliases
                     else updated_objects.get(o.id, groups.get(o.id, o))
                     for o in self.objects if o.id not in remove]
        _require(len(survivors) + len(remove) == len(self.objects), "待删除变量不存在")
        after_od = (self.ft.serialize_objdata_blob(self.od, self.version, survivors)
                    if remove or aliases or updated_objects else self.od)
        expected = []
        for c in self.channels:
            path = c.plc_tag.value
            if path not in drop:
                obj = self.names.get(c.hmi_name.value.casefold())
                alias = aliases.get(obj.id) if obj else None
                expected.append(replace(updated_channels.get(path, c),
                                        hmi_name=self.ft.MfcString.new(alias) if alias else c.hmi_name,
                                        plc_tag=self.ft.MfcString.new(rename[path]) if path in rename else c.plc_tag))
        if self.driver == S7:
            self.device.channels = tuple(expected)
            if symbols:
                previous_cache, previous_tree = self.device.driver.cache, self.device.driver.tree
                self.device.driver.cache = symbols["cache"]
                self.device.driver.tree = symbols["tree"]
        else:
            # A structure definition or array shape can be shared by many
            # channels. Remove the selected bindings, never their siblings.
            flags = {leaf.plc_tag: leaf.is_array_elem for leaf in self.device.type_tree.flatten()}
            self.device.channels = expected = [
                replace(ch, is_array_elem=flags[ch.plc_tag.value]) if ch.plc_tag.value in rename.values() else ch
                for ch in expected]
        after_wd = self.encode()
        verify = _Archive(after_wd, after_od, dict(driver=self.driver, device=self.name, full_path=self.full_path,
                                                   cpu=self.root_owners.get(self.selected_root)),
                          self.native, self.s7, self.ft)
        self.verify_foreign_bindings(verify)
        if symbols:
            driver = verify.device.driver
            _require(driver.cache == symbols["cache"] and driver.tree.encode() == symbols["tree"].encode(),
                     "改名后 G2 缓存或原生符号树回读不符")
            # Verify every other original byte by reversing only the symbol
            # payloads before the normal record and archive inverse checks.
            driver.cache, driver.tree = previous_cache, previous_tree
            verify.protected = driver.encode(), verify.peer, verify.status.encode()
        if self.driver == FT:
            _require(all(verify.leaves.get(path) == self.leaves[path] for path in self.by_path
                         if path not in drop and path not in rename and path not in updated_channels),
                     "修改共享结构将影响其他通道的数据类型")
        _require(verify.protected == self.protected and len(verify.channels) == len(expected)
                 and all(a.encode() == b.encode() for a, b in zip(verify.channels, expected, strict=True)),
                 "非目标通道、绑定或驱动尾部发生改变")
        _require(len(verify.objects) == len(survivors)
                 and all(a.id == b.id and a.encode() == b.encode()
                         for a, b in zip(verify.objects, survivors, strict=True)),
                 "非目标变量顺序、ID 或内容发生改变")
        # Reverse the candidate, reinserting removed records at original positions.
        recovered = []
        it = iter(verify.channels)
        for ch in self.channels:
            recovered.append(ch if ch.plc_tag.value in drop else
                             replace(next(it), ch_index=ch.ch_index, plc_tag=ch.plc_tag, hmi_name=ch.hmi_name,
                                     is_array_elem=ch.is_array_elem))
            if ch.plc_tag.value in updated_channels:
                recovered[-1] = undo_channel(recovered[-1], ch)
        if self.driver == FT:
            verify.device.type_tree = original_tree
            verify.device.channels = recovered
        else:
            verify.device.channels = tuple(recovered)
        restored = [o if o.id in remove else undo_object(verify.ids[o.id], o) if o.id in updated_objects
                    else replace(verify.ids[o.id], members=o.members, suffix=o.suffix) if o.id in groups
                    else replace(verify.ids[o.id], name=o.name) for o in self.objects]
        # Two zlib streams for the same plain bytes need not be identical.
        # Reapply the original envelope only if its decoded body is identical.
        inverse = self.native.wrapped_like(self.wd, self.native.unwrapped(verify.encode()))
        _require(inverse == self.wd
                 and self.ft.serialize_objdata_blob(self.od, self.version, restored) == self.od,
                 "逆向字节证明失败")
        return after_wd, after_od, dict(
            proofs=dict.fromkeys(PROOFS, True), changed_paths=rename, removed_paths=sorted(drop),
            removed_var_ids=sorted(remove), removed_var_names=[self.ids[i].name.value for i in sorted(remove)],
            renamed_variables=renames, updated_variables=changes,
            updated_group_ids=sorted(groups),
            unchanged_variable_records=len(survivors) - len(aliases) - len(groups) - sum(
                obj.encode() != self.ids[key].encode() for key, obj in updated_objects.items()),
            unchanged_channel_bindings=len(expected) - sum(len(self.bound[k]) for k in aliases), peer_unchanged=True, variable_ids_unchanged=True,
            channel_count=len(expected), variable_count=len(survivors))


def _verify_delta(applied, compared, expected, before, after):
    _require(all(applied.get(key) is True for key in (
        "preflight_passed", "committed", "all_unlisted_fields_unchanged", "all_original_rows_preserved",
        "all_written_values_reread_equal")), "ACE 未证明原行保留、字段回读及白名单")
    _require(applied["input_sha256"] == compared["left_sha256"] == before
             and applied["output_sha256"] == compared["right_sha256"] == after and before != after,
             "事务与 全表独立审计的摘要不符")
    changes = compared["changes"]
    actual = {(d["table"], str(d["key"]), d["field"]): (d["before"], d["after"])
              for d in changes if d["action"] == "field_changed"}
    _require(actual == expected and compared["count"] == len(changes) == len(expected), "全表出现越界差异")


def _get(record, key):
    return record.get(key) if isinstance(record, dict) else getattr(record, key, None)


def _check_delete_scope(paths, approved):
    """A group delete needs independent approval for every actual binding."""
    if len(paths) <= 1 and not approved:
        return
    _require(isinstance(approved, (list, tuple)) and all(isinstance(p, str) and p for p in approved)
             and len(paths) == len(approved) == len(set(approved)) and set(paths) == set(approved),
             "变量整组删除缺少逐通道授权或关联路径已变化")


def _authorize(mode, var, ch, ref, sha, device=None, *, manual=False):
    _require(var and _get(ref, "project_sha256") in (None, sha), "引用证据与工程前像不符")
    linked = var.bound_channels if mode in (DELETE, ORPHAN, REBIND, UPDATE, CASCADE) else None
    if mode in (CASCADE, UPDATE) or (linked and (not ch or len(linked) > 1)):
        _require(_get(ref, "project_sha256") == sha, "级联操作缺少同一工程前像的完整引用核验")
    # The Jet scanner reports 'device:path'. Preserve duplicate edges and
    # never normalize another device's prefix to a local path.
    edges = _get(ref, "device_channels")
    _require(not var.bound_channels or edges, "引用清单中缺少设备通道绑定")
    if device and isinstance(edges, (list, tuple)) and all(isinstance(e, str) for e in edges):
        ref = {k: _get(ref, k) for k in ("var_id", "var_name", "is_system", "external_references",
                                          "scan_complete", "uncovered_areas")}
        ref["device_channels"] = [e.removeprefix(device + ":") for e in edges]
    if mode == UPDATE:
        _require(ch and ch.hmi_channel_path in var.bound_channels and edges,
                 "更新缺少原通道绑定证据")
    if mode == CASCADE:
        _require(manual or business_scanned(ref),
                 "缺少完整引用证据，请先核对引用或切换在线级联改名（data-rename-referenced）")
        _require(ch and not ch.alias_locked and ch.hmi_channel_path in var.bound_channels and edges,
                 "别名锁定或缺少完整的设备关联证据，禁止级联改名")
        _require(manual or (not ch.references and _get(ref, "external_references") in ([], ())),
                 "该变量被画面/策略引用或引用不明确，请切换在线级联改名（data-rename-referenced）或先核对引用")
    if mode in (REBIND, UPDATE):
        # Consumers retain the same variable ID and alias. Verify every
        # binding, but do not treat existing business usage as a deletion.
        _require(isinstance(_get(ref, "external_references"), (tuple, list)), "缺少改绑引用清单")
        ref = {k: _get(ref, k) for k in ("var_id", "var_name", "device_channels", "is_system",
                                         "scan_complete", "uncovered_areas")}
        ref["external_references"] = []
        ch = replace(ch, references=[])
    validate_cleanup_references(var, ch, ref, bound_channels=var.bound_channels, linked_paths=linked,
                                manual=manual)


def _inspect_operations(archive, export, audit, request):
    ops = []
    manifest = (request.get("mixed") or {}).get("retirement_manifest")
    cpu = _operation_cpu(request) if archive.driver == S7 else None
    if archive.driver == S7 and archive.selected_root and request["operations"]:
        _require(same_cpu(archive.selected_cpu, cpu)
                 and same_cpu(archive.root_owners[archive.selected_root], cpu),
                 "操作清单 CPU 与保存树归属不符")
    indexes = None
    if manifest is not None:
        _require(archive.driver == S7 and cpu, "退役清单 CPU 与绑定不符")
        indexes = archive.s7._index_manifest(manifest)
    for row in request["operations"]:
        mode = row["mode"]
        before = HmiVariableRecord(**row["variable"])
        obj = archive.ids.get(before.var_id)
        _require(obj is not None and archive.variable(obj) == before, "ObjData 名称、ID、类型或绑定前像不符")
        _require(obj.id not in archive.protected_ids, "受保护设备或系统通道有关联，不能操作此变量")
        channel = None
        if row["channel"]:
            old = HmiChannelSnapshot(**{f.name: row["channel"][f.name] for f in fields(HmiChannelSnapshot)
                                        if f.name in row["channel"] or f.name not in (
                                            "native_cpu", "native_root", "native_scope", "unresolved_parts")})
            existing = archive.by_path.get(old.hmi_channel_path)
            _require(existing is not None, "原通道已不存在")
            channel = archive.channel(existing)
            _require(not old.occupancy_only and not channel.occupancy_only
                     and (not old.native_cpu or old.native_cpu == channel.native_cpu)
                     and (not old.native_root or old.native_root == channel.native_root), "通道 CPU 归属已变化")
            _require(mode != CASCADE or not old.alias_locked, "别名已锁定，禁止级联改名")
            _require(all(getattr(old, k) == getattr(channel, k) for k in (
                "hmi_channel_path", "hmi_var_id", "hmi_var_name", "mcgs_kind", "rw_dir",
                "access", "canonical_type", "string_length", "comment")), "通道与扫描前像不符")
        _require(mode in (DELETE, ORPHAN, REBIND, CASCADE) and (mode == ORPHAN) == (channel is None),
                 "清理操作不合法")
        op = dict(mode=mode, variable=before, channel=channel, manual=row.get("manual") is True,
                  approved_channel_paths=row.get("approved_channel_paths", ()),
                  target=CanonicalTagIR.from_dict(row["target"]) if mode in (REBIND, CASCADE) else None)
        if mode in (DELETE, ORPHAN):
            if archive.driver == S7 and before.bound_channels:
                _require(same_cpu(archive.root_owners.get(archive.selected_root), cpu),
                         "缺少选定 CPU 的独立绑定证据")
                op["source_cpu"] = cpu
                if channel:
                    _require(old.native_scope == "selected" and old.native_cpu == channel.native_cpu
                             and old.native_root == channel.native_root
                             and (not old.unresolved_parts or indexes is not None),
                             "缺少 PLC 清单或选定 CPU 的原通道证据")
                    op["channel"] = replace(channel, unresolved_parts=[])
            evidence = row.get("revoked_by_path", {})
            _require(isinstance(evidence, dict) and all(isinstance(t, dict) for t in evidence.values()),
                     "逐通道撤权证据格式无效")
            op.update(missing_channel_paths=row.get("missing_channel_paths", ()),
                      revoked_by_path={p: CanonicalTagIR.from_dict(t) for p, t in evidence.items()},
                      revoked=CanonicalTagIR.from_dict(row["revoked"]) if row.get("revoked") else None)
            if mode == DELETE and indexes is not None:
                _check_delete_scope(before.bound_channels, op["approved_channel_paths"])
                archive._check_retirement_manifest(op, indexes)
            archive._verify_retirement(op)
        ops.append(op)
    refs = archive.references(export, [op["variable"] for op in ops], audit)
    for op in ops:
        var = op["variable"]
        _authorize(op["mode"], var, op["channel"], refs[var.var_name.casefold()], request["sha"],
                   manual=op["manual"])
    return ops


def _worker(request):
    """Child process. No path to the destination MCS is accepted."""
    skill = Path(request["skill"])
    sys.path.insert(0, str(skill / "scripts"))
    import native_tool as native
    import mcs_device_s7plus as s7
    import mcs_device_freetag as ft
    with freetag_validation(ft):
        return _run_archive(request, skill, native, s7, ft)


def _run_archive(request, skill, native, s7, ft):
    from sync_plc_to_hmi_offline import siemens_expected_delta

    work = Path.cwd()
    source = work / "source.MCS"
    row, sha = request["row"], request["sha"]
    device_field = ("WndDevice", row, "lbObjects")

    def ps(*args):
        return _run([*_ps(skill), *args], cwd=work)

    def baseline(file, name, digest):
        info = ps("baseline", "-Project", file, "-Out", work / name)
        export = native.Export(info["export_directory"])
        fp = export.fp["fingerprints"]
        _require(info.get("source_unchanged") is True and info["project_family"] == "Stu"
                 and _table_count(export, info["table_count"]) and row in fp["WndDevice"]
                 and _sha(file) == digest == info["sha256"] == export.index["sha256"],
                 "需要可完整核实的 Stu 核心表和指定的设备窗口")
        archive = _Archive(export.blob(*device_field), export.blob(*OBJ), request, native, s7, ft)
        audit = archive.audit(export, row)
        return info, export, archive, audit

    mixed = request.get("mixed")
    reading = not request["operations"] and not mixed
    if reading:
        from engine.adapters.hmi.jet_inventory import JetInventory
        targeted = bool(request["reference_names"])
        export = JetInventory(source, sha, "Stu", references=targeted)
        windows = export.fp["fingerprints"]["WndDevice"]
        if len(windows) > 1 and not targeted:
            # Include every other device's bindings in the protected set.
            export = JetInventory(source, sha, "Stu", references=True)
            targeted = True
        archive = _Archive(export.blob(*device_field), export.blob(*OBJ), request, native, s7, ft)
        audit = archive.audit(export, row) if targeted else {}
    else:
        # Even dry-run writes use the provider baseline. A Jet inventory
        # never supplies preimages for the transaction or the full-table audit.
        base, export, archive, audit = baseline(source, "before", sha)
    receipt = dict(project_sha256=sha, source_sha256=sha, driver=archive.driver, device_name=archive.name,
                   device_row=row, checked_device_rows=sorted([row, *archive.other_windows]),
                   table_count=_table_count(export), channel_count=len(archive.channels), empty_symbol_store=archive.empty_symbols,
                   variable_count=len(archive.objects), peer_channels=archive.peer_count,
                   peer_sha256=native.sha(archive.peer) if archive.peer else None,
                   simulated=False, execution_mode="offline_mcs_cleanup", committed=False,
                   native_compile_verified=False, roundtrip_equal=True,
                   wnddevice_sha256=native.sha(archive.wd), objdata_sha256=native.sha(archive.od))
    if reading:
        if request.get("require_compiled_ids"):
            receipt.update(archive.verify_compiled_ids())
        receipt.update(reader="jet4", status_variable_id=(
            archive.names[archive.status.hmi_name.value.casefold()].id if archive.status.hmi_name.value else None))
        selected = [archive.variable(archive.names[name.casefold()]) for name in request["reference_names"]]
        refs = archive.references(export, selected, audit)
        indexes = s7._index_manifest(request["manifest"]) if request.get("manifest") else None
        channels = [archive.channel(ch, indexes) for ch in archive.channels]
        return dict(receipt=receipt, reference_map=refs, channels=[vars(ch) for ch in channels],
                    variables=[vars(archive.variable(o)) for o in archive.objects])
    ops = _inspect_operations(archive, export, audit, request)
    updates = [DiffItem.from_dict(row) for row in (mixed or {}).get("updates", ())]
    if updates:
        variables = [archive.variable(archive.ids[i.old_tag.hmi_var_id]) for i in updates]
        refs = archive.references(export, variables, audit)
        for item, var in zip(updates, variables, strict=True):
            ch = archive.channel(archive.by_path[item.old_tag.hmi_channel_path])
            _authorize(UPDATE, var, ch, refs[var.var_name.casefold()], sha,
                       manual=item.item_id in mixed["manual_updates"])
    symbols = None
    if archive.driver == S7 and mixed:
        from engine.adapters.hmi.mcgs_stu_batch import rename_symbols
        symbols = rename_symbols(archive, mixed, ops, work)
    wd, od, proof = archive.project(ops, work / "symbols.xml" if request["xml"] else None,
                                    symbols=symbols, updates=updates)
    if symbols:
        proof.update(aglink_sha256=native.sha(symbols["cache"]), source_attestation=symbols["attestation"],
                     rename_symbol_tree_verified=bool(proof["changed_paths"]),
                     update_symbol_tree_verified=bool(updates))
    allowed = set()
    if mixed:
        from engine.adapters.hmi.mcgs_stu_batch import append
        wd, od = append(archive, request, work, wd, od, proof, symbols=symbols)
        receipt.update(execution_mode="offline_mcs", mixed_batch=True)
        if mixed["adds"]:
            allowed.update((device_field, OBJ))
    if proof["removed_var_ids"] or any(r["old_name"] != r["new_name"] for r in proof["renamed_variables"]):
        allowed.add(OBJ)
    if proof["removed_paths"] or proof["changed_paths"]:
        allowed.add(device_field)
    if updates:
        if wd != archive.wd:
            allowed.add(device_field)
        if od != archive.od:
            allowed.add(OBJ)
    # No patch generation if the staged projection leaves any other device
    # with a dangling channel. Recheck after ACE against an independent export.
    projected = _Archive(wd, od, request, native, s7, ft)
    archive.verify_foreign_bindings(projected)
    projected.other_windows = archive.other_windows
    receipt.update(projected.verify_links(proof))
    plan = dict(new_wd_raw=wd, new_od_raw=od, **proof)
    patch = native.write_device_patch(export, row, work / "patch", archive.wd, archive.od,
                                     plan, driver_family=archive.driver)
    manifest = Path(patch["manifest"])
    expected = siemens_expected_delta(manifest, row, sha)
    _require(expected.keys() == allowed, "非预期补丁字段或缺少目标增量")
    dry = request["dry_run"]
    candidate = work / "candidate.MCS"
    applied = ps("apply", "-Project", base["snapshot"], "-Manifest", manifest, "-Out", candidate,
                 *([] if dry else ["-Commit", "-ExportAfter", work / "committed"]))
    _require(applied["input_sha256"] == _sha(source) == sha and applied["preflight_passed"] is True
             and applied["committed"] is (not dry), "ACE 预检或提交状态错误")
    receipt.update(before_channel_count=receipt["channel_count"], before_variable_count=receipt["variable_count"],
                   preflight_passed=True, references_rechecked=True, dry_run=dry,
                   planned_fields=sorted("/".join(k) for k in allowed), **proof)
    def finish(actual):
        if mixed:
            symbols = {a["path"]: a["symbol"] for a in (*proof["allocations"], *proof["updated_variables"])}
            for op in ops:
                if op["mode"] in (REBIND, CASCADE):
                    path = proof["changed_paths"][op["channel"].hmi_channel_path]
                    symbols[path] = op["target"].symbolic_path
            snapshots = []
            for channel in actual.channels:
                snap = actual.channel(channel)
                symbol = symbols.get(snap.hmi_channel_path)
                if symbol and archive.driver == S7:
                    snap = replace(snap, canonical_key="tia::" + symbol, symbolic_path=symbol)
                snapshots.append(vars(snap))
            receipt["snapshots"] = snapshots
        return receipt

    if dry:
        return finish(projected)
    after = _sha(candidate)
    independent, _, actual, _ = baseline(candidate, "independent", after)
    compared = ps("compare", "-Left", base["fingerprints"], "-Right", independent["fingerprints"])
    _verify_delta(applied, compared, expected, sha, after)
    archive.verify_foreign_bindings(actual)
    _require(actual.wd == wd and actual.od == od and actual.peer == archive.peer
             and actual.other_windows.keys() == archive.other_windows.keys()
             and all(actual.other_windows[key].original == previous.original for key, previous in archive.other_windows.items())
             and len(actual.objects) == proof["variable_count"] and len(actual.channels) == proof["channel_count"],
             "独立导出与候选字节不相等")
    receipt.update(actual.verify_links(proof))
    # Check the independently read IDS and names against the original, including holes.
    kept = [o for o in archive.objects if o.id not in proof["removed_var_ids"]]
    aliases = {r["var_id"]: r["new_name"] for r in proof["renamed_variables"]}
    from engine.adapters.hmi.stu_updates import undo_channel, undo_object
    from engine.core.comments import checked_comment
    changed = {i.old_tag.hmi_var_id: i for i in updates}
    removed = set(proof["removed_var_ids"])
    for obj, old in zip(actual.objects[:len(kept)], kept, strict=True):
        if old.id in proof["updated_group_ids"]:
            expected_names = [aliases.get(ident, m.value) for m in old.members
                              if (ident := archive.names[m.value.casefold()].id) not in removed]
            _require([m.value for m in obj.members] == expected_names and obj.suffix[6] == len(expected_names),
                     "变量组回读成员顺序、名称或计数不符")
            suffix = obj.suffix.copy()
            suffix[6] = old.suffix[6]
            obj = replace(obj, members=old.members, suffix=suffix)
        if old.id in changed:
            tag = changed[old.id].new_tag
            _require(obj.kind == tag.mcgs_kind and obj.comment.value == checked_comment(tag.comment),
                     "更新后的变量类型或注释未通过独立回读")
            obj = undo_object(obj, old)
        _require(obj.id == old.id and obj.name.value == aliases.get(old.id, old.name.value)
                 and replace(obj, name=old.name).encode() == old.encode(), "落盘后变量 ID 或原始记录漂移")
    notes = {i["symbolic_path"]: checked_comment(i["new_tag"]["comment"]) for i in (mixed or {}).get("adds", ())}
    for allocation in proof.get("allocations", ()):
        obj = actual.ids[allocation["id"]]
        channel = actual.by_path[allocation["path"]]
        _require(obj.name.value == channel.hmi_name.value == allocation["name"]
                 and obj.comment.value == notes[allocation["symbol"]]
                 and channel.obj_kind == obj.kind == allocation["kind"] and channel.rw_dir == allocation["access"]
                 and obj.kind in (1, 2, 3) and obj.tail == [0, 2, 0] and obj.suffix[4] == 1
                 and channel.bound_flag == channel.obj_id == 0,
                 "新增对象或绑定未通过独立回读")
    for path, old in archive.by_path.items():
        if path in proof["removed_paths"]:
            _require(path not in actual.by_path or path in proof["changed_paths"].values(), "清理后仍有原通道")
            continue
        ch = actual.by_path[proof["changed_paths"].get(path, path)]
        obj = archive.names.get(old.hmi_name.value.casefold())
        ident = obj.id if obj else None
        if ident in changed:
            tag = changed[ident].new_tag
            snapshot = actual.channel(ch)
            _require(snapshot.hmi_var_id == ident and snapshot.mcgs_kind == tag.mcgs_kind
                     and snapshot.canonical_type == tag.canonical_type and snapshot.comment == checked_comment(tag.comment)
                     and ch.rw_dir == projected.by_path[path].rw_dir, "更新通道的绑定、权限或类型未通过独立回读")
            ch = undo_channel(ch, old)
        _require(ch.hmi_name.value == aliases.get(ident, old.hmi_name.value)
                 and replace(ch, plc_tag=old.plc_tag, ch_index=old.ch_index,
                             is_array_elem=old.is_array_elem, hmi_name=old.hmi_name).encode() == old.encode(),
                 "落盘后既有通道绑定漂移")
    receipt.update(committed=True, project_sha256=after, changes=compared["changes"],
                   independent_readback=True, all_unlisted_fields_unchanged=True,
                   all_written_values_reread_equal=True, all_original_rows_preserved=True,
                   wnddevice_sha256=native.sha(wd), objdata_sha256=native.sha(od))
    return finish(actual)


class McgsStuCleanupBridge:
    """Execute only explicit confirmed selections, never an entire plan by default."""

    def __init__(self, *, skill_root=None, work_root=None, runner=None, warm_read=False):
        self.warm_read = warm_read
        self.skill = bridge_root(skill_root)
        self.root = Path(work_root or Path(tempfile.gettempdir()) / "PlcMcgsSync-TrackM-Cleanup").resolve()
        self.root.mkdir(exist_ok=True, parents=True)
        self.runner = runner
        self.last_receipt = {}
        self._uncertain = False

    @staticmethod
    def _target(binding):
        _require(binding.hmi_platform == "mcgs_stu", "需要 Stu 设备")
        return _path(binding.hmi_project_path)

    def _stage(self, folder, binding, target, expected, *, operations=(), dry_run=True, xml_path=None,
               reference_names=(), plc_tags=None, mixed=None, require_compiled_ids=False):
        from engine.adapters.hmi.driver_registry import evaluate_driver_compatibility, stu_disk_binding
        _require(binding.hmi_mode != "online_stu", "离线绑定或设备行无效")
        row = str(stu_disk_binding(binding).hmi_options.get("device_row", 1))
        _require(re.fullmatch(r"[0-9]+", row), "离线绑定或设备行无效")
        actual_driver = evaluate_driver_compatibility(
            binding.plc_platform, binding.hmi_platform, binding.hmi_driver, binding.hmi_mode)["resolved_driver"]
        _require(actual_driver in ("siemens_s7plus", "inovance_freetag"), "此设备不提供 S7Plus 或 FreeTag 归档")
        driver = S7 if actual_driver == "siemens_s7plus" else FT
        output = folder / "source.MCS"
        shutil.copyfile(target, output)
        _require(_sha(output) == expected, "工程复制时前像改变")
        if xml_path:
            xml = Path(xml_path).resolve(strict=True)
            _require(xml.suffix.lower() == ".xml", "需要 FreeTag Symbolconfiguration XML")
            shutil.copyfile(xml, folder / "symbols.xml")
            _require(_sha(xml) == _sha(folder / "symbols.xml"), "FreeTag 符号 XML 暂存不符")
        manifest = _s7_manifest(plc_tags) if plc_tags is not None and driver == S7 else None
        request = dict(skill=str(self.skill), row=row, sha=expected, device=binding.hmi_device, driver=driver,
                       cpu=binding.plc_cpu, full_path=binding.hmi_options.get("full_path"), operations=operations, dry_run=dry_run, xml=bool(xml_path),
                       reference_names=list(reference_names), manifest=manifest, mixed=mixed,
                       require_compiled_ids=require_compiled_ids)
        if self.warm_read and not operations and not mixed and dry_run is True:
            from .stu_daemon import read_stu_copy
            result = read_stu_copy(folder, request)
        else:
            result = _run([sys.executable, "-I", "-B", "-X", "utf8", Path(__file__).resolve()],
                          cwd=folder, payload=json.dumps(request))
        info = result if operations or mixed else result["receipt"]
        _require(info["source_sha256"] == expected == _sha(target) and (not binding.hmi_device or info["device_name"].casefold() == binding.hmi_device.casefold())
                 and info["driver"] == driver and info["device_row"] == row and info["table_count"] >= 2
                 and info["roundtrip_equal"] is True and info["simulated"] is False
                 and info["native_compile_verified"] is False, "清理前像、设备或回执归属不符")
        return result

    def read_offline(self, binding, *, reference_names=(), plc_tags=None, require_compiled_ids=False) -> CleanupInventory:
        """Return every record. Scan only named candidates for supplementary static evidence."""
        self.last_receipt = {}
        target = self._target(binding)
        with tempfile.TemporaryDirectory(dir=self.root) as folder:
            data = self._stage(Path(folder), binding, target, _sha(target),
                               reference_names=reference_names, plc_tags=plc_tags,
                               require_compiled_ids=require_compiled_ids)
            inventory = CleanupInventory(**data)
            if inventory.receipt.get("driver") == S7:
                _require(all(c.native_scope != "selected" or same_cpu(c.native_cpu, binding.plc_cpu)
                             for c in inventory.channels), "已保存通道与绑定 CPU 归属不符")
            if require_compiled_ids:
                info = inventory.receipt
                _require(info.get("channel_obj_ids_verified") is True
                         and info.get("zero_dangling_channels") is True
                         and type(info.get("compiled_channel_count")) is int
                         and info["compiled_channel_count"] >= sum(
                             c.hmi_var_id is not None for c in inventory.channels),
                         "未取得落盘通道原始编号的独立核验结果")
            self.last_receipt = inventory.receipt
            return inventory

    @staticmethod
    def _prepare(items, reference_map, expected, rename_modes, device=None, static_refs=None,
                 manual_item_ids=frozenset(), *, approved_by_item=None, retirement_manifest=None):
        commands, seen, ids = [], set(), set()
        for item in items:
            var, ch = item.variable, item.channel
            _require(var and var.var_id not in seen and item.item_id and item.item_id not in ids
                     and item.execution_tier in ("auto_apply", "require_confirm"), "清理项缺少变量、重复或未分流")
            manual = item.item_id in manual_item_ids
            approved = (getattr(item, "approved_channel_paths", ()) if approved_by_item is None
                        else approved_by_item.get(item.item_id, ()))
            missing, revoked = (), {}
            seen.add(var.var_id)
            ids.add(item.item_id)
            if item.action == ReconcileAction.PLC_RENAMED_IN_HMI:
                choice = rename_modes.get(item.item_id, CASCADE)
                _require(ch and item.plc_tag and choice in (KEEP, CASCADE)
                         and choice in item.rename_modes, "改名方式未获核准，请确认别名锁定与改名策略")
                mode = REBIND if choice == KEEP else CASCADE
                if mode == CASCADE:
                    _require(not (ch.alias_locked or item.plc_tag.alias_locked), "别名已锁定，禁止级联改名")
                    _require(manual or (not item.blocked_by_references and not item.hmi_references),
                             "存在业务引用，请切换在线级联改名或先处理引用")
            else:
                mode = item.cleanup_mode
                _require((manual or (not item.blocked_by_references and not item.hmi_references)) and (
                    item.action == ReconcileAction.PLC_DELETED_CHANNEL and ch and mode == DELETE
                    or item.action == ReconcileAction.ORPHAN_HMI_VARIABLE and ch is None and mode == ORPHAN),
                    "存在引用、证据不足或操作未经核准，禁止清理")
                _require(item.plc_tag is None or (ch and item.plc_tag.canonical_key.casefold() ==
                         ch.canonical_key.casefold() and (item.plc_tag.external_visible is False
                         or item.plc_tag.external_accessible is False)), "PLC 仍有可见绑定，禁止删除")
                _check_delete_scope(var.bound_channels, approved)
                if mode == DELETE:
                    revoked = item.revoked_by_path
                    if item.plc_tag and not revoked and (len(var.bound_channels) == 1 or approved_by_item is not None):
                        revoked = {ch.hmi_channel_path: item.plc_tag}
                    missing = item.missing_channel_paths
                    if ch.native_cpu:
                        # Never derive absence from an approval. Either the
                        # indexed scan proved retirement, or the worker must
                        # resolve the complete PLC manifest against the tree.
                        _require(not ch.occupancy_only and set(missing).isdisjoint(revoked)
                                 and (retirement_manifest is not None or (
                                     not ch.unresolved_parts and set(missing).union(revoked) == set(var.bound_channels)
                                     and (ch.hmi_channel_path not in missing or isinstance(ch, IndexedStuChannel)))),
                                 "缺少逐通道 PLC 清单或退役证据")
            ref = (reference_map or {}).get(var.var_name.casefold())
            if static_refs is not None:
                # Track K stores the digest on the enclosing report. Evaluate
                # the independent, digest-bound per-variable receipt as well.
                proof = static_refs.get(var.var_name.casefold())
                _authorize(mode, var, ch, proof, expected, device, manual=manual)
                if ref is not None and _get(ref, "project_sha256") is None:
                    ref = {k: _get(ref, k) for k in ("var_id", "var_name", "device_channels", "is_system",
                                                      "external_references", "scan_complete", "uncovered_areas")}
                    ref["project_sha256"] = _get(proof, "project_sha256")
            _authorize(mode, var, ch, ref, expected, device, manual=manual)
            commands.append(dict(mode=mode, item_id=item.item_id, variable=var.to_dict(), manual=manual,
                                 approved_channel_paths=approved,
                                 missing_channel_paths=missing,
                                 revoked_by_path={p: t.to_dict() for p, t in revoked.items()},
                                 channel=ch.to_dict() if ch else None,
                                 revoked=item.plc_tag.to_dict() if mode == DELETE and item.plc_tag else None,
                                 target=item.plc_tag.to_dict() if mode in (REBIND, CASCADE) else None))
        _require(commands, "未选择待确认项")
        return commands

    def execute_offline(self, binding, items, *, reference_map, expected_sha256, backup=None,
                        dry_run=True, rename_modes=None, xml_path=None) -> dict:
        self.last_receipt = {}
        target = self._target(binding)
        _require(type(dry_run) is bool and _sha(target) == expected_sha256, "工程 SHA-256 前像已变化")
        commands = self._prepare(items, reference_map, expected_sha256, rename_modes or {}, binding.hmi_device)
        return self._commit(binding, target, commands, expected_sha256, backup, dry_run, xml_path)

    def execute_mixed(self, binding, items: list[DiffItem], *, inventory: CleanupInventory,
                      reference_map, expected_sha256, backup=None, dry_run=True, rename_modes=None,
                      raw_root=None, xml_path=None, run_id=None, rotated_at_close=False,
                      manual_item_ids=frozenset()) -> RealExecution:
        """Validate a confirmed subset and publish at most one independently audited candidate."""
        from engine.adapters.hmi.mcgs_stu_batch import prepare

        self.last_receipt = {}
        target = self._target(binding)
        _require(binding.hmi_mode == "offline_mcs" and type(dry_run) is bool
                 and _sha(target) == expected_sha256, "必须显式选择 offline_mcs 且工程前像未改变")
        items = list(items)
        if raw_root and inventory.receipt["driver"] == S7:
            from .s7_cache import pin_capture_cpu
            binding = pin_capture_cpu(binding, raw_root)
        cleanup, batch = prepare(binding, items, inventory, expected_sha256, raw_root, xml_path,
                                 rename_modes=rename_modes or {}, manual_item_ids=manual_item_ids)
        if raw_root and inventory.receipt["driver"] == S7 and any(i.cleanup_mode == DELETE for i in cleanup):
            from engine.adapters.hmi.mcgs_stu_bridge import _manifest, _skill
            manifest = _manifest(binding, raw_root)
            _skill()[1].require_writable_manifest(manifest)
            batch["retirement_manifest"] = manifest
            _require(all(not item.channel or same_cpu(item.channel.native_cpu, binding.plc_cpu)
                         for item in cleanup), "退役清单与已保存通道 CPU 不符")
        commands = (self._prepare(cleanup, reference_map, expected_sha256, rename_modes or {}, binding.hmi_device,
                                  inventory.reference_map, manual_item_ids,
                                  retirement_manifest=batch.get("retirement_manifest"),
                                  approved_by_item={i.item_id: i.approved_channel_paths for i in items})
                    if cleanup else [])
        return self._commit(binding, target, commands, expected_sha256, backup, dry_run, xml_path,
                            mixed=batch, items=items, inventory=inventory, run_id=run_id,
                            rotated_at_close=rotated_at_close)

    def _commit(self, binding, target, commands, expected_sha256, backup, dry_run, xml_path,
                *, mixed=None, items=(), inventory=None, run_id=None, rotated_at_close=False):
        if not dry_run:
            _check_backup(target, expected_sha256, backup, rotated_at_close=rotated_at_close)
            _require(_released(target), "工程仍被占用，禁止离线清理")
        with tempfile.TemporaryDirectory(dir=self.root) as name:
            work = Path(name)
            receipt = self._stage(work, binding, target, expected_sha256, operations=commands,
                                  dry_run=dry_run, xml_path=xml_path, mixed=mixed)
            _require(receipt["preflight_passed"] is True and receipt["references_rechecked"] is True
                     and receipt["committed"] is (not dry_run) and receipt["dry_run"] is dry_run
                     and receipt["variable_ids_unchanged"] is True and receipt["peer_unchanged"] is True
                     and all(receipt["proofs"].get(p) is True for p in PROOFS), "清理四重证明不完整")
            _require(receipt.get("zero_dangling_channels") is True and receipt.get("dangling_channel_count") == 0
                     and receipt["device_row"] in receipt.get("checked_device_rows", []),
                     "缺少全部设备通道零悬空证明")
            execution = None
            if mixed:
                from engine.adapters.hmi.mcgs_stu_batch import result
                receipt["run_id"] = run_id
                execution = result(items, inventory, receipt, receipt.pop("snapshots"), dry_run,
                                   rename_modes=mixed["rename_modes"])
            if not dry_run:
                _require(all(receipt.get(k) is True for k in (
                    "independent_readback", "all_original_rows_preserved",
                    "all_unlisted_fields_unchanged", "all_written_values_reread_equal"))
                    and _released(target), "缺少 全表证明或文件已被占用")
                _publish(target, work / "candidate.MCS", expected_sha256, receipt["project_sha256"], backup,
                         rotated_at_close=rotated_at_close)
                receipt.update(backup_id=backup["backup_id"], published=True,
                               accepted_ids=([i.item_id for i in items] if mixed else
                                             [cmd["item_id"] for cmd in commands]))
            self.last_receipt = receipt
            return execution if mixed else receipt

    def delete_channel_and_variable(self, binding, channel, variable, **options):
        item = ReconcileItem(ReconcileAction.PLC_DELETED_CHANNEL, channel=channel,
                             variable=variable, cleanup_mode=DELETE)
        return self.execute_offline(binding, [item], **options)

    def delete_orphan_variable(self, binding, variable, **options):
        item = ReconcileItem(ReconcileAction.ORPHAN_HMI_VARIABLE, variable=variable, cleanup_mode=ORPHAN)
        return self.execute_offline(binding, [item], **options)

    def rebind_channel_path(self, binding, channel, variable, new_tag, *, rename_mode=CASCADE, **options):
        """One confirmed rename. Keeping the old library name requires an explicit choice."""
        item = ReconcileItem(ReconcileAction.PLC_RENAMED_IN_HMI, channel=channel, variable=variable,
                             plc_tag=new_tag, rename_modes=(CASCADE, KEEP))
        return self.execute_offline(binding, [item], rename_modes={item.item_id: rename_mode}, **options)

    def rollback(self, binding, backup, *, expected_sha256):
        project = self._target(binding)
        _require(_released(project) and _sha(project) == expected_sha256
                 and Path(backup["source_path"]) == project,
                 "回滚目标未释放、已改变或备份身份不符")
        result = restore_backup(backup["manifest_path"], expected_source=project, expected_record=backup,
                                expected_project_sha256=expected_sha256, expected_bak_sha256=backup["bak_sha256"])
        _require(result["sha256"] == _sha(project) == backup["source_sha256"], "工程回滚校验失败")
        if backup["bak_sha256"]:
            _require(_sha(Path(str(project) + ".bak")) == backup["bak_sha256"], "旁路备份恢复校验失败")
        self.last_receipt = dict(result, simulated=False, native_compile_verified=False)
        return self.last_receipt

    def cascade_rename_online(self, binding, variable, new_name, *, expected_reference, expected_sha256,
                              expected_consumer=None, backup=None, dry_run=True, alias_locked=False):
        """Confirmed alias phase only. A prior path rebind must be verified separately.

        The installed data-rename-referenced operation persists its own data
        module. Its pre-F4, post-F4 and subsequent explicit project-save all
        have to succeed; an unknown result is never replayed.
        """
        _require(not self._uncertain, "上次原生请求结果未核实，禁止重放")
        self.last_receipt = {}
        target = self._target(binding)
        _require(type(dry_run) is bool and _sha(target) == expected_sha256 and alias_locked is False
                 and not _system(variable) and variable.mcgs_kind in (1, 2, 3)
                 and isinstance(new_name, str) and new_name.strip() == new_name and new_name and not new_name.startswith("$")
                 and not any(ord(c) < 32 for c in new_name)
                 and new_name.casefold() != variable.var_name.casefold(),
                 "前像、锁定状态或新变量名无效")
        session = StuBridge.from_binding(binding, runner=self.runner, work_dir=self.root / ("online-" + uuid4().hex))
        spec = dict(var_id=variable.var_id, native_type=variable.mcgs_kind, name=variable.var_name)
        before = session.references(**spec)
        _require(before["before_reference"] == expected_reference, "原厂登记图已变化")
        receipt = dict(execution_mode="online_stu_cleanup", committed=False, dry_run=dry_run,
                       native_compile_verified=False, reference=expected_reference,
                       simulated=False, mocked=self.runner is not None)
        if dry_run:
            self.last_receipt = receipt
            return receipt
        inventory = session.data_catalog()
        rows = inventory["records"]
        _require(inventory["data_module_dirty"] == 0 and not any(
            r["name"].casefold() == new_name.casefold() for r in rows)
            and any(r["native_id"] == variable.var_id and r["native_type"] == variable.mcgs_kind
                    and r["name"] == variable.var_name for r in rows), "原生目录存在新名冲突、变量漂移或未保存修改")
        _check_backup(target, expected_sha256, backup, online=True)
        self._uncertain = True
        try:
            renamed = session.cascade_rename(old_name=variable.var_name, name=new_name, var_id=variable.var_id,
                                             native_type=variable.mcgs_kind, expected_reference=expected_reference,
                                             expected_consumer=expected_consumer)
            saved = session._call("project-save", spec={"save_device": True, "save_data": True})
            session._check_save(saved, data=True)
            catalog = session.data_catalog()
            _require(len(catalog["records"]) == len(rows) and all(
                r["native_id"] == prior["native_id"] and r["native_type"] == prior["native_type"]
                and (prior["native_id"] == variable.var_id or r["name"] == prior["name"])
                for r, prior in zip(catalog["records"], rows, strict=True)), "级联改名后其他变量身份发生变化")
            matches = [r for r in catalog["records"] if r["native_id"] == variable.var_id]
            _require(len(matches) == 1 and matches[0]["name"] == new_name
                     and matches[0]["native_type"] == variable.mcgs_kind and catalog["data_module_dirty"] == 0
                     and not any(r["name"].casefold() == variable.var_name.casefold() for r in catalog["records"]),
                     "改名后实时库身份或持久化状态不符")
            after = _sha(target)
            _require(after != expected_sha256, "改名未核实落盘")
            receipt.update(committed=True, native_compile_verified=self.runner is None, errors=0, project_sha256=after,
                           old_name=renamed["old_name"], new_name=new_name, var_id=variable.var_id,
                           backup_id=backup["backup_id"], catalog_readback=True)
        except Exception as error:
            self.last_receipt = dict(receipt, outcome_unknown=True, automatic_retry=False,
                                     evidence_dir=str(session.last_evidence or session.work_dir))
            raise RuntimeError(f"原厂级联改名未完成验收，禁止重放。{error}") from error
        self._uncertain = False
        self.last_receipt = receipt
        return receipt


if __name__ == "__main__":
    print(json.dumps(_worker(json.loads(sys.stdin.buffer.read())), ensure_ascii=False))
