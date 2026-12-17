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
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from hashlib import sha256
from itertools import product

import mcgs_native_zip as envelope
from mcs_device_freetag import (
    BinaryCursor, CodecError, DeviceChannel, MfcString, TlvContainer, StuWindow, pack_utf8_len32,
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
        if tree.root not in table or table[tree.root].kind != 2:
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
        for parts, node, comment, _ in self._members(limit):
            yield parts, node, comment

    def bound_signatures(self, paths):
        """Keep native type boundaries and array axes even when printed paths coincide."""
        types = self.by_name()
        result = {}
        for parts, node, _, ancestors in self._members(1_000_000):
            path = ".".join(parts)
            if path not in paths or node is None:
                continue
            if path in result:
                raise CodecError(f"ambiguous existing S7Plus path: {path!r}")
            # The CPU name can change only under the separate root check.
            shape = tuple((name, types[name].kind, types[name].dimensions) for name in ancestors[2:])
            result[path] = (parts, shape, node.name, node.type_code, node.byte_size, node.access)
        return result

    def _members(self, limit):
        if not self.root and not self.types:
            return
        table = self.by_name()
        visited_rows = 0

        def walk(name, path, ancestors, comment):
            nonlocal visited_rows
            visited_rows += 1
            if visited_rows > limit or name in ancestors:
                raise CodecError(f"cyclic or oversized tree at {path!r}")
            if not name:
                yield path, None, comment, ancestors
                return
            node = table[name]
            if node.kind == 0:
                yield path, node, comment, ancestors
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
        check_tlv_ids(outer, (1, 5, 10, 65535))
        inner = TlvContainer.parse(outer.get(65535).payload)
        check_tlv_ids(inner, (3, 5, 6, 7))
        settings = DriverSettings.parse(outer.get(1).payload)
        cache = outer.get(5).payload
        projects = decode_projects(outer.get(10).payload)
        tree = SymbolTree("", ())
        if cache.startswith(AGLINK_HEADER):
            tree = SymbolTree.parse(inner.get(3).payload)
        elif cache or any(p.name for p in projects) or inner.get(3).payload != tree.encode():
            raise CodecError("unrecognized AGLINK cache signature")
        private_map = parse_tag_map_tlv(
            inner.get(5).payload, inner.get(6).payload, inner.get(7).payload
        )
        if not cache and private_map:
            raise CodecError("Empty S7Plus payload has active private bindings")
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
    actual = Counter(entry.entry_id for entry in container.entries)
    if any(actual[key] != 1 for key in expected):
        raise CodecError(f"missing or duplicate required driver directory entries: {expected!r}")


def is_s7plus_ui(path):
    leaf = path.replace("\\", "/").rsplit("/", 1)[-1].casefold()
    return leaf.endswith(".ui") and re.search(r"s7[ _.-]*(?:plus|\+)", leaf) is not None


def plc_roots(tree):
    if tree.root == "" and not tree.types:
        return ()
    types = tree.by_name()
    roots = types[tree.root].members
    names, aliases = set(), set()
    for root in roots:
        cpu, alias = root.type_name, root.name
        if (not cpu.strip() or not alias.strip() or cpu not in types or types[cpu].kind != 2
                or any(ord(c) < 32 for c in cpu + alias) or cpu.casefold() in names
                or alias.casefold() in aliases):
            raise CodecError("Invalid or ambiguous S7Plus PLC root or alias")
        names.add(cpu.casefold())
        aliases.add(alias.casefold())
    return roots


def resolve_cpu_key(keys, cpu):
    """Resolve real software keys only. A display alias never identifies a CPU."""
    keys = list(keys)
    hits = keys
    if cpu:
        key = cpu.casefold()
        short = key.rsplit("/", 1)[-1]
        hits = [k for k in keys if k.casefold().rsplit("/", 1)[-1] == short]
        if "/" in key:
            exact = [k for k in hits if k.casefold() == key]
            if exact or any("/" in k for k in hits):
                hits = exact
    if len(hits) != 1:
        raise CodecError(f"Select an unambiguous S7Plus PLC {cpu!r} from {keys!r}")
    return hits[0]


def select_root(tree, cpu=None):
    roots = plc_roots(tree)
    key = resolve_cpu_key((m.type_name for m in roots), cpu)
    return next(m for m in roots if m.type_name == key)


def manifest_cpu_selector(plc, requested=None):
    """Translate a station selector using the chosen PLC's software identity."""
    if not plc:
        return requested
    station = plc.get("device_name")
    names = [plc[k] for k in ("qualified_name", "plc_name", "software_name", "name", "cpu_name", "selector")
             if plc.get(k)]
    if not names and plc.get("app_name"):
        names.append(plc["app_name"])
    if not names or any(not isinstance(k, str) or not k.strip() for k in names):
        raise CodecError("Missing TIA manifest CPU identity")
    qualified = next((k for k in names if "/" in k), None)
    software = (qualified or names[0]).rsplit("/", 1)[-1]
    if qualified:
        owner = qualified.rsplit("/", 1)[0]
        if station and station.casefold() != owner.casefold():
            raise CodecError("TIA manifest CPU and station differ")
        station = owner
    elif station and station.casefold() != software.casefold():
        qualified = station + "/" + software
    aliases = {software.casefold(), (qualified or software).casefold()}
    if station:
        aliases.add(station.casefold())
    if any(k.casefold() not in aliases for k in names):
        raise CodecError("Inconsistent TIA manifest CPU identity")
    if requested and requested.casefold() not in aliases:
        if not qualified and "/" in requested and requested.rsplit("/", 1)[1].casefold() == software.casefold():
            return requested
        raise CodecError("TIA manifest CPU differs from native PLC")
    return qualified or software


def selection_cpu(selection, manifest=None, cpu=None, explicit_tags=None):
    tree = selection.tree
    plc = (manifest or {}).get("plc") or {}
    pinned = selection.provenance.get("native_plc")
    requested = manifest_cpu_selector(plc, cpu or pinned)
    # A single bare tree member could match two different station keys.
    # Compare the independent keys before either is reduced to that member.
    if pinned and "/" in pinned and requested and "/" in requested and pinned.casefold() != requested.casefold():
        raise CodecError("TIA manifest CPU differs from pinned native station")
    if not requested and explicit_tags:
        catalog = _tree_paths(tree)[0]
        candidates = [m for m in plc_roots(tree) if all(t in catalog and catalog[t][0] == m.name for t in explicit_tags)]
        if len(candidates) == 1:
            requested = candidates[0].type_name
    member = select_root(tree, requested)
    if pinned and select_root(tree, pinned).type_name != member.type_name:
        raise CodecError("TIA manifest CPU differs from native PLC")
    return member.type_name


@dataclass(frozen=True)
class _CpuRename:
    old_cpu: str
    new_cpu: str


def _cpu_shapes(tree):
    """Hash each rooted declaration graph, excluding display aliases and comments."""
    import json
    table, digests, visiting = tree.by_name(), {}, set()

    def node(name):
        if not name:
            return None
        if name in visiting or name not in table:
            raise CodecError("Invalid CPU rename type graph")
        if name not in digests:
            visiting.add(name)
            t = table[name]
            members = [(m.name, m.auxiliary, node(m.type_name)) for m in t.members]
            shape = (t.kind, t.type_code, t.name if t.kind == 0 else None, t.byte_size,
                     t.access, t.dimensions, node(t.element_type), members)
            digests[name] = sha256(json.dumps(shape, separators=(",", ":")).encode()).hexdigest()
            visiting.remove(name)
        return digests[name]

    return {m.type_name: node(m.type_name) for m in plc_roots(tree)}


def _cpu_witness(cache, name, shape):
    return sha256(sha256(cache).digest() + pack_utf8_len32(name) + bytes.fromhex(shape)).hexdigest()


def cpu_identity(cache, tree, cpu):
    """Approval token for one named CPU in one independently decoded cache."""
    return _cpu_witness(cache, cpu, _cpu_shapes(tree)[cpu])


def checked_cpu_rename(driver, cache, approval, tree=None):
    """Authorize a named pair only when the two independent snapshots corroborate it."""
    if approval is None:
        return None
    if (not isinstance(approval, dict) or tree is None or not all(
            isinstance(approval.get(key), str) and approval[key].strip()
            for key in ("old_cpu", "new_cpu", "old_identity", "new_identity"))
            or not driver.cache.startswith(AGLINK_HEADER) or not cache.startswith(AGLINK_HEADER)
            or cache == driver.cache
            or approval.get("old_cache_sha256") != sha256(driver.cache).hexdigest()
            or approval.get("new_cache_sha256") != sha256(cache).hexdigest()):
        raise CodecError("S7Plus CPU rename lacks matching cache evidence")
    old, new = approval["old_cpu"], approval["new_cpu"]
    prior, next_roots = _cpu_shapes(driver.tree), _cpu_shapes(tree)
    retained = {key.casefold() for key in prior}
    candidates = [key for key, shape in next_roots.items()
                  if key.casefold() not in retained and shape == prior.get(old)]
    if (old not in prior or candidates != [new]
            or old.casefold() in {key.casefold() for key in next_roots}
            or not driver.tree.by_name()[old].members
            or approval["old_identity"] != _cpu_witness(driver.cache, old, prior[old])
            or approval["new_identity"] != _cpu_witness(cache, new, next_roots[new])):
        raise CodecError("S7Plus CPU rename lacks unique matching root identity and structure")
    return _CpuRename(old, new)


def project_list_for(driver, tree, *, rename=None):
    """Preserve saved spelling, flags and order, including a valid blank singleton."""
    roots = plc_roots(tree)
    available = {r.type_name.casefold(): r for r in roots}
    old = driver.project_list
    if len(old) == len(roots) == 1 and not old[0].name and plc_roots(driver.tree):
        if plc_roots(driver.tree)[0].type_name.casefold() == roots[0].type_name.casefold():
            return old
    # An explicitly renamed CPU inherits the original TLV position and flag bits.
    prior = {m.type_name.casefold(): m.name for m in plc_roots(driver.tree)}
    aliases = {r.name: r.type_name for r in roots}
    for key in prior.keys() - available.keys():
        replacement = aliases.get(prior[key])
        if (not replacement or replacement.casefold() in prior or
                (not isinstance(rename, _CpuRename) or rename.old_cpu.casefold() != key
                 or rename.new_cpu != replacement)):
            raise CodecError("Missing or unauthorized S7Plus project root")
    result = []
    for p in old:
        if not p.name and len(old) == len(prior) == 1:
            # The blank singleton still owns its flag bits on expansion.
            p = SymbolProject(plc_roots(driver.tree)[0].type_name, p.flags)
        if p.name.casefold() in available:
            result.append(p)
        elif prior.get(p.name.casefold()) in aliases:
            result.append(SymbolProject(aliases[prior[p.name.casefold()]], p.flags))
        elif p.name or prior:
            raise CodecError("S7Plus project list contains an unmatched PLC root")
    retained = {p.name.casefold() for p in result}
    if len(retained) != len(result):
        raise CodecError("S7Plus project list contains duplicate PLC roots")
    result.extend(SymbolProject(r.type_name, 1) for key, r in available.items() if key not in retained)
    return tuple(result)


def apply_saved_aliases(driver, tree, cpu, *, allow_rename=False):
    """Use full-tree cache evidence: a replacement cannot silently drop another PLC."""
    prior = plc_roots(driver.tree)
    target = select_root(tree, cpu)
    incoming = {m.type_name.casefold(): m for m in plc_roots(tree)}
    missing = [m for m in prior if m.type_name.casefold() not in incoming]
    renamed = None
    if missing:
        # A CPU selector is never a migration grant, even for a singleton.
        approved = allow_rename == _CpuRename(missing[0].type_name, target.type_name)
        if len(missing) != 1 or not approved or any(
                m.type_name.casefold() == target.type_name.casefold() for m in prior):
            raise CodecError("S7Plus cache is missing an existing PLC root or authorized CPU rename")
        renamed = missing[0]
    elif isinstance(allow_rename, _CpuRename):
        raise CodecError("S7Plus CPU rename does not match the current roots")
    moves = {}
    for old in prior:
        new = target if old is renamed else incoming[old.type_name.casefold()]
        if new.name != old.name:
            moves[new.name + "."] = old.name + "."
            new.name = old.name
    plc_roots(tree)
    return moves


def root_catalog(tree, cpu):
    """Use the same exact root and full-tree collision checks in both probe and plan."""
    root = select_root(tree, cpu)
    paths, placeholders = _tree_paths(tree)
    available = {path: parts for path, parts in paths.items() if parts[0] == root.name}
    return available, placeholders, paths


def selected_catalog(selection, tree, cpu, moves):
    from pro_s7plus_payload import project_path
    available, placeholders, paths = root_catalog(tree, cpu)
    rows = []
    for row in selection.channels:
        path = project_path(row.path, moves)
        if path in available:
            rows.append(replace(row, path=path))
        elif path not in paths:
            raise CodecError(f"native DTO has an unknown scalar path: {path!r}")
    return replace(selection, tree=tree, channels=tuple(rows)), (available, placeholders)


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
        if not is_s7plus_ui(ui_path.value):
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
            struct.pack("<HHH", 0xFFFF, self.schema, len(class_name)) + class_name,
            self.name.encode(), self.driver_name.encode(), self.device_fields,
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
    spans: tuple = field(repr=False, default=())
    root_count: int = 0

    def select(self, name=None, *, selector=None):
        def matches(path, pos):
            if selector is None:
                return True
            if not isinstance(selector, (list, tuple)) or not selector:
                return False
            if all(type(i) is int for i in selector):
                return tuple(selector) == pos
            return (all(isinstance(part, str) and part for part in selector)
                    and tuple(part.casefold() for part in selector) == tuple(part.casefold() for part in path))

        candidates = [dev for _, _, path, pos, dev in self.spans if
                      (not name or name.casefold() in (path[-1].casefold(), "/".join(path).casefold()))
                      and matches(path, pos)]
        if len(candidates) != 1:
            raise CodecError("selected WndDevice row contains no S7Plus device" if not candidates
                             else "Select a unique S7Plus device by full path or sibling indices")
        self.device = candidates[0]
        return self

    def _identity(self):
        return next((path, pos) for _, _, path, pos, dev in self.spans if dev is self.device)


    @classmethod
    def parse(cls, data: bytes) -> WndDeviceArchive:
        window = StuWindow.parse(data)
        version, flag, magic, document, count = window.header
        spans = []
        for ordinal, leaf in enumerate(window.leaves):
            if leaf.kind != b"CDeviceDllTag" or not is_s7plus_ui(leaf.ui_path.value):
                continue
            driver = DriverPayload.parse(leaf.payload)
            if not driver.cache and leaf.channels:
                raise CodecError("Empty S7Plus payload has host channels")
            dev = S7PlusDevice(0, leaf.name, leaf.driver, leaf.fields, leaf.ui_path, *leaf.parameters,
                               leaf.status, tuple(leaf.channels), driver, int.from_bytes(leaf.trailer, "little"))
            spans.append((leaf.start, leaf.end, leaf.path, (ordinal,), dev))
        if count and not spans:
            raise CodecError("unexpected driver path: no S7Plus device in WndDevice")
        device = spans[0][-1] if len(spans) == 1 else None
        return cls(version, flag, struct.pack("<d", magic), document, device, data, window.plain, tuple(spans), count)

    def encode_plain(self) -> bytes:
        if self.spans:
            # Untouched siblings, parent arguments and class references remain byte-exact.
            parts, offset = [], 0
            for start, end, _, _, dev in self.spans:
                payload = dev.driver.encode()
                parts.extend((self.original_plain[offset:start], dev.status.encode(), struct.pack("<I", len(dev.channels))))
                parts.extend(ch.encode() for ch in dev.channels)
                parts.extend((struct.pack("<I", len(payload)), payload))
                offset = end
            return b"".join([*parts, self.original_plain[offset:]])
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
            "devices": self.root_count or 1, "channels": len(self.device.channels),
            "private_map_entries": len(driver.private_map),
            "private_channel_bytes": len(encode_tag_map(driver.private_map)),
            "cache_bytes": len(driver.cache),
            "symbol_projects": [item.name for item in driver.project_list],
            "type_counts": {str(key): value for key, value in sorted(type_counts.items())},
            "tree_leaves": dict(leaves),
        }


@dataclass(frozen=True)
class S7PlusChannel:
    """Channel facts returned by the isolated G2 UI probe."""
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
    return bool(re.search(rb"s7[ _.-]*(?:plus|\+)[^\\\\/\r\n]*?\.ui", plain.replace(b"\0", b"")))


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
    folded = set()
    for record in device.channels:
        path = record.plc_tag.value
        if not path or path.casefold() in folded or record.ch_index < 0 or record.ch_index in indices:
            raise CodecError(f"duplicate or invalid existing S7Plus channel/index: {path!r}")
        folded.add(path.casefold())
        paths[path] = record
        indices.add(record.ch_index)
    return paths


def _audit_bindings(device: S7PlusDevice, objects) -> int:
    _, names = validate_objects(objects)
    matched = 0
    for channel in device.channels:
        alias = channel.hmi_name.value
        if not alias:
            if (channel.obj_id, channel.bound_flag) not in ((0, 0), (0xffffffff, -1)):
                raise CodecError("S7Plus unnamed binding has an active object ID")
            continue
        target = names.get(alias.casefold())
        if target is None or target.kind != channel.obj_kind:
            raise CodecError(f"existing S7Plus channel binding {alias!r} missing or has a different kind")
        if (channel.obj_id, channel.bound_flag) not in ((0, 0), (target.id, -1)):
            raise CodecError(f"existing S7Plus channel binding {alias!r} has a different object ID")
        matched += 1
    return matched


def audit_s7plus_archive(wd_raw: bytes, od_raw: bytes | None = None, *, project_family: str = "Stu", selector=None) -> dict:
    archive = checked_archive(wd_raw, project_family=project_family)
    if project_family == "Pro":
        return archive.select(selector=selector).s7plus_audit(od_raw)
    device = archive.select(selector=selector).device
    if device is None:
        raise CodecError("selected WndDevice row contains no S7Plus device")
    _unique_channels(device)
    _, objects = checked_objdata(od_raw) if od_raw is not None else (None, None)
    result = archive.statistics()
    result.update({
        "device_name": device.name.value,
        "device_path": list(archive._identity()[0]), "device_indices": list(archive._identity()[1]),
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
HMI_NAME_BYTES = 512
_KEYWORDS = frozenset(
    "if then else elseif endif for to step next while wend endwhile do loop true false and or not xor "
    "select case endselect sub endsub function endfunction return mod dim const break continue end".split()
)


def _legal_char(char: str) -> bool:
    return char == "_" or char.isalnum()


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
    for attempt in range(len(reserved) + 1):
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
    spellings, containers, folder_keys = {}, {}, set()
    for row in manifest["tags"]:
        scope = str(row.get("container_kind", "")).casefold()
        parts = _symbol_parts(row.get("symbol_parts", ()), native=False)
        if not parts:
            raise CodecError("PLC tag manifest row has no exact symbol parts")
        if scope in ("plc_tag_table", "tag_table", "tagtable"):
            table = row.get("gvl")
            key = (*_symbol_parts([table], native=False), *parts) if table else None
            index = tables
        elif scope in ("global_db", "instance_db", "array_db"):
            if row.get("gvl") and row["gvl"] != parts[0]:
                raise CodecError("S7Plus DB identity differs from the manifest symbol")
            key = parts
            index = blocks
        else:
            continue
        if key is not None:
            # Only independently identified folders / software units may
            # precede a container. A structure member is never such evidence.
            folders = row.get("folder_path", ())
            unit = row.get("unit_name")
            if (not isinstance(folders, (list, tuple))
                    or any(not isinstance(p, str) or not p for p in folders)
                    or unit is not None and not isinstance(unit, str)):
                raise CodecError("invalid manifest folder or software unit")
            prefix = (*((unit,) if unit else ()), *folders)
            key = (*prefix, *key)
            folded = (index is blocks, *(p.casefold() if isinstance(p, str) else p for p in key))
            if spellings.setdefault(folded, key) != key:
                raise CodecError("ambiguous case-insensitive S7Plus manifest path")
            boundary = len(prefix) + 2
            identity = (key[:boundary - 1], scope, row.get("db_number"), unit)
            if containers.setdefault(folded[:boundary], identity) != identity:
                raise CodecError("ambiguous S7Plus PLC container identity")
            folder_keys.update(folded[:i] for i in range(2, boundary))
            index.setdefault(key, []).append(row)
    if not folder_keys.isdisjoint(containers):
        raise CodecError("S7Plus manifest identifies a container as a folder")
    return tables, blocks


def _match_manifest(parts, tables: dict, blocks: dict):
    group, *rest = parts[1:]
    if group.casefold() not in ("tags", "blocks"):
        return []
    index = tables if group.casefold() == "tags" else blocks
    return index.get(_symbol_parts(rest, native=True), [])


def _permissions(record):
    flags = dict(record.get("external_flags") or {})
    # A leaf-level True cannot override a denied or unknown ancestor.
    for key, chain in (record.get("external_flag_evidence") or {}).items():
        if not chain:
            continue
        values = [value for _, value in chain]
        if any(value is False for value in values):
            flags[key] = False
        elif flags.get(key) is True and not all(value is True for value in values):
            flags[key] = None
    return flags


def manifest_cache_bound(manifest, cache, provenance):
    """A matching path alone cannot transfer TIA permissions to a different cache."""
    if not cache or not cache.startswith(AGLINK_HEADER) or len(cache) == len(AGLINK_HEADER):
        raise CodecError("Missing replacement cache for S7Plus manifest")
    actual = sha256(cache).hexdigest()
    proof = manifest.get("provenance") or {}
    evidence = provenance or {}
    if evidence.get("cache_sha256", actual) != actual or proof.get("aglink_cache_sha256", actual) != actual:
        raise CodecError("S7Plus manifest and replacement cache hash differ")
    if "aglink_cache_sha256" in proof:
        return True
    if not (proof.get("snapshot_files_sha256") or proof.get("tia_snapshot_files_sha256")):
        return False
    # prepare_selection validated the receipt. Recheck its entire staged
    # snapshot and the selected bytes, including on replay of a projection.
    from native_tool import s7plus_snapshot_matches
    snapshot = evidence.get("staged_project_pre_post_sha256")
    if (snapshot and evidence.get("cache_sha256") == actual
            and all(re.fullmatch("[0-9a-f]{64}", evidence.get(key) or "")
                    for key in ("cache_receipt_sha256", "cache_source_sha256"))
            and s7plus_snapshot_matches(manifest, snapshot, source_sha256=evidence["cache_source_sha256"])):
        return True
    raise CodecError("S7Plus manifest needs a matching cache hash or verified snapshot")


def _tia_writable(record, flags):
    return (flags.get("ExternalAccessible") is True and flags.get("ExternalWritable") is True
            and flags.get("ExternalVisible") is not False and record.get("is_input") is not True
            and str(record.get("address_area") or "").upper() not in ("I", "E")
            and not any(re.fullmatch(r"%?[IE][XBWDL]?\d*(?:\.\d+)?(?::P)?", (record.get(k) or "").strip(), re.I)
                        for k in ("logical_address", "root_logical_address")))


def manifest_selection(records, available):
    """Join structured TIA records to complete native paths, never to scalar ordinals."""
    result = []
    index = _index_manifest({"schema": "mcgs-plc-tags/v1", "driver_family": "siemens-s7plus",
                             "tags": records})
    resolved = {}
    for path, parts in available.items():
        matches = _match_manifest(parts, *index)
        if len(matches) > 1:
            raise CodecError(f"Missing or ambiguous native S7Plus symbol for {path!r}")
        for item in matches:
            resolved.setdefault(id(item), []).append(path)
    seen = set()
    for item in records:
        flags = _permissions(item)
        if flags.get("ExternalAccessible") is False or flags.get("ExternalVisible") is False:
            continue
        matches = resolved.get(id(item), [])
        if len(matches) != 1 or matches[0] in seen:
            raise CodecError(f"Missing or ambiguous native S7Plus symbol for {item['symbol_parts']!r}")
        seen.add(matches[0])
        result.append((matches[0], item))
    return result


def _protected(archive: WndDeviceArchive) -> tuple:
    device = archive.device
    if device is None:
        raise CodecError("selected WndDevice row contains no S7Plus device")
    driver = device.driver
    start, end = next((a, b) for a, b, _, _, dev in archive.spans if dev is device)
    return (
        archive.original_plain[:start], archive.original_plain[end:],
        archive.version, archive.flag, archive.marker, archive.document.encode(),
        device.schema, device.name.encode(), device.driver_name.encode(), device.device_fields,
        device.ui_path.encode(), device.poll_interval_ms, device.flags, device.reserved,
        device.device_parameter, device.status.encode(), device.trailer,
        driver.outer.magic, driver.outer.reserved, driver.inner.magic, driver.inner.reserved,
        tuple((entry.entry_id, entry.payload) for entry in driver.outer.entries if entry.entry_id not in (5, 10, 65535)),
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
    bound = False
    if manifest is not None:
        from plc_export_tia_tags import require_writable_manifest
        require_writable_manifest(manifest)
        bound = manifest_cache_bound(manifest, selection.cache, selection.provenance)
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
        if group.casefold() == "udts" and not include_udts:
            excluded[path] = "udt_definition"
            continue
        if explicit_tags is not None and path not in exact_requests or not _channel_filter(row, prefixes, globs, filters):
            excluded[path] = "filter_not_selected"
            continue
        matching = _match_manifest(parts, tables, blocks)
        permissions = [_permissions(record) for record in matching]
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
            if group.casefold() == "tags" and row.kind == 1 and isinstance(address, str) and re.fullmatch(r"%[IQEA]X?\d+\.[0-7]", address, re.I):
                io[path] = address
        else:
            inconclusive["without_manifest_match"] += 1
        # Native direction can narrow a TIA grant, never override a missing one.
        # A standalone DTO import without a TIA manifest has only the DTO as authority.
        access = row.access
        if (manifest is not None or direction_policy == "tia") and not (
                bound and len(matching) == 1 and _tia_writable(matching[0], permissions[0])):
            if row.access == 1:
                excluded[path] = "manifest_access_denied"
                continue
            access = 0
        selected.append((row, group, access))

    if explicit_tags is not None:
        missing = exact_requests - {row.path for row, _, _ in selected}
        if missing:
            detail = {path: excluded.get(path, "placeholder" if path in placeholders else "not_found") for path in sorted(missing)}
            raise CodecError(f"explicit S7Plus paths unavailable: {detail}")
    return selected, excluded, inconclusive, io, groups


def _tree_paths(tree: SymbolTree) -> tuple[dict, set]:
    available = {}
    placeholders = set()
    for node in tree.types:
        if len({m.name.casefold() for m in node.members}) != len(node.members):
            raise CodecError(f"duplicate tree path or case collision in {node.name!r}")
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


def reusable_object(objects, name, kind, status):
    obj = objects.get(name.casefold())
    if obj is not None and (obj.kind != kind or name.startswith("$")
            or name.casefold() == status.hmi_name.value.casefold()):
        raise CodecError(f"Cannot reuse system, status or incompatible variable {name!r}")
    return obj


def plan_s7plus_sync(
    *, wd_raw: bytes, od_raw: bytes, selection: S7PlusSelection,
    manifest: dict | None = None, include_udts: bool = False,
    explicit_tags: list[str] | None = None, prefixes: list[str] | None = None,
    globs: list[str] | None = None, regexes: list[str] | None = None, direction_policy: str = "tia",
    project_family: str = "Stu", selector=None, cpu=None, reuse_existing_obj=False, var_prefix="",
    approved_cpu_rename=None, rebindings=None, renamed_od=None,
) -> dict:
    """Build a reversible, additive WndDevice and System/ObjData update."""
    if direction_policy not in ("tia", "native"):
        raise CodecError(f"invalid S7Plus direction policy: {direction_policy!r}")
    before = checked_archive(wd_raw, project_family=project_family)
    if project_family == "Pro":
        before.select(selector=selector)
        return before.plan_sync(od_raw=od_raw, selection=selection, manifest=manifest,
                                approved_cpu_rename=approved_cpu_rename,
                                include_udts=include_udts, explicit_tags=explicit_tags,
                                prefixes=prefixes, globs=globs, regexes=regexes,
                                direction_policy=direction_policy, cpu=cpu, reuse_existing_obj=reuse_existing_obj,
                                var_prefix=var_prefix, rebindings=rebindings, renamed_od=renamed_od)
    if rebindings or renamed_od is not None:
        raise CodecError("Stu ADD cannot rebind channels or replace existing ObjData")
    original = before.select(selector=selector).device
    if original is None:
        raise CodecError("selected WndDevice row contains no S7Plus device")
    if not selection.cache.startswith(AGLINK_HEADER):
        raise CodecError("replacement is missing the AGLINK signature")
    version, old_objects = checked_objdata(od_raw)
    previous_channels = _unique_channels(original)
    _audit_bindings(original, old_objects)
    requested = selection_cpu(selection, manifest, cpu, explicit_tags)

    # Reparse independently rather than trusting constructed model objects.
    replacement_tree = SymbolTree.parse(selection.tree.encode())
    rename = checked_cpu_rename(original.driver, selection.cache, approved_cpu_rename, replacement_tree)
    moves = apply_saved_aliases(original.driver, replacement_tree, requested, allow_rename=rename)
    selection, (available, placeholders) = selected_catalog(selection, replacement_tree, requested, moves)
    if explicit_tags is not None and moves:
        from pro_s7plus_payload import project_path
        explicit_tags = [project_path(p, moves) for p in explicit_tags]
    selected, excluded, inconclusive, io, groups = _select_channels(
        selection, (available, placeholders), manifest, include_udts, explicit_tags,
        prefixes or [], globs or [], regexes or [], direction_policy,
    )
    channel_facts = {channel.path: channel for channel in selection.channels}
    alias = select_root(replacement_tree, requested).name

    saved = original.driver.tree.bound_signatures(previous_channels) if previous_channels else {}
    updated = replacement_tree.bound_signatures(previous_channels) if previous_channels else {}
    retired = sorted(previous_channels.keys() - updated.keys())
    if retired:
        raise CodecError(f"Stu ADD cannot remove existing channels; retired_channels={retired!r}")
    # Explicit ADD filters must not hide revocations or an incompatible DTO.
    existing_exclusions = excluded
    if previous_channels and manifest:
        _, existing_exclusions, _, _, _ = _select_channels(
            selection, (available, placeholders), manifest, True, None, [], [], [], direction_policy,
        )
    for path, channel in previous_channels.items():
        if path not in saved:
            raise CodecError(f"existing S7Plus channel is absent from saved tree: {path!r}")
        if updated[path] != saved[path]:
            raise CodecError(f"replacement would invalidate an existing PLC binding: {path!r}")
        if saved[path][0][0] != alias:
            continue
        native = channel_facts.get(path)
        if (native is None or native.kind != channel.obj_kind
                or native.is_array_element != channel.is_array_elem
                or native.access not in (2, channel.rw_dir)):
            raise CodecError(f"replacement S7Plus cache would break existing channel {path!r}")
        if existing_exclusions.get(path) in ("manifest_access_denied", "manifest_kind_conflict"):
            raise CodecError(f"replacement S7Plus manifest denies existing channel {path!r}; edit authorization required")

    proposed = checked_archive(wd_raw).select(selector=selector)
    device = proposed.device
    protected = _protected(proposed)
    objects_by_name = {obj.name.value.casefold(): obj for obj in old_objects}
    names = set(objects_by_name)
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
        preferred = var_prefix + (row.hmi_name or row.path)
        prior = reusable_object(objects_by_name, preferred, row.kind, original.status) if reuse_existing_obj else None
        name = prior.name.value if prior else allocate_hmi_name(preferred, row.path, names)
        channel = native_import_record(
            plc_tag=row.path, hmi_name=name, kind=row.kind, index=next_index,
            access=access, is_array_element=row.is_array_element, comment=row.comment,
        )
        record = prior or make_device_objdata_record(name=name, kind=row.kind, obj_id=next_id)
        if not prior and record.suffix[4] != 1:
            raise CodecError("new S7Plus object lost its device-associated flag")
        new_channels.append(channel)
        if not prior:
            new_objects.append(record)
            objects_by_name[name.casefold()] = record
        added_groups[group] += 1
        added_directions[access] += 1
        added.append({
            "path": row.path, "plc_tag": row.path, "hmi_name": name, "objdata_id": record.id,
            "name": name, "id": record.id, "reused": bool(prior), "kind": row.kind, "access": channel.rw_dir,
            "native_access": row.access, "ch_index": next_index, "group": group,
        })
        next_index += 1
        next_id += int(prior is None)

    kept = original.channels
    device.channels = (*kept, *new_channels)
    device.driver.project_list = project_list_for(original.driver, replacement_tree, rename=rename)
    device.driver.cache = selection.cache
    device.driver.tree = replacement_tree
    new_wd_raw = proposed.encode()
    new_od_raw = serialize_objdata_blob(od_raw, version, [*old_objects, *new_objects])
    after = checked_archive(new_wd_raw).select(selector=selector)
    after_version, after_objects = checked_objdata(new_od_raw)
    _unique_channels(after.device)
    _audit_bindings(after.device, after_objects)
    after_stats = after.statistics()
    if _protected(after) != protected or before._identity() != after._identity():
        raise CodecError("S7Plus non-target device/network/archive metadata changed")
    if (after.device.driver.project_list != device.driver.project_list
            or after.device.driver.cache != selection.cache
            or after.device.driver.tree.encode() != replacement_tree.encode()):
        raise CodecError("S7Plus project list, cache or tree changed during reassembly")
    channel_prefix = after.device.channels[:len(kept)]
    if [item.encode() for item in channel_prefix] != [item.encode() for item in kept]:
        raise CodecError("existing S7Plus channels or bindings changed")
    if (after_version != version or len(after_objects) != len(old_objects) + len(new_objects)
            or [item.encode() for item in after_objects[:len(old_objects)]] != [item.encode() for item in old_objects]):
        raise CodecError("existing ObjData records changed")
    records = {item.id: item for item in after_objects}
    for report, channel in zip(added, after.device.channels[len(kept):], strict=True):
        record = records[report["id"]]
        if (channel.plc_tag.value != report["path"] or channel.hmi_name.value != record.name.value
                or channel.ch_index != report["ch_index"] or record.name.value != report["name"]
                or channel.obj_kind != record.kind or record.kind != report["kind"] or channel.rw_dir != report['access']
                or channel.obj_id or channel.bound_flag
                or record.id != report["id"] or (not report["reused"] and record.suffix[4] != 1)):
            raise CodecError(f"S7Plus new channel/object readback differs: {report['path']!r}")

    after.device.channels = original.channels
    after.device.driver.project_list = original.driver.project_list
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
        "device_path": list(before._identity()[0]), "ui_path": device.ui_path.value,
        "device_name": device.name.value, "device_indices": list(before._identity()[1]),
        "bind_mode": "native-import",
        "before_stats": before.statistics(),
        "after_stats": after_stats,
        "before_obj_count": len(old_objects),
        "after_obj_count": len(after_objects),
        "added_channel_count": len(new_channels), "retired_channels": retired,
        "reused_object_count": len(added) - len(new_objects),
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
