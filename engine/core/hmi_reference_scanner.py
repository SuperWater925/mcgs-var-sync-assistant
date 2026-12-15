"""Read-only Stu/Pro reference inventory. No ACE, live editor, database lock or F4.

Only Jet 4 pages and documented portions of the local skill's byte codecs are
read. A missing edge is not proof of absence. Any gap vetoes *all* deletions.
Names in the result are actual HMI names, never shortened PLC tag aliases.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
from time import perf_counter


@dataclass(frozen=True)
class VariableReferenceReport:
    var_name: str
    var_id: int | None
    is_system: bool
    device_channels: tuple[str, ...]
    external_references: tuple[str, ...]
    scan_complete: bool
    uncovered_areas: tuple[str, ...] = ()

    @property
    def safe_to_delete_variable(self) -> bool:
        return self.scan_complete and (not self.is_system) and (not self.external_references)


@dataclass(frozen=True)
class HmiReferenceScanResult:
    project_family: str
    project_sha256: str
    variables: dict[str, VariableReferenceReport]
    scan_complete: bool
    covered_tables: tuple[str, ...]
    uncovered_areas: tuple[str, ...]
    summary: dict


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _u16(data, offset):
    return struct.unpack_from("<H", data, offset)[0]


def _u32(data, offset):
    return struct.unpack_from("<I", data, offset)[0]


def _text(data):
    # Jet compressed Unicode runs alternate one- and two-byte code units.
    if not data.startswith(b"\xff\xfe"):
        return data.decode("utf-16le")
    wide = False
    raw = bytearray()
    pos = 2
    while pos < len(data):
        width = 2 if wide else 1
        unit = data[pos:pos + width]
        _require(len(unit) == width, "short Unicode unit")
        pos += width
        if any(unit):
            raw.extend(unit if wide else unit + b"\0")
        else:
            wide = not wide
    return raw.decode("utf-16le")


class _Jet:
    """Small Jet 4 reader for the native project tables, never executes SQL.

    Follow MSysObjects, page ownership, slot flags, null maps and long-value
    chains. Do not grep the database: freed pages contain obsolete bindings.
    Unknown layouts, overflow rows and mismatched record counts fail closed.
    """
    size = 4096

    def __init__(self, data):
        _require(len(data) >= 3 * self.size and len(data) % self.size == 0 and
                 data[4:20] == b"Standard Jet DB\0" and _u32(data, 20) == 1,
                 "Expected a Jet 4 MCS/MCP file")
        self.data = memoryview(data)
        self.pages = defaultdict(list)
        for offset in range(self.size, len(data), self.size):
            if data[offset] == 1:
                self.pages[_u32(data, offset + 4)].append(offset // self.size)

    def page(self, number):
        start = number * self.size
        _require(0 < start < len(self.data), "invalid page")
        return self.data[start:start + self.size]

    @staticmethod
    def row(page, slot):
        count = _u16(page, 12)
        _require(0 <= slot < count and 14 + count * 2 <= len(page), "bad slot")
        offset = 14 + slot * 2
        entry = _u16(page, offset)
        # ACE can leave a zero-width deleted slot at the page end (0xd000).
        # Bit 12 belongs to the offset: 0x1000 is the next row's upper bound.
        previous = _u16(page, offset - 2) if slot else None
        start = entry & 0x3fff
        end = previous & 0x3fff if slot else len(page)
        _require(14 + count * 2 <= start <= end <= len(page)
                 and (start < end or entry & 0x8000)
                 and (not slot or end < len(page) or previous & 0x8000),
                 "bad row boundary")
        return entry & 0xc000, bytes(page[start:end])

    def blob(self, descriptor):
        _require(len(descriptor) >= 12, "short long-value descriptor")
        word = _u32(descriptor, 0)
        length, mode = word & 0x3fffffff, word >> 30
        _require(length <= len(self.data) and mode != 3, "bad long-value length")
        if mode == 2:
            _require(len(descriptor) == length + 12, "inline size mismatch")
            return descriptor[12:]
        pointer = _u32(descriptor, 4)
        result = bytearray()
        seen = set()
        while pointer:
            _require(pointer not in seen, "long-value cycle")
            seen.add(pointer)
            page = self.page(pointer >> 8)
            _require(page[0] == 1 and page[4:8] == b"LVAL", "bad long-value page")
            flags, part = self.row(page, pointer & 255)
            _require(not flags, "unsupported long-value slot")
            if mode == 1:
                result.extend(part)
                break
            pointer = _u32(part, 0)
            result.extend(part[4:])
            _require(len(result) <= length, "long-value overflow")
        _require(len(result) == length, "truncated long value")
        return bytes(result)

    def columns(self, number):
        page = self.page(number)
        _require(page[0] == 2 and not _u32(page, 4), "unsupported table definition")
        count = _u16(page, 45)
        start = 63 + 12 * _u32(page, 51)
        pos = start + 25 * count
        _require(count > 0 and pos <= len(page), "column count")
        fields = {}
        for offset in range(start, pos, 25):
            length = _u16(page, pos)
            pos += 2
            name = bytes(page[pos:pos + length]).decode("utf-16le")
            pos += length
            _require(name and name not in fields and pos <= len(page), "bad column name")
            fields[name] = (page[offset], _u16(page, offset + 5), _u16(page, offset + 7),
                            page[offset + 15] & 1, _u16(page, offset + 21), _u16(page, offset + 23))
        return fields

    def decode(self, fields, row, catalog):
        n = _u16(row, 0)
        mask = len(row) - (n + 7) // 8
        _require(n == len(fields) and mask >= 2, "unexpected column layout")
        values = {}
        for name, (kind, col, var, fixed, offset, size) in fields.items():
            if catalog and name not in ("Id", "Name", "Type", "Flags"):
                continue
            _require(col < n, "column outside null mask")
            bit = bool(row[mask + col // 8] & (1 << (col % 8)))
            if kind == 1:
                values[name] = bit
                continue
            if not bit:
                continue
            if fixed:
                a, b = offset + 2, offset + 2 + size
            else:
                count = _u16(row, mask - 2)
                pos = mask - 4 - 2 * var
                _require(var < count and pos >= 4, "variable column offset")
                a, b = _u16(row, pos), _u16(row, pos - 2)
                _require(b <= mask - 4 - 2 * count, "variable field outside record")
            _require(2 <= a <= b <= mask, "bad field boundary")
            value = row[a:b]
            if kind in (11, 12):
                value = self.blob(value)
            if kind in (10, 12):
                value = _text(value)
            elif kind in (2, 3, 4):
                value = int.from_bytes(value, 'little', signed=kind != 2)
            values[name] = value
        return values

    def records(self, number):
        fields = self.columns(number)
        count = 0
        for index in self.pages[number]:
            page = self.page(index)
            for slot in range(_u16(page, 12)):
                flags, row = self.row(page, slot)
                if flags & 0x8000:
                    continue
                _require(not flags, "unsupported overflow row")
                yield self.decode(fields, row, number == 2)
                count += 1
        _require(count == _u32(self.page(number), 16), "table row count mismatch")

    def tables(self, gaps):
        result = {}
        for entry in self.records(2):
            name = entry["Name"]
            if entry["Type"] in (4, 6):
                gaps.add(f"{name}:linked table")
            if entry["Type"] != 1 or name.startswith("MSys"):
                continue
            _require(name not in result, "duplicate table")
            rows = result[name] = []
            # Account records are off limits. Do not read them or leak their fields.
            if name in ("SecurityGroup", "SecurityUser"):
                if _u32(self.page(entry["Id"]), 16):
                    gaps.add(name + ":protected")
                continue
            try:
                rows.extend(self.records(entry["Id"]))
            except (ValueError, IndexError, struct.error, OverflowError):
                gaps.add(name + ":Jet records")
        return result


# Exactly these factory strings are present in both the Stu and Pro blank
# ObjData archives. Zero is a valid ID. Do not equate a low ID with a system tag.
_BUILTINS = {"inputstime", "inputetime", "inputuser1", "inputuser2"}
_IDENTIFIER = re.compile(r'[$\w]+', re.UNICODE)
# MCGS script strings use double quotes. A leading single quote comments a
# line. Ignore doubled quotes, escaped quotes and C-style comments as well.
_SKIP = re.compile(r'"(?:""|\\.|[^"\\\r\n])*"|' + r"(?m:^[ \t]*'[^\r\n]*)|//[^\r\n]*|/\*[\s\S]*?\*/")
_REQUIRED = frozenset(("Alarm", "Data", "DDEConnection", "DDEConnectionPoint",
                       "SecurityGroup", "SecurityUser", "Stgy", "System", "Trigger",
                       "WndControl", "WndDevice", "WndUser"))


class _Index:
    def __init__(self):
        self.names = {}
        self.ids = {}
        self.channels = defaultdict(set)
        self.refs = defaultdict(set)
        self.gaps = set()
        self.stats = Counter()

    def register(self, name, ident, system=False):
        key = name.casefold()
        _require(key and key not in self.names and ident not in self.ids, "ambiguous ObjData identity")
        self.names[key] = (name, ident, system or key.startswith("$") or key in _BUILTINS)
        self.ids[ident] = key
        if not _IDENTIFIER.fullmatch(name):
            self.gaps.add("System/ObjData:non-identifier names")

    def reference(self, value, where):
        key = self.ids.get(value) if type(value) is int else str(value).casefold()
        if key in self.names:
            self.refs[key].add(where)
        elif value not in (None, "", -1, 0xffffffff):
            self.gaps.add(where.split(':')[0] + ":unresolved target")

    def expression(self, text, where):
        if text:
            for token in _IDENTIFIER.finditer(_SKIP.sub(" ", text)):
                key = token.group().casefold()
                if key in self.names:
                    self.refs[key].add(where)

    def opaque(self, raw, where, area=None):
        """Positive candidates only. Never count a negative byte search as coverage."""
        self.gaps.add(area or where)
        if not raw:
            return
        for offset, encoding in ((0, "utf-16le"), (1, "utf-16le"), (0, "gb18030")):
            text = raw[offset:].decode(encoding, "replace")
            for token in _IDENTIFIER.finditer(text):
                key = token.group().casefold()
                if key in self.names:
                    self.refs[key].add(where + ":candidate")

    def channel(self, device, tag, hmi, ident=None):
        if not hmi:
            return
        key = hmi.casefold()
        if key not in self.names or not tag or not device:
            self.gaps.add("WndDevice:unresolved binding")
            return
        self.channels[key].add(f"{device}:{tag}")
        if ident not in (None, -1, 0xffffffff, self.names[key][1]):
            self.gaps.add("WndDevice:binding ID mismatch")

    def finish(self, family, digest, tables):
        areas = tuple(sorted(self.gaps))
        covered = tuple(sorted(t for t in tables if not any(
            a == t or a.startswith((t + ":", t + "/")) for a in areas)))
        variables = {}
        for key, (name, ident, system) in self.names.items():
            variables[key] = VariableReferenceReport(
                name, ident, system, tuple(sorted(self.channels.get(key, ()))),
                tuple(sorted(self.refs.get(key, ()))), not areas, areas)
        items = variables.values()
        referenced = sum(bool(v.external_references) for v in items)
        summary = dict(self.stats, total_variables=len(items), system_variables=sum(v.is_system for v in items),
                       referenced_variables=referenced, zero_reference_variables=len(items) - referenced,
                       device_bound_variables=sum(bool(v.device_channels) for v in items),
                       orphan_variables=sum(not v.device_channels and not v.external_references for v in items),
                       non_system_orphans=sum(not v.is_system and not v.device_channels and
                                              not v.external_references for v in items),
                       safe_to_delete=sum(v.safe_to_delete_variable for v in items),
                       tables_seen=sorted(tables))
        return HmiReferenceScanResult(family, digest, variables, not areas, covered, areas, summary)


# ID columns below are object references, not the primary key of the row.
_ID_COLUMNS = {
    "Alarm": {"idataobjid", "irelatepointid"},
    "DDEConnection": {"idataid"},
    "Data": {"idataid", "argvobjid"},
}
_TEXT_AREAS = {"Alarm", "Data", "DataSave", "Recipe", "Prog", "ObjRef", "Ref",
               "SysReg", "DDEConnection", "DDEConnectionPoint"}


def _table_rows(index, table, rows):
    """Incoming business edges. Unknown numeric fields may contain packed IDs."""
    if table not in _TEXT_AREAS:
        index.gaps.add(table + ":unknown table")
    for number, row in enumerate(rows):
        where = f"{table}:{row.get('strName') or row.get('name') or number}"
        if not row:
            index.gaps.add(table + ":empty record")
        for column, value in row.items():
            key = column.casefold()
            if isinstance(value, bytes):
                # A familiar column name does not establish a binary encoding.
                if value:
                    index.opaque(value, where, f"{table}:{column}")
            elif key in _ID_COLUMNS.get(table, ()) or key in (
                "var_id", "variable_id", "target_id", "targetid", "idataobjid",
            ):
                index.reference(value, where)
            elif key in ("binding", "var_name", "variable", "target", "target_name"):
                index.reference(value, where)
            elif key in ("source", "script", "expression", "condition", "strscript", "strexpression"):
                if isinstance(value, str):
                    index.expression(value, where)
                elif value is not None:
                    index.gaps.add(f"{table}:{column}")
            elif key not in ("iid", "name", "strname", "strnote", "id"):
                index.gaps.add(f"{table}:{column}")
                if isinstance(value, str):
                    index.expression(value, where + ":candidate")


def _objects(index, family, raw):
    from mcs_device_s7plus import checked_objdata

    _, objects = checked_objdata(raw, project_family=family)
    for obj in objects:
        index.register(obj.name.value, obj.id)
    for obj in objects:
        if obj.kind == 0xffffffff:
            index.stats["data_groups"] += 1
            for member in obj.members:
                index.reference(member.value, "DataSave:" + obj.name.value)
        if family == "Stu" and obj.suffix[7]:
            index.reference(obj.id, "Alarm:ObjData:" + obj.name.value)
            index.opaque(obj.alarm_extension, "Alarm:" + obj.name.value, "System/ObjData:alarm extension")
    if family == "Pro":
        from pro_s7plus_objdata import _format

        records = _format.variables(raw)
        if records.alarm_spans is None:
            index.gaps.add("System/ObjData:alarm spans")
        else:
            for ident, spans in records.alarm_spans.items():
                if spans:
                    index.reference(ident, f"Alarm:ObjData:{ident}")
                    index.gaps.add("System/ObjData:alarm parameters")
    # A byte roundtrip proves the extent of a record, not the meaning of
    # every numeric field, e.g. reverse group indices or driver-specific IDs.
    index.gaps.add("System/ObjData:unverified numeric attributes")
    index.stats["objdata_records"] = len(objects)


def _bind(index, device, channels):
    # All device decoders pass the native status record before user records.
    # The status object can be named while its wire ID is still UINT_MAX.
    for slot, channel in enumerate(channels):
        index.stats["channel_records"] += 1
        bound = getattr(channel, "bound_flag", getattr(channel, "lookup_field", None))
        alias = channel.hmi_name.value
        key = alias.casefold()
        if key in index.names:
            name, ident, system = index.names[key]
            if name != alias:
                index.gaps.add("WndDevice:binding name mismatch")
            if slot == 0 and not system:
                index.names[key] = (name, ident, True)
        # A pending (0,0) user channel is bound by its alias, never by the
        # wire ID of zero (a valid built-in ObjData ID).
        index.channel(device, channel.plc_tag.value, alias, channel.obj_id if bound else None)
        if getattr(channel, "processing", None):
            index.gaps.add("WndDevice:channel processing")


def _smart_parent(index, cursor):
    """Stu Ethernet host with CDeviceDllPlc children. Do not decode private PLC data."""
    from pro_host_leaf import ProChannel
    from pro_device_archive import ClassMap

    classes = ClassMap()
    classes.read(cursor, b"CDevHalTcpip")
    cursor.read_mfc_string()
    cursor.read_mfc_string()
    cursor.read(18)
    count = cursor.u16()
    _require(count < 0xffff, "extended child count")
    for _ in range(count):
        classes.read(cursor, b"CDeviceDllPlc")
        name = cursor.read_mfc_string().value
        cursor.read_mfc_string()
        cursor.read(20)
        path = cursor.read_mfc_string().value
        _require(path.replace("\\", "/").lower().endswith("/smart200_ex.ui"), "unknown PLC layout")
        cursor.read(13)
        status = ProChannel.parse(cursor, classes.read)
        channels = [ProChannel.parse(cursor, classes.read) for _ in range(cursor.u32())]
        cursor.read(cursor.u32())
        _bind(index, name, [status, *channels])
        index.gaps.add("WndDevice:Smart200 private payload")
    cursor.read(6)
    cursor.read_mfc_string()
    cursor.read_mfc_string()
    cursor.read(16)


def _empty_s7plus(cursor):
    """New Stu device before the first symbol import. No AGLINK cache or tree."""
    import mcs_device_s7plus as s7

    magic, schema, size = struct.unpack("<HHH", cursor.read(6))
    _require(magic == 0xffff and schema == 0 and cursor.read(size) == b"CDeviceDllTag", "S7Plus class")
    name, driver = cursor.read_mfc_string(), cursor.read_mfc_string()
    fields, path = cursor.read(20), cursor.read_mfc_string()
    _require(path.value.replace("\\", "/").rsplit("/", 1)[-1].casefold() == s7.S7PLUS_MODULE,
             "S7Plus module")
    parameters = struct.unpack("<IIBI", cursor.read(13))
    status = s7.DeviceChannel.parse(cursor)
    _require(cursor.u32() == 0, "expected zero S7Plus channels")
    outer = s7.TlvContainer.parse(cursor.read(cursor.u32()))
    s7.check_tlv_ids(outer, (1, 5, 10, 99, 65535))
    inner = s7.TlvContainer.parse(outer.get(65535).payload)
    s7.check_tlv_ids(inner, (1, 2, 3, 4, 5, 6, 7))
    projects = s7.decode_projects(outer.get(10).payload)
    tree = s7.SymbolTree("", ())
    _require(not outer.get(5).payload and not any(p.name for p in projects)
             and inner.get(3).payload == tree.encode()
             and not s7.parse_tag_map_tlv(inner.get(5).payload, inner.get(6).payload, inner.get(7).payload),
             "inconsistent empty S7Plus archive")
    settings = s7.DriverSettings.parse(outer.get(1).payload)
    payload = s7.DriverPayload(outer, inner, settings, projects, b"", tree, ())
    return s7.S7PlusDevice(schema, name, driver, fields, path, *parameters,
                           status, (), payload, cursor.u16())


def _devices(index, family, raw):
    import mcs_device_freetag as ft
    import mcs_device_s7plus as s7

    if family == "Pro":
        archive = s7.checked_archive(raw, project_family=family)
        for device in archive.leaves():
            _bind(index, device.name.value, (device.status, *device.channels))
            if device.payload:
                index.gaps.add("WndDevice:Pro private payload")
        return
    if b"Inovance_EVOs_Ethernet_FreeTag" in raw or "Inovance_EVOs_Ethernet_FreeTag".encode("utf-16le") in raw:
        archive = ft.WndDeviceArchive.parse(raw)
        _require(archive.encode() == raw, "FreeTag roundtrip")
        _bind(index, archive.dev_name.value, (archive.system_channel, *archive.channels))
        index.gaps.add("WndDevice:FreeTag private payload")
        return
    cursor = s7.BinaryCursor(raw)
    _require(cursor.u32() == 4, "device archive version")
    cursor.u8()
    _require(cursor.read(8) == struct.pack("<d", 12345.6) and
             cursor.read_mfc_string().value == "MCGS-SET DOCUMENT;VERSION 01.00", "device header")
    count = cursor.u16()
    _require(count < 0xffff, "extended device count")
    for _ in range(count):
        start = cursor.pos
        if raw[start + 6:start + 18] == b"CDevHalTcpip":
            _smart_parent(index, cursor)
        else:
            try:
                device = s7.S7PlusDevice.parse(cursor)
            except s7.CodecError:
                cursor.pos = start
                device = _empty_s7plus(cursor)
            _require(device.encode() == raw[start:cursor.pos], "S7Plus roundtrip")
            _bind(index, device.name.value, (device.status, *device.channels))
            index.gaps.add("WndDevice:S7Plus private payload")
    _require(not cursor.remaining, "trailing device archive")


def _control(index, record, parent, number):
    from 原生界面样式 import CommonEnvelope, GenericMetadata, GroupArchive
    from mcs_window_archive import Reader

    kind = record.type_id
    where = f"{parent}:#{number}"
    area = parent.split(':', 1)[0] + f":0x{kind:x}"
    try:
        common = CommonEnvelope.parse(record)
        _require(common.to_record().payload == record.payload, "control roundtrip")
        where += ":" + common.name.value
        index.stats["controls"] += 1
        for animation in common.animations:
            index.expression(animation.get("expression"), where)
            for key in ("expressions", "action_texts"):
                for value in animation.get(key, ()):
                    index.expression(value, where)
            for key in ("minimum", "maximum"):
                index.expression(animation.get(key), where)
            if animation.get("tail_arrays"):
                index.gaps.add(area + ":animation extension")
        if common.metadata.value:
            try:
                meta = GenericMetadata.parse(common.metadata.value)
                for event in meta.events:
                    index.expression(event.source.value, where + ":" + event.event_name.value)
                    if event.compiled.value or event.tail_array.value:
                        index.gaps.add(area + ":event extension")
                if meta.tail:
                    index.gaps.add(area + ":metadata tail")
            except Exception:
                index.opaque(common.metadata.value, where, area + ":metadata")
        if kind == 0x503a:
            for i, child in enumerate(GroupArchive.parse(record).children):
                _control(index, child, where, i)
        elif kind == 0x5025:
            from mcs_input_text import InputRecord
            control = InputRecord.parse(common.project_without_animations())
            index.expression(control.enabled_expression, where)
            index.expression(control.variable, where)
            if control.variable and control.variable.casefold() in index.names:
                if control.variable_id not in (-1, 0xffffffff, index.names[control.variable.casefold()][1]):
                    index.gaps.add(area + ":input ID mismatch")
        elif kind == 0x5027:
            from mcs_button_control import ButtonArchive
            button = ButtonArchive.parse(common.project_without_animations())
            for field in (button.enabled_expression, button.release_script, button.metadata.properties.press_script):
                index.expression(field.value, where)
            action = button.data_object_action_semantics()
            if action.get("variable"):
                index.reference(action["variable"], where)
            if action.get("binding_status") in ("unknown", "unavailable"):
                index.opaque(common.content, where, area + ":button action")
        elif kind == 0x502e:
            from 原生趋势样式 import HistoryCurveStyle, _history_bindings
            style = HistoryCurveStyle(common.content)
            fields, bindings = _history_bindings(style)
            for value in bindings:
                index.expression(value, where)
            for key, span in fields.items():
                if re.fullmatch(r"curve\d+_(source|output|max|min)", key):
                    index.expression(Reader(span.raw).cstring()[0], where)
            if fields["opaque_tail"].raw:
                index.gaps.add(area + ":history tail")
        elif kind == 0x5033:
            from 当前存盘浏览样式 import parse_current_save_data, saved_data_time_filter
            layout = parse_current_save_data(common.content)
            for entry in layout.metadata["native_field_list"]:
                index.expression(entry["name"], where)
            time_filter = saved_data_time_filter(layout)
            for key in ("start_variable", "end_variable"):
                index.expression(time_filter[key], where)
        elif kind not in (0x5002, 0x5004, 0x5008, 0x5009):
            index.opaque(common.content, where, area + ":unparsed properties")
        # A render/style roundtrip alone cannot rule out numeric or dynamic dependencies.
        if common.content:
            index.gaps.add(area + ":private fields")
    except Exception:
        index.opaque(record.payload, where, area + ":decode")


def _main_window(index, raw):
    """MainCtrl uses two name/ID lists, not the WndUser control layout."""
    from mcs_window_archive import Reader

    _require(Reader(raw, 12).cstring()[0] == "MCGS-SET DOCUMENT;VERSION 01.00", "main header")
    # Both factory primitives expose root_prefix_size=796. Never count startup
    # page names as tag references, even if a page and a tag share a name.
    reader = Reader(raw, 796)
    for _ in range(2):
        count = reader.u16()
        reader.count_extent(count, 1)
        for _ in range(count):
            reader.cstring()
        _require(reader.u16() == count, "main window name/ID count")
        reader.take(4 * count)
        index.stats["main_page_links"] += count
    for data in (raw[:796], raw[reader.pos:]):
        if data:
            index.opaque(data, "WndControl:main", "WndControl:private fields")
            for match in re.finditer(b"\xff\xfe\xff", data):
                try:
                    value = Reader(data, match.start()).cstring()[0]
                except (ValueError, UnicodeError, struct.error):
                    continue
                if value.startswith("!") or "\n" in value:
                    index.expression(value, "WndControl:main:candidate")


def _window(index, table, row, raw):
    from mcs_window_archive import WindowArchive
    from 窗口事件归档 import 窗口事件

    where = f"{table}:{row.get('strName') or row['iID']}"
    window = WindowArchive.parse(raw)
    _require(window.to_bytes() == raw, "window roundtrip")
    index.stats["windows"] += 1
    for i, record in enumerate(window.controls):
        _control(index, record, where, i)
    settings = window.settings()
    events = 窗口事件.解析(settings.event_tail)
    _require(events.序列化() == settings.event_tail, "event roundtrip")
    for name in ("打开", "循环", "退出"):
        index.expression(getattr(events, name), where + ":" + name)
    if events.扩展 or any(events.编译缓存):
        index.opaque(events.扩展, where, table + ":event extensions")


def _strategies(index, tables, system):
    import mcgs_recipe_strategy as st
    import mcgs_native_zip as nz

    strategies, triggers = [], []
    for row in tables.get("Stgy", ()):
        raw = nz.unpack_if_wrapped(row["lbObjects"])
        try:
            nodes = st.parse_strategy_array(raw)
            _require(st.serialize_strategy_array(nodes) == raw, "strategy roundtrip")
            strategies.extend(nodes)
        except Exception:
            index.opaque(raw, "Prog:Stgy", "Stgy:strategy array")
    try:
        raw = system["StgyAndTrigger"]
        registry = st.StrategyAndTrigger.parse(raw)
        _require(registry.serialize() == raw, "registry roundtrip")
        triggers = registry.triggers
        if st.serialize_strategy_array(strategies) != st.serialize_strategy_array(registry.strategies):
            index.gaps.add("Stgy:registry mismatch")
            strategies.extend(registry.strategies)
    except Exception:
        index.gaps.add("System/StgyAndTrigger:decode")
    # The native codec preserves state_word, tail_words and trigger DWORDs,
    # but does not establish the semantics of every one of these fields.
    index.stats["strategies"] = len(strategies)
    index.stats["triggers"] = len(triggers)
    if strategies:
        index.gaps.add("Stgy:unverified numeric attributes")
    if triggers:
        index.gaps.add("Trigger:unverified numeric attributes")
    for n, node in enumerate(strategies):
        for i, row in enumerate(node.fields["rows"]):
            for j, cell in enumerate(row.fields["cells"]):
                for field in ("conditions", "actions"):
                    for k, action in enumerate(cell.fields[field]):
                        path = f"Prog:{node.fields['name']}:{n}.{i}.{j}:{field}[{k}]"
                        index.expression(action.fields.get("source") or action.fields.get("expression"), path)
                        if action.fields.get("compiled"):
                            index.gaps.add("Stgy:compiled code")
                        index.stats["strategy_nodes"] += 1
    # On Pro, multiple native triggers can share the same first DWORD.
    # Compare serialized payloads as a multiset, retaining repeated entries.
    mirrors = Counter(st.serialize_trigger_payload(trigger) for trigger in triggers)
    for number, trigger in enumerate(triggers):
        index.expression(trigger.fields.get("event_expression"), f"Trigger:{number}")
        if trigger.fields.get("event_cache"):
            index.gaps.add("Trigger:event cache")
    for row in tables.get("Trigger", ()):
        ident = row["iID"]
        blob = nz.unpack_if_wrapped(row["lbContext"])
        if mirrors[blob]:
            mirrors[blob] -= 1
            index.stats["matched_trigger_mirrors"] += 1
        else:
            index.opaque(blob, f"Trigger:{ident}", "Trigger:registry mismatch")
    if any(mirrors.values()):
        index.gaps.add("Trigger:missing mirror")


def _system_areas(index, system):
    import mcgs_recipe_strategy as st
    import mcs_device_freetag as ft

    recipes = set()
    for key, blob in system.items():
        area = "System/" + key
        try:
            if key in ("ObjData", "StgyAndTrigger", "MCGSVER"):
                continue
            if key in ("TPCInfo", "MCGSTPCSize", "ProWndBGColor"):
                blob.decode("utf-16le")
            elif key == "ObjPointerRule":
                rules = ft.ObjPointerRuleArchive.parse(blob)
                for record in rules.records:
                    index.expression(record.rule_expr.value, area + ":" + record.obj_name.value)
                if rules.records:
                    index.gaps.add(area + ":derived registry")
            elif key == "MCGS_RECIPE_DATA":
                names = st.parse_recipe_index(blob)
                _require(st.serialize_recipe_index(names) == blob and len(names) == len(set(names)), "recipe index")
                recipes.update(names)
            elif key.startswith("MCGS_RECIPE_"):
                group = st.RecipeGroup.parse(blob)
                _require(group.serialize() == blob and key == "MCGS_RECIPE_" + group.name, "recipe group")
                for i, field in enumerate(group.fields):
                    index.reference(field.binding, f"Recipe:{group.name}:{i}")
                if isinstance(group.log_tail, bytes) and group.log_tail:
                    index.opaque(group.log_tail, "Recipe:" + group.name, area + ":log tail")
            elif key in ("ObjRef", "Ref", "SysReg", "Prog", "Alarm", "DataSave"):
                index.opaque(blob, area)
            elif blob:
                # Language libraries, picture bytes, communication settings and F4
                # caches are not script text. Never promote their text to a real edge.
                index.gaps.add("System/MCGS_PICTURE_DATA_*" if key.startswith("MCGS_PICTURE_DATA_") else area)
        except Exception:
            index.gaps.add(area + ":decode")
    actual = {key[12:] for key in system if key.startswith("MCGS_RECIPE_") and key != "MCGS_RECIPE_DATA"}
    if recipes != actual:
        index.gaps.add("System/MCGS_RECIPE_DATA:registry mismatch")


def _scan_tables(index, tables, family):
    import mcgs_native_zip as nz
    from mcgs_family import identify_family

    index.gaps.update(name + ":missing" for name in _REQUIRED.difference(tables))
    system = {}
    for row in tables.get("System", ()):
        name = row.get("strName")
        if not name or name in system:
            index.gaps.add("System:missing/duplicate row name")
            continue
        try:
            system[name] = nz.unpack_if_wrapped(row["lbContext"])
        except Exception:
            index.gaps.add("System/" + name + ":envelope")
    try:
        actual = identify_family(system["MCGSVER"].decode("utf-16le"))
        _require(actual in ("Stu", "Pro"), "unknown family")
        if actual != family:
            index.gaps.add("System/MCGSVER:extension mismatch")
        family = actual
    except Exception:
        index.gaps.add("System/MCGSVER:unverified family")
    try:
        _objects(index, family, system["ObjData"])
    except Exception:
        index.gaps.add("System/ObjData:decode")
    if not index.names:
        index.gaps.add("System/ObjData:no validated inventory")
    _system_areas(index, system)
    try:
        _strategies(index, tables, system)
    except Exception:
        index.gaps.update(("Stgy:decode", "Trigger:decode", "System/StgyAndTrigger:decode"))

    for table, rows in tables.items():
        if table in ("System", "Stgy", "Trigger", "SecurityGroup", "SecurityUser"):
            continue
        if table not in ("WndControl", "WndUser", "WndDevice"):
            _table_rows(index, table, rows)
            continue
        for i, row in enumerate(rows):
            label = f"{table}:{row.get('strName') or i}"
            try:
                raw = nz.unpack_if_wrapped(row["lbObjects"])
            except Exception:
                index.gaps.add(label + ":envelope")
                continue
            try:
                if table == "WndDevice":
                    _devices(index, family, raw)
                elif table == "WndControl":
                    _main_window(index, raw)
                else:
                    _window(index, table, row, raw)
            except Exception:
                if table == "WndDevice":
                    # A channel assignment is never a business reference.
                    index.gaps.add(label + ":unparsed device")
                else:
                    index.opaque(raw, label, label + ":decode")
    return family


def _read_native(path, native):
    # Run only inside the isolated interpreter. The codecs use bare sibling
    # imports; modifying the engine's module cache would mix different skills.
    sys.path.insert(0, str(native))
    index = _Index()
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    family = "Stu" if path.suffix.lower() == ".mcs" else "Pro"
    try:
        tables = _Jet(data).tables(index.gaps)
    except (ValueError, IndexError, KeyError, struct.error, OverflowError):
        tables = {}
        index.gaps.add("Jet:catalog or file layout")
    family = _scan_tables(index, tables, family)
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise RuntimeError("HMI project changed while scanning")
    return dict(family=family, digest=digest, tables=list(tables), names=index.names,
                channels={k: sorted(v) for k, v in index.channels.items()},
                refs={k: sorted(v) for k, v in index.refs.items()},
                gaps=sorted(index.gaps), stats=index.stats)


def scan_hmi_references(project_path: str | Path, *, skill_root: str | Path | None = None,
                        warm_stu=False) -> HmiReferenceScanResult:
    """Inventory an offline file without a scratch DB. Only use a trusted local skill.

    For an unreadable MCGSVER, the suffix is a tentative family and the
    result carries an explicit gap. Missing dependencies or a changing source
    raise an exception instead of returning a possibly stale inventory.
    """
    started = perf_counter()
    path = Path(project_path).expanduser().resolve(strict=True)
    if not path.is_file() or path.suffix.lower() not in (".mcs", ".mcp"):
        raise ValueError("Expected an existing .MCS or .MCP file")
    from engine.bridge_paths import bridge_root
    root = bridge_root(skill_root)
    native = Path(root).expanduser().resolve() / "scripts" / "native"
    if not (native / "mcgs_native_zip.py").is_file():
        raise FileNotFoundError(f"Missing mcgs-engineering native codecs: {native}")
    command = [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(Path(__file__).resolve()),
               str(path), str(native)]
    from engine.core.errors import process_json
    if warm_stu and path.suffix.lower() == ".mcs":
        from engine.adapters.hmi.stu_daemon import read_stu_data
        from tempfile import TemporaryDirectory
        import shutil
        with TemporaryDirectory(prefix="stu-ref-") as folder:
            shutil.copyfile(path, Path(folder) / "source.MCS")
            payload = read_stu_data(folder, native.parent.parent, "references")
    else:
        proc = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        payload = process_json(proc, stage="MCGS 离线引用扫描")
    index = _Index()
    index.names = payload["names"]
    index.channels = payload["channels"]
    index.refs = payload["refs"]
    index.gaps.update(payload["gaps"])
    index.stats.update(payload["stats"])
    result = index.finish(payload["family"], payload["digest"], payload["tables"])
    result.summary["elapsed_ms"] = round((perf_counter() - started) * 1000, 2)
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3 or not sys.flags.isolated or not sys.dont_write_bytecode:
        raise SystemExit("Use scan_hmi_references(project_path) from Python.")
    print(json.dumps(_read_native(Path(sys.argv[1]), Path(sys.argv[2])), separators=(",", ":")))
