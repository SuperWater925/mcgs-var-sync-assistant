"""Offline codec for family-specific Stu and Pro WndDevice archives.

The AGLINK cache is a vendor binary payload; the Mcgs type tree, driver
directories and CArchive records are decoded independently. No DLL, editor,
database or network is used here.
"""
from __future__ import annotations

import re
import struct
import zlib
from collections import Counter
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from hashlib import sha256
from itertools import product

import mcgs_native_zip as envelope
from mcs_device_freetag import (
    BinaryCursor, CodecError, DeviceChannel, MfcString, TlvContainer, pack_utf8_len32,
    make_device_objdata_record, parse_objdata_blob, serialize_objdata_blob,
)
from s7plus_channels import TagMapEntry, encode_tag_map, native_import_record, parse_tag_map_tlv
from 对象归档 import validate_objects

S7PLUS_MODULE = "siemens_s7plus_1200_1500_tag.ui"
AGLINK_HEADER = b"AGLINK\0\0"
ROOT_NAME = "MCGS_ROOT"


def read_count(cursor: BinaryCursor, minimum_item_bytes: int) -> int:
    count = cursor.u32()
    if count > cursor.remaining // minimum_item_bytes:
        raise CodecError(f"count {count} exceeds remaining bytes at {cursor.pos}")
    return count


def finish(cursor: BinaryCursor, item: str) -> None:
    if cursor.remaining:
        raise CodecError(f"{item}: {cursor.remaining} trailing bytes at {cursor.pos}")


@dataclass
class TypeMember:
    name: str
    type_name: str
    comment: str
    auxiliary: int

    @classmethod
    def parse(cls, cursor: BinaryCursor) -> TypeMember:
        return cls(cursor.read_utf8_len32(), cursor.read_utf8_len32(),
                   cursor.read_utf8_len32(), cursor.u32())

    def encode(self) -> bytes:
        return (
            pack_utf8_len32(self.name)
            + pack_utf8_len32(self.type_name)
            + pack_utf8_len32(self.comment)
            + struct.pack("<I", self.auxiliary)
        )


@dataclass
class SymbolType:
    kind: int
    type_code: int
    name: str
    comment: str
    byte_size: int
    access: int
    element_type: str = ""
    dimensions: tuple[tuple[int, int], ...] = ()
    members: tuple[TypeMember, ...] = ()

    @classmethod
    def parse(cls, cursor: BinaryCursor) -> SymbolType:
        node = cls(cursor.u8(), cursor.u32(), cursor.read_utf8_len32(),
                   cursor.read_utf8_len32(), cursor.u32(), cursor.u32())
        if node.kind == 1 and node.type_code == 19:
            node.element_type = cursor.read_utf8_len32()
            node.dimensions = tuple(
                (cursor.i32(), cursor.i32()) for _ in range(read_count(cursor, 8))
            )
        elif node.kind == 2 and node.type_code == 20:
            node.members = tuple(TypeMember.parse(cursor) for _ in range(read_count(cursor, 16)))
        elif node.kind != 0:
            raise CodecError(f"unsupported type kind/code at {cursor.pos}: {node.kind}/{node.type_code}")
        return node

    def encode(self) -> bytes:
        parts = [
            struct.pack("<BI", self.kind, self.type_code),
            pack_utf8_len32(self.name),
            pack_utf8_len32(self.comment),
            struct.pack("<II", self.byte_size, self.access),
        ]
        if self.kind == 1:
            parts.extend((pack_utf8_len32(self.element_type), struct.pack("<I", len(self.dimensions))))
            parts.extend(struct.pack("<ii", lo, hi) for lo, hi in self.dimensions)
        elif self.kind == 2:
            parts.append(struct.pack("<I", len(self.members)))
            parts.extend(member.encode() for member in self.members)
        return b"".join(parts)


@dataclass
class SymbolTree:
    root: str
    types: tuple[SymbolType, ...]

    @classmethod
    def parse(cls, data: bytes) -> SymbolTree:
        cursor = BinaryCursor(data)
        root = cursor.read_utf8_len32()
        tree = cls(root, tuple(SymbolType.parse(cursor) for _ in range(read_count(cursor, 21))))
        finish(cursor, "MCGS type tree")
        table = tree.by_name()
        if tree.root != ROOT_NAME or tree.root not in table or table[tree.root].kind != 2:
            raise CodecError(f"missing supported tree root: {tree.root!r}")
        for definition in tree.types:
            names = [member.type_name for member in definition.members if member.type_name]
            if definition.kind == 1:
                if not definition.dimensions or any(lo > hi for lo, hi in definition.dimensions):
                    raise CodecError(f"invalid array dimensions on {definition.name!r}")
                names.append(definition.element_type)
            missing = set(names).difference(table)
            if missing:
                raise CodecError(f"type {definition.name!r} references unknown types {sorted(missing)!r}")
        return tree

    def by_name(self) -> dict[str, SymbolType]:
        table = {definition.name: definition for definition in self.types}
        if len(table) != len(self.types) or "" in table:
            raise CodecError("empty or duplicate S7Plus type definition name")
        return table

    def encode(self) -> bytes:
        return b"".join((pack_utf8_len32(self.root), struct.pack("<I", len(self.types)),
                         *(definition.encode() for definition in self.types)))

    def iter_members(self, limit: int = 1_000_000):
        """Yield (path tuple, scalar type or None, member comment).

        Paths represent the Mcgs tree, including its PLC display alias. Their
        correspondence to the private channel names requires a native fixture.
        An empty type reference is a recorded placeholder and yields None.
        """
        table = self.by_name()
        visited_rows = 0

        def walk(name, path, ancestors, comment):
            nonlocal visited_rows
            visited_rows += 1
            if visited_rows > limit or name in ancestors:
                raise CodecError(f"cyclic or oversized tree at {path!r}")
            if not name:
                yield path, None, comment
                return
            node = table[name]
            if node.kind == 0:
                yield path, node, comment
            elif node.kind == 1:
                ranges = [range(lo, hi + 1) for lo, hi in node.dimensions]
                combinations = 1
                for axis in ranges:
                    combinations *= len(axis)
                    if combinations > limit:
                        raise CodecError(f"array expansion exceeds limit at {path!r}")
                for indices in product(*ranges):
                    element = path[-1] + "".join(f"[{value}]" for value in indices)
                    yield from walk(node.element_type, (*path[:-1], element), (*ancestors, name), comment)
            else:
                for member in node.members:
                    yield from walk(member.type_name, (*path, member.name),
                                    (*ancestors, name), member.comment)
        yield from walk(self.root, (), (), "")


@dataclass
class DriverProperty:
    entry_code: int
    attributes: int
    marker: int
    name: str
    encoded_value: bytes

    @classmethod
    def parse(cls, data: bytes) -> DriverProperty:
        cursor = BinaryCursor(data)
        entry_code, attributes, marker, value_offset = struct.unpack("<IIII", cursor.read(16))
        name = cursor.read(value_offset - 16).decode("utf-8")
        return cls(entry_code, attributes, marker, name, cursor.read(cursor.remaining))

    def encode(self) -> bytes:
        name = self.name.encode("utf-8")
        return (
            struct.pack("<IIII", self.entry_code, self.attributes, self.marker, len(name) + 16)
            + name + self.encoded_value
        )


@dataclass
class DriverSettings:
    reserved: tuple[int, int, int, int]
    properties: tuple[DriverProperty, ...]

    @classmethod
    def parse(cls, data: bytes) -> DriverSettings:
        cursor = BinaryCursor(data)
        marker, count, total, flag, directory, field1, field2, field3 = struct.unpack(
            "<8I", cursor.read(32)
        )
        if marker != 50000 or total != len(data) or directory < 32 or directory + count * 4 != total:
            raise CodecError("invalid driver property directory")
        offsets = struct.unpack_from(f"<{count}I", data, directory)
        boundaries = (*offsets, directory)
        if boundaries[0] != 32 or any(
            end - start < 16 for start, end in zip(boundaries, boundaries[1:])
        ):
            raise CodecError("invalid driver property record boundaries")
        properties = tuple(
            DriverProperty.parse(data[start:end]) for start, end in zip(boundaries, boundaries[1:])
        )
        return cls((flag, field1, field2, field3), properties)

    def encode(self) -> bytes:
        chunks = []
        offsets = []
        offset = 32
        for prop in self.properties:
            offsets.append(offset)
            encoded = prop.encode()
            chunks.append(encoded)
            offset += len(encoded)
        flag, field1, field2, field3 = self.reserved
        header = struct.pack("<8I", 50000, len(chunks), offset + 4 * len(chunks),
                             flag, offset, field1, field2, field3)
        return header + b"".join(chunks) + struct.pack(f"<{len(offsets)}I", *offsets)


@dataclass
class SymbolProject:
    name: str
    flags: int


def decode_projects(data: bytes) -> tuple[SymbolProject, ...]:
    cursor = BinaryCursor(data)
    result = tuple(
        SymbolProject(cursor.read_utf8_len32(), cursor.u32())
        for _ in range(read_count(cursor, 8))
    )
    finish(cursor, "driver symbol project list")
    return result


def encode_projects(projects: tuple[SymbolProject, ...]) -> bytes:
    return struct.pack("<I", len(projects)) + b"".join(
        pack_utf8_len32(project.name) + struct.pack("<I", project.flags) for project in projects
    )


@dataclass
class DriverPayload:
    outer: TlvContainer
    inner: TlvContainer
    configuration: DriverSettings
    project_list: tuple[SymbolProject, ...]
    cache: bytes
    tree: SymbolTree
    private_map: tuple[TagMapEntry, ...]

    @classmethod
    def parse(cls, data: bytes) -> DriverPayload:
        outer = TlvContainer.parse(data)
        check_tlv_ids(outer, (1, 5, 10, 99, 65535))
        inner = TlvContainer.parse(outer.get(65535).payload)
        check_tlv_ids(inner, (1, 2, 3, 4, 5, 6, 7))
        settings = DriverSettings.parse(outer.get(1).payload)
        cache = outer.get(5).payload
        if not cache.startswith(AGLINK_HEADER):
            raise CodecError("unrecognized AGLINK cache signature")
        projects = decode_projects(outer.get(10).payload)
        tree = SymbolTree.parse(inner.get(3).payload)
        private_map = parse_tag_map_tlv(
            inner.get(5).payload, inner.get(6).payload, inner.get(7).payload
        )
        return cls(outer, inner, settings, projects, cache, tree, private_map)

    def encode(self) -> bytes:
        inner = self.inner
        # The original compressed bytes are retained if the record stream is unchanged.
        old = inner.get(5).payload
        old_map = parse_tag_map_tlv(old, inner.get(6).payload, inner.get(7).payload)
        private_data = encode_tag_map(self.private_map)
        encoded = old if old_map == self.private_map else zlib.compress(private_data)
        inner.set_payload(3, self.tree.encode())
        inner.set_payload(5, encoded)
        inner.set_payload(6, struct.pack("<Q", len(private_data)))
        inner.set_payload(7, struct.pack("<Q", len(encoded)))
        self.outer.set_payload(1, self.configuration.encode())
        self.outer.set_payload(5, self.cache)
        self.outer.set_payload(10, encode_projects(self.project_list))
        self.outer.set_payload(65535, inner.encode())
        return self.outer.encode()


def check_tlv_ids(container: TlvContainer, expected: tuple[int, ...]) -> None:
    actual = tuple(entry.entry_id for entry in container.entries)
    if actual != expected:
        raise CodecError(f"unexpected driver directory entries: {actual!r}, expected {expected!r}")


@dataclass
class S7PlusDevice:
    schema: int
    name: MfcString
    driver_name: MfcString
    device_fields: bytes
    ui_path: MfcString
    poll_interval_ms: int
    flags: int
    reserved: int
    device_parameter: int
    status: DeviceChannel
    channels: tuple[DeviceChannel, ...]
    driver: DriverPayload
    trailer: int

    @classmethod
    def parse(cls, cursor: BinaryCursor) -> S7PlusDevice:
        magic, schema, name_length = struct.unpack("<HHH", cursor.read(6))
        if magic != 0xFFFF or cursor.read(name_length) != b"CDeviceDllTag":
            raise CodecError("expected top-level MFC CDeviceDllTag")
        name, driver_name = cursor.read_mfc_string(), cursor.read_mfc_string()
        device_fields, ui_path = cursor.read(20), cursor.read_mfc_string()
        if ui_path.value.replace("\\", "/").rsplit("/", 1)[-1].casefold() != S7PLUS_MODULE:
            raise CodecError(f"unexpected driver path {ui_path.value!r}")
        interval, flags, reserved, parameter = struct.unpack("<IIBI", cursor.read(13))
        status = DeviceChannel.parse(cursor)
        channels = tuple(DeviceChannel.parse(cursor) for _ in range(read_count(cursor, 30)))
        driver = DriverPayload.parse(cursor.read(cursor.u32()))
        trailer = cursor.u16()
        return cls(schema, name, driver_name, device_fields, ui_path, interval, flags, reserved,
                   parameter, status, channels, driver, trailer)

    def encode(self) -> bytes:
        class_name = b"CDeviceDllTag"
        payload = self.driver.encode()
        return b"".join((
            struct.pack("<HHH", 0xFFFF, self.schema, len(class_name)),
            class_name, self.name.encode(), self.driver_name.encode(), self.device_fields,
            self.ui_path.encode(),
            struct.pack("<IIBI", self.poll_interval_ms, self.flags, self.reserved, self.device_parameter),
            self.status.encode(), struct.pack("<I", len(self.channels)),
            *(channel.encode() for channel in self.channels),
            struct.pack("<I", len(payload)), payload, struct.pack("<H", self.trailer),
        ))


@dataclass
class WndDeviceArchive:
    version: int
    flag: int
    marker: bytes
    document: MfcString
    device: S7PlusDevice | None
    original_blob: bytes = field(repr=False, default=b"")
    original_plain: bytes = field(repr=False, default=b"")

    @classmethod
    def parse(cls, data: bytes) -> WndDeviceArchive:
        plain = envelope.unpack_if_wrapped(data)
        cursor = BinaryCursor(plain)
        version, flag, marker, document = (
            cursor.u32(), cursor.u8(), cursor.read(8), cursor.read_mfc_string()
        )
        if version != 4 or marker != struct.pack("<d", 12345.6) or (
            document.value != "MCGS-SET DOCUMENT;VERSION 01.00"
        ):
            raise CodecError("unsupported WndDevice document")
        count = cursor.u16()
        if count > 1:
            raise CodecError(f"unsupported device count: {count}")
        device = S7PlusDevice.parse(cursor) if count == 1 else None
        finish(cursor, "WndDevice")
        return cls(version, flag, marker, document, device, data, plain)

    def encode_plain(self) -> bytes:
        prefix = struct.pack("<IB", self.version, self.flag) + self.marker + self.document.encode()
        if self.device is None:
            return prefix + struct.pack("<H", 0)
        return prefix + struct.pack("<H", 1) + self.device.encode()

    def encode(self) -> bytes:
        plain = self.encode_plain()
        if plain == self.original_plain:
            return self.original_blob
        return envelope.pack_like(self.original_blob, plain)

    def statistics(self) -> dict:
        if self.device is None:
            return {"devices": 0, "channels": 0}
        driver = self.device.driver
        tree = driver.tree
        type_counts = Counter(typ.kind for typ in tree.types)
        leaves = Counter("placeholder" if typ is None else "scalar" for _, typ, _ in tree.iter_members())
        return {
            "devices": 1, "channels": len(self.device.channels),
            "private_map_entries": len(driver.private_map),
            "private_channel_bytes": len(encode_tag_map(driver.private_map)),
            "cache_bytes": len(driver.cache),
            "symbol_projects": [item.name for item in driver.project_list],
            "type_counts": {str(key): value for key, value in sorted(type_counts.items())},
            "tree_leaves": dict(leaves),
        }


@dataclass(frozen=True)
class S7PlusChannel:
    """Channel facts returned by the isolated, build-checked G2 UI probe."""
    path: str
    hmi_name: str
    kind: int
    access: int
    is_array_element: bool
    comment: str = ""


@dataclass(frozen=True)
class S7PlusSelection:
    cache: bytes
    tree: SymbolTree
    channels: tuple[S7PlusChannel, ...]
    provenance: dict = field(default_factory=dict)


def is_s7plus_archive(raw: bytes) -> bool:
    """Find archives for audit routing. parse() still checks the object and layout."""
    plain = envelope.unpack_if_wrapped(raw).lower()
    return S7PLUS_MODULE.encode("utf-16-le") in plain or S7PLUS_MODULE.encode("ascii") in plain


def checked_archive(raw: bytes, *, project_family: str = "Stu"):
    if project_family == "Pro":
        from pro_device_archive import ProWndDeviceArchive
        return ProWndDeviceArchive.parse(raw)
    if project_family != "Stu":
        raise CodecError(f"Unrecognized project family: {project_family!r}")
    try:
        archive = WndDeviceArchive.parse(raw)
        if archive.encode_plain() != archive.original_plain or archive.encode() != raw:
            raise CodecError("S7Plus WndDevice byte roundtrip failed")
    except (UnicodeError, struct.error, zlib.error) as error:
        raise CodecError(f"invalid S7Plus WndDevice encoding: {error}") from error
    return archive


def checked_objdata(raw: bytes, *, project_family: str = "Stu"):
    if project_family == "Pro":
        from pro_s7plus_objdata import checked_objdata as checked_pro
        return checked_pro(raw)
    if project_family != "Stu":
        raise CodecError(f"Unrecognized project family: {project_family!r}")
    version, objects = parse_objdata_blob(raw)
    validate_objects(objects)
    if serialize_objdata_blob(raw, version, objects) != raw:
        raise CodecError("System/ObjData byte roundtrip failed")
    return version, objects


def _unique_channels(device: S7PlusDevice) -> dict[str, DeviceChannel]:
    paths = {}
    indices = set()
    for record in device.channels:
        path = record.plc_tag.value
        if not path or path in paths or record.ch_index < 0 or record.ch_index in indices:
            raise CodecError(f"duplicate or invalid existing S7Plus channel/index: {path!r}")
        paths[path] = record
        indices.add(record.ch_index)
    return paths


def _audit_bindings(device: S7PlusDevice, objects) -> int:
    _, names = validate_objects(objects)
    matched = 0
    for channel in device.channels:
        alias = channel.hmi_name.value
        if not alias:
            continue
        target = names.get(alias.casefold())
        if target is None or target.kind != channel.obj_kind:
            raise CodecError(f"existing S7Plus channel binding {alias!r} missing or has a different kind")
        if channel.bound_flag and channel.obj_id != target.id:
            raise CodecError(f"existing S7Plus channel binding {alias!r} has a different object ID")
        matched += 1
    return matched


def audit_s7plus_archive(wd_raw: bytes, od_raw: bytes | None = None, *, project_family: str = "Stu") -> dict:
    archive = checked_archive(wd_raw, project_family=project_family)
    if project_family == "Pro":
        return archive.s7plus_audit(od_raw)
    device = archive.device
    if device is None:
        raise CodecError("selected WndDevice row contains no S7Plus device")
    _unique_channels(device)
    _, objects = checked_objdata(od_raw) if od_raw is not None else (None, None)
    result = archive.statistics()
    result.update({
        "device_name": device.name.value,
        "driver_name": device.driver_name.value,
        "ui_path": device.ui_path.value,
        "archive_variant": "stu-mcgszipe-s7plus" if wd_raw.startswith(envelope.MARKER) else "stu-plain-s7plus",
        "roundtrip_ok": True,
        "roundtrip_exact": True,
        "roundtrip_equal": True,
        "channel_count": len(device.channels),
        "bound_objects_checked": _audit_bindings(device, objects) if objects is not None else None,
    })
    return result


# Use a stable application budget, rather than claiming the editor's scalar-name limit.
HMI_NAME_BYTES = 62
_KEYWORDS = frozenset(
    "if then else elseif endif for to step next while wend endwhile do loop true false and or not xor "
    "select case endselect sub endsub function endfunction return mod dim const break continue end".split()
)


def _han(char: str) -> bool:
    value = ord(char)
    return (
        0x3400 <= value <= 0x4DBF or 0x4E00 <= value <= 0x9FFF
        or 0xF900 <= value <= 0xFAFF or 0x20000 <= value <= 0x2FA1F
        or 0x30000 <= value <= 0x323AF
    )


def _legal_char(char: str) -> bool:
    return char == "_" or _han(char) or (char.isascii() and char.isalnum())


def _trim_utf16(text: str, budget: int) -> str:
    return text.encode("utf-16-le")[:budget].decode("utf-16-le", errors="ignore")


_PRO_KEYWORDS = _KEYWORDS | frozenset("exit byte integer single float string".split())


def allocate_hmi_name(preferred: str, identity: str, reserved: set[str], *, project_family="Stu") -> str:
    if project_family not in ("Stu", "Pro"):
        raise CodecError(f"Unknown alias family {project_family!r}")
    pro = project_family == "Pro"
    stem = "".join(char if _legal_char(char) else "_" for char in preferred)
    if not stem.strip("_"):
        stem = "PLC_Tag"
    elif (stem[0].isdigit() or (pro and stem.startswith("_"))
          or stem.casefold() in (_PRO_KEYWORDS if pro else _KEYWORDS)):
        stem = f"PLC_{stem}"
    if len(stem.encode("utf-16-le")) <= HMI_NAME_BYTES and stem.casefold() not in reserved:
        reserved.add(stem.casefold())
        return stem
    for attempt in range(256):
        chip = sha256(f"{identity}\0{attempt}".encode("utf-8")).hexdigest()[:10]
        tail = f"_{chip}"
        name = _trim_utf16(stem, HMI_NAME_BYTES - len(tail) * 2) + tail
        if name.casefold() not in reserved:
            reserved.add(name.casefold())
            return name
    raise CodecError(f"could not allocate a unique HMI name for {identity!r}")


_INDEX = re.compile(r"\[(-?\d+(?:\s*,\s*-?\d+)*)\]")


def _symbol_parts(parts, *, native: bool) -> tuple:
    result = []
    for part in parts:
        if isinstance(part, (tuple, list)):
            if not part or any(type(index) is not int for index in part):
                raise CodecError("invalid manifest array indices")
            result.extend(part)
            continue
        if type(part) is int:
            result.append(part)
            continue
        if not isinstance(part, str) or not part:
            raise CodecError("invalid manifest symbol segment")
        if not native:
            result.append(part)
            continue
        # A quoted identifier may legally contain literal brackets.
        if part.startswith('"'):
            end = part.rfind('"')
            if end > 0:
                result.append(part[1:end].replace('""', '"'))
                rest = part[end + 1:]
                if rest and not re.fullmatch(r"(?:\[-?\d+(?:\s*,\s*-?\d+)*\])+", rest):
                    raise CodecError(f"invalid native symbol suffix {rest!r}")
                for match in _INDEX.finditer(rest):
                    result.extend(int(index) for index in match.group(1).split(","))
                continue
        matches = list(_INDEX.finditer(part))
        start = matches[0].start() if matches else len(part)
        if matches and "".join(match.group(0) for match in matches) != part[start:]:
            # Brackets in the middle of a genuine symbol are part of the identifier.
            start = len(part)
            matches = []
        if start:
            result.append(part[:start])
        for match in matches:
            result.extend(int(index) for index in match.group(1).split(","))
    return tuple(result)


def _index_manifest(manifest: dict | None) -> tuple[dict, dict]:
    tables = {}
    blocks = {}
    if manifest is None:
        return tables, blocks
    if manifest.get("schema") != "mcgs-plc-tags/v1" or manifest.get("driver_family") != "siemens-s7plus":
        raise CodecError("unsupported or wrong-driver PLC tag manifest")
    for row in manifest["tags"]:
        scope = row.get("container_kind")
        parts = _symbol_parts(row.get("symbol_parts", ()), native=False)
        if not parts:
            raise CodecError("PLC tag manifest row has no exact symbol parts")
        if scope == "plc_tag_table":
            table = row.get("gvl")
            key = (*_symbol_parts([table], native=False), *parts) if table else None
            index = tables
        elif scope in ("global_db", "instance_db"):
            key = parts
            index = blocks
        else:
            continue
        if key is not None:
            index.setdefault(key, []).append(row)
    return tables, blocks


def _match_manifest(parts, tables: dict, blocks: dict):
    group, *rest = parts[1:]
    if group not in ("Tags", "Blocks"):
        return []
    index = tables if group == "Tags" else blocks
    # Folder names are not PLC symbol components. Resolve only a unique suffix
    # that starts with the exact manifest table or DB identifier.
    found = []
    for start in range(len(rest) - 1):
        found.extend(index.get(_symbol_parts(rest[start:], native=True), []))
    return found


def _protected(archive: WndDeviceArchive) -> tuple:
    device = archive.device
    if device is None:
        raise CodecError("selected WndDevice row contains no S7Plus device")
    driver = device.driver
    return (
        archive.version, archive.flag, archive.marker, archive.document.encode(),
        device.schema, device.name.encode(), device.driver_name.encode(), device.device_fields,
        device.ui_path.encode(), device.poll_interval_ms, device.flags, device.reserved,
        device.device_parameter, device.status.encode(), device.trailer,
        driver.outer.magic, driver.outer.reserved, driver.inner.magic, driver.inner.reserved,
        tuple((entry.entry_id, entry.payload) for entry in driver.outer.entries if entry.entry_id not in (5, 65535)),
        tuple((entry.entry_id, entry.payload) for entry in driver.inner.entries if entry.entry_id != 3),
    )


def _channel_filter(channel: S7PlusChannel, prefixes: list[str], globs: list[str], regexes: list) -> bool:
    alternatives = (channel.path, channel.hmi_name)
    return (
        (not prefixes or any(name.startswith(prefix) for name in alternatives for prefix in prefixes))
        and (not globs or any(fnmatchcase(name, glob) for name in alternatives for glob in globs))
        and (not regexes or any(regex.search(name) for name in alternatives for regex in regexes))
    )


def _select_channels(selection, trees, manifest, include_udts, explicit_tags, prefixes, globs, regexes,
                     direction_policy):
    available, placeholders = trees
    tables, blocks = _index_manifest(manifest)
    catalog = {}
    for row in selection.channels:
        if row.path in catalog or row.path not in available:
            raise CodecError(f"native DTO has a duplicate or unknown scalar path: {row.path!r}")
        if type(row.kind) is not int or row.kind not in (1, 2, 3):
            raise CodecError(f"native DTO has an invalid HMI kind for {row.path!r}")
        if type(row.access) is not int or row.access not in (0, 1, 2) or type(row.is_array_element) is not bool:
            raise CodecError(f"native DTO has invalid direction or array data for {row.path!r}")
        catalog[row.path] = row

    exact_requests = set()
    if explicit_tags is not None:
        if not explicit_tags:
            raise CodecError("explicit S7Plus selection is empty")
        for value in explicit_tags:
            if not isinstance(value, str) or not value or value in exact_requests:
                raise CodecError(f"invalid or duplicate explicit S7Plus path: {value!r}")
            exact_requests.add(value)
    omitted = set(available) - set(catalog)
    if omitted:
        raise CodecError(f"original G2 DTO evidence is incomplete for {len(omitted)} tree paths")

    selected = []
    excluded = {}
    inconclusive = Counter()
    io = {}
    groups = Counter(parts[1] for parts in available.values())
    filters = [re.compile(pattern) for pattern in regexes]
    for path, row in catalog.items():
        parts = available[path]
        group = parts[1]
        if not (group in ("Tags", "Blocks") or group == "UDTs" and include_udts):
            excluded[path] = "udt_definition" if group == "UDTs" else "unrecognized_symbol_group"
            continue
        if explicit_tags is not None and path not in exact_requests or not _channel_filter(row, prefixes, globs, filters):
            excluded[path] = "filter_not_selected"
            continue
        if row.access == 1:
            excluded[path] = "native_write_only"
            continue
        try:
            source_size = len(path.encode("cp936"))
        except UnicodeEncodeError:
            excluded[path] = "unsupported_driver_path_encoding"
            continue
        if source_size > 256:
            excluded[path] = "driver_path_exceeds_256_bytes"
            continue
        matching = _match_manifest(parts, tables, blocks)
        permissions = [record.get("external_flags") or {} for record in matching]
        if any(
            flags.get("ExternalAccessible") is False or flags.get("ExternalVisible") is False
            for flags in permissions
        ):
            excluded[path] = "manifest_access_denied"
            continue
        if len(matching) > 1:
            inconclusive["ambiguous_manifest_matches"] += 1
        elif len(matching) == 1:
            record = matching[0]
            if record.get("mcgs_kind") in (1, 2, 3) and record["mcgs_kind"] != row.kind:
                excluded[path] = "manifest_kind_conflict"
                continue
            inconclusive["manifest_matches"] += 1
            address = record.get("logical_address")
            if group == "Tags" and row.kind == 1 and isinstance(address, str) and re.fullmatch(r"%[IQ]\d+\.[0-7]", address, re.I):
                io[path] = address
        else:
            inconclusive["without_manifest_match"] += 1
        # Native DTO direction matches G2 cold open. The TIA policy further
        # narrows writes independently of the accessibility checks above.
        access = row.access if direction_policy == "native" else 0
        if direction_policy == "tia" and len(matching) == 1:
            source = matching[0]
            flags = permissions[0]
            address = source.get("logical_address")
            is_input = source.get("is_input") is True or (
                isinstance(address, str) and address.upper().startswith(("%I", "%E"))
            )
            if flags.get("ExternalAccessible") is True and flags.get("ExternalWritable") is True and not is_input:
                access = row.access
        selected.append((row, group, access))

    if explicit_tags is not None:
        missing = exact_requests - {row.path for row, _, _ in selected}
        if missing:
            detail = {path: excluded.get(path, "placeholder" if path in placeholders else "not_found") for path in sorted(missing)}
            raise CodecError(f"explicit S7Plus paths unavailable: {detail}")
    if not selected:
        raise CodecError("S7Plus selection contains no eligible data channels")
    return selected, excluded, inconclusive, io, groups


def _tree_paths(tree: SymbolTree) -> tuple[dict, set]:
    available = {}
    placeholders = set()
    for parts, typ, _ in tree.iter_members():
        if len(parts) < 2:
            raise CodecError("unrecognized S7Plus root/group path")
        path = ".".join(parts)
        if path in available or path in placeholders:
            raise CodecError(f"duplicate tree path: {path!r}")
        if typ is None:
            placeholders.add(path)
        else:
            available[path] = parts
    return available, placeholders


def _attest_cpu(tree: SymbolTree, manifest: dict | None, existing: S7PlusDevice) -> None:
    roots = tree.by_name()[tree.root].members
    selected = [member.type_name for member in roots]
    if len(selected) != 1 or [project.name for project in existing.driver.project_list] != selected:
        raise CodecError("current S7Plus adapter requires one target PLC with a stable project-list identity")
    if manifest is not None:
        plc = manifest.get("plc") or {}
        names = {plc.get(key) for key in ("device_name", "app_name", "name", "software_name")}
        names.discard(None)
        if names and selected[0] not in names:
            raise CodecError(f"manifest PLC identity {sorted(names)!r} differs from native PLC {selected[0]!r}")


def plan_s7plus_sync(
    *, wd_raw: bytes, od_raw: bytes, selection: S7PlusSelection,
    manifest: dict | None = None, include_udts: bool = False,
    explicit_tags: list[str] | None = None, prefixes: list[str] | None = None,
    globs: list[str] | None = None, regexes: list[str] | None = None, direction_policy: str = "tia",
    project_family: str = "Stu",
) -> dict:
    """Build a reversible, additive WndDevice and System/ObjData update."""
    if direction_policy not in ("tia", "native"):
        raise CodecError(f"invalid S7Plus direction policy: {direction_policy!r}")
    before = checked_archive(wd_raw, project_family=project_family)
    if project_family == "Pro":
        return before.plan_sync(od_raw=od_raw, selection=selection, manifest=manifest,
                                include_udts=include_udts, explicit_tags=explicit_tags,
                                prefixes=prefixes, globs=globs, regexes=regexes,
                                direction_policy=direction_policy)
    original = before.device
    if original is None:
        raise CodecError("selected WndDevice row contains no S7Plus device")
    if not selection.cache.startswith(AGLINK_HEADER):
        raise CodecError("replacement is missing the AGLINK signature")
    version, old_objects = checked_objdata(od_raw)
    previous_channels = _unique_channels(original)
    _audit_bindings(original, old_objects)
    _attest_cpu(selection.tree, manifest, original)

    # Reparse independently rather than trusting constructed model objects.
    replacement_tree = SymbolTree.parse(selection.tree.encode())
    available, placeholders = _tree_paths(replacement_tree)
    selected, excluded, inconclusive, io, groups = _select_channels(
        selection, (available, placeholders), manifest, include_udts, explicit_tags,
        prefixes or [], globs or [], regexes or [], direction_policy,
    )
    channel_facts = {channel.path: channel for channel in selection.channels}
    for path, channel in previous_channels.items():
        native = channel_facts.get(path)
        if native is None or native.kind != channel.obj_kind:
            raise CodecError(f"replacement S7Plus cache would break existing channel {path!r}")
        if path in excluded and excluded[path] == "manifest_access_denied":
            raise CodecError(f"replacement S7Plus manifest denies existing channel {path!r}; edit authorization required")

    proposed = checked_archive(wd_raw)
    device = proposed.device
    protected = _protected(proposed)
    names = {obj.name.value.casefold() for obj in old_objects}
    names.update(ch.hmi_name.value.casefold() for ch in device.channels if ch.hmi_name.value)
    next_index = max((channel.ch_index for channel in device.channels), default=-1) + 1
    next_id = max((record.id for record in old_objects), default=-1) + 1
    new_channels = []
    new_objects = []
    added_groups = Counter()
    added_directions = Counter()
    added = []
    for row, group, access in selected:
        if row.path in previous_channels:
            continue
        if next_index > 0x7FFFFFFF or next_id > 0xFFFFFFFF:
            raise CodecError("S7Plus channel index or ObjData ID cannot fit the host archive field")
        name = allocate_hmi_name(row.hmi_name or row.path, row.path, names)
        channel = native_import_record(
            plc_tag=row.path, hmi_name=name, kind=row.kind, index=next_index,
            access=access, is_array_element=row.is_array_element, comment=row.comment,
        )
        record = make_device_objdata_record(name=name, kind=row.kind, obj_id=next_id)
        if record.suffix[4] != 1:
            raise CodecError("new S7Plus object lost its device-associated flag")
        new_channels.append(channel)
        new_objects.append(record)
        added_groups[group] += 1
        added_directions[access] += 1
        added.append({
            "path": row.path, "plc_tag": row.path, "hmi_name": name, "objdata_id": next_id,
            "name": name, "id": next_id, "kind": row.kind, "access": channel.rw_dir,
            "native_access": row.access, "ch_index": next_index, "group": group,
        })
        next_index += 1
        next_id += 1

    device.channels = (*device.channels, *new_channels)
    device.driver.cache = selection.cache
    device.driver.tree = replacement_tree
    new_wd_raw = proposed.encode()
    new_od_raw = serialize_objdata_blob(od_raw, version, [*old_objects, *new_objects])
    after = checked_archive(new_wd_raw)
    after_version, after_objects = checked_objdata(new_od_raw)
    _audit_bindings(after.device, after_objects)
    after_stats = after.statistics()
    if _protected(after) != protected:
        raise CodecError("S7Plus non-target device/network/archive metadata changed")
    channel_prefix = after.device.channels[:len(original.channels)]
    if [item.encode() for item in channel_prefix] != [item.encode() for item in original.channels]:
        raise CodecError("existing S7Plus channels or bindings changed")
    if [item.encode() for item in after_objects[:len(old_objects)]] != [item.encode() for item in old_objects]:
        raise CodecError("existing ObjData records changed")
    for report, channel, record in zip(added, after.device.channels[len(original.channels):], after_objects[len(old_objects):], strict=True):
        if (channel.plc_tag.value != report["path"] or channel.hmi_name.value != record.name.value
                or channel.obj_kind != record.kind or channel.rw_dir != report['access']
                or channel.obj_id or channel.bound_flag
                or record.id != report["id"] or record.suffix[4] != 1):
            raise CodecError(f"S7Plus new channel/object readback differs: {report['path']!r}")

    after.device.channels = channel_prefix
    after.device.driver.cache = original.driver.cache
    after.device.driver.tree = original.driver.tree
    inverse_plain = after.encode_plain()
    inverse_od = serialize_objdata_blob(od_raw, after_version, after_objects[:len(old_objects)])
    if inverse_plain != before.original_plain or envelope.pack_like(wd_raw, inverse_plain) != wd_raw or inverse_od != od_raw:
        raise CodecError("S7Plus byte-exact inverse reconstruction failed")
    return {
        "changed": new_wd_raw != wd_raw or new_od_raw != od_raw,
        "new_wd_raw": new_wd_raw,
        "new_od_raw": new_od_raw,
        "driver_name": device.driver_name.value,
        "device_name": device.name.value,
        "bind_mode": "native-import",
        "before_stats": before.statistics(),
        "after_stats": after_stats,
        "before_obj_count": len(old_objects),
        "after_obj_count": len(after_objects),
        "added_channel_count": len(new_channels),
        "allocated_object_count": len(new_objects),
        "skipped_existing_count": sum(row.path in previous_channels for row, _, _ in selected),
        "allocated_objects": added,
        "allocated_objects_sample": added[:20],
        "eligible_catalog_by_group": dict(groups),
        "added_channels_by_group": dict(added_groups),
        "added_channels_by_rw_dir": dict(added_directions),
        "selected_channels_by_group": dict(Counter(group for _, group, _ in selected)),
        "skipped_udts": sum(reason == "udt_definition" for reason in excluded.values()),
        "placeholder_count": len(placeholders),
        "excluded_by_reason": dict(Counter(excluded.values())),
        "excluded_paths": {path: reason for path, reason in excluded.items() if reason not in ("udt_definition", "filter_not_selected")},
        "manifest_coverage": dict(inconclusive),
        "physical_io": io,
        "physical_io_count": len(io),
        "source_provenance": selection.provenance,
        "direction_policy": direction_policy,
        "new_channel_policy": ("native_dto_direction" if direction_policy == "native"
                               else "native_with_confirmed_tia_writes"),
        "proofs": {
            "before_roundtrip_exact": True,
            "after_roundtrip_exact": True,
            "inverse_exact": True,
            "tail_preserved": True,
            "protected_device_fields_exact": True,
            "existing_channel_and_objdata_records_exact": True,
        },
    }
