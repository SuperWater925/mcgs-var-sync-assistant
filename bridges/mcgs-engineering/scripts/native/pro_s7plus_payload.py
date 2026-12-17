"""Pro G2 private CDevDll data: framed directory, DFS index and symbol tree."""

from __future__ import annotations

from dataclasses import dataclass
import re
import struct

from mcs_device_freetag import CodecError, TlvContainer
from mcs_device_s7plus import (
    AGLINK_HEADER, DriverSettings, SymbolProject, SymbolTree,
    check_tlv_ids, decode_projects, encode_projects, plc_roots, select_root, apply_saved_aliases,
)


_OUTER_IDS = (1, 5, 10, 65534, 65535)
_INNER_IDS = (3,)


def _read_indices(raw: bytes) -> tuple[int, ...]:
    if len(raw) < 8:
        raise CodecError("Truncated Pro G2 selection header")
    count, width = struct.unpack_from("<2I", raw)
    if width != 4 or len(raw) != 8 + 4 * count:
        raise CodecError("Invalid Pro G2 selection width or count")
    return struct.unpack_from(f"<{count}I", raw, 8)


@dataclass
class ProDriverPayload:
    outer: TlvContainer
    inner: TlvContainer
    configuration: DriverSettings
    project_list: tuple[SymbolProject, ...]
    cache: bytes
    tree: SymbolTree
    indices: tuple[int, ...]
    selected_cpu: str | None = None

    @classmethod
    def parse(cls, data: bytes) -> ProDriverPayload:
        if len(data) < 20:
            raise CodecError("Truncated Pro G2 private data")
        size = len(data) - 20
        if struct.unpack_from("<4I", data) != (size, 2, size, 0) or data[-4:] != bytes(4):
            raise CodecError("Pro G2 framing, duplicate length or trailer mismatch")
        outer = TlvContainer.parse(data[16:-4])
        check_tlv_ids(outer, _OUTER_IDS)
        inner = TlvContainer.parse(outer.get(65535).payload)
        check_tlv_ids(inner, _INNER_IDS)
        result = cls(
            outer, inner, DriverSettings.parse(outer.get(1).payload),
            decode_projects(outer.get(10).payload), outer.get(5).payload,
            SymbolTree.parse(inner.get(3).payload), _read_indices(outer.get(65534).payload),
        )
        if result.encode() != data:
            raise CodecError("Pro G2 private data failed byte-exact roundtrip")
        return result

    def _validate_projects(self):
        roots = plc_roots(self.tree)
        declared = {p.name.casefold() for p in self.project_list}
        if len(roots) == len(self.project_list) == 1 and declared == {""}:
            if self.project_list[0].flags == 1 and self.cache.startswith(AGLINK_HEADER) and len(self.cache) > len(AGLINK_HEADER):
                return
        if (len(self.project_list) != len(roots)
                or declared != {r.type_name.casefold() for r in roots}):
            raise CodecError("Pro G2 project list differs from the type tree")

    def select_cpu(self, cpu=None):
        """Bind a logical target without changing any serialized root or scalar index."""
        self._validate_projects()
        self.selected_cpu = select_root(self.tree, cpu or self.selected_cpu).type_name
        return self

    @property
    def cpu(self) -> str:
        self._validate_projects()
        return select_root(self.tree, self.selected_cpu).type_name

    @property
    def alias(self) -> str:
        return select_root(self.tree, self.cpu).name

    def scalar_paths(self) -> tuple[str, ...]:
        """Only scalar leaves consume slots in the Pro G2 selection table."""
        paths = tuple(".".join(parts) for parts, node, _ in self.tree.iter_members() if node is not None)
        if len(set(paths)) != len(paths):
            raise CodecError("Duplicate Pro G2 scalar path")
        return paths

    def _checked_paths(self) -> tuple[str, ...]:
        paths = self.scalar_paths()
        if any(type(i) is not int or not 0 <= i < len(paths) for i in self.indices):
            raise CodecError("Pro G2 selection index outside the scalar tree")
        if len(set(self.indices)) != len(self.indices):
            raise CodecError("Duplicate Pro G2 selection index")
        return paths

    def verify_channels(self, channels) -> int:
        if len(self.indices) != len(channels):
            raise CodecError("Pro G2 selection count differs from the host channel count")
        paths = self._checked_paths()
        for n, (index, channel) in enumerate(zip(self.indices, channels, strict=True)):
            if paths[index] != channel.plc_tag.value:
                raise CodecError(f"Pro G2 scalar index {index} differs from host channel {n}")
        return len(channels)

    def encode(self) -> bytes:
        check_tlv_ids(self.outer, _OUTER_IDS)
        check_tlv_ids(self.inner, _INNER_IDS)
        self._validate_projects()
        paths = self._checked_paths()
        # On an initialized device with no selected user channels the Pro G2
        # saver can write a single opaque byte to TLV 5 (observed 00 and 43).
        # Keep that byte verbatim. A replacement must supply an actual cache.
        # verify_channels independently checks the host vector against TLV 65534.
        if len(self.cache) == 1:
            if self.indices:
                raise CodecError("Pro G2 one-byte cache marker requires an empty selection and a valid CPU tree")
        elif not self.cache.startswith(AGLINK_HEADER) or len(self.cache) == len(AGLINK_HEADER):
            raise CodecError("Missing Pro G2 AGLINK signature or payload")
        selection = struct.pack(f"<2I{len(self.indices)}I", len(self.indices), 4, *self.indices)
        self.inner.set_payload(3, self.tree.encode())
        self.outer.set_payload(1, self.configuration.encode())
        self.outer.set_payload(5, self.cache)
        self.outer.set_payload(10, encode_projects(self.project_list))
        self.outer.set_payload(65534, selection)
        self.outer.set_payload(65535, self.inner.encode())
        raw = self.outer.encode()
        return struct.pack("<4I", len(raw), 2, len(raw), 0) + raw + bytes(4)


def align_tree(owner, incoming, moves=None, *, cpu=None, allow_rename=False, retired=None):
    """Project unique moved DBs into the saved namespace, preserving entire subtrees."""
    tree = SymbolTree.parse(incoming.encode())
    types = tree.by_name()
    if moves is None:
        moves = {}
    cpu = cpu or owner.cpu
    moves.update(apply_saved_aliases(owner, tree, cpu, allow_rename=allow_rename))
    target = select_root(tree, cpu)
    alias = target.name
    previous = next((m for m in plc_roots(owner.tree) if m.name == alias), None)

    def signatures(t):
        rows = [(".".join(parts), (node.name, node.type_code, node.byte_size, node.access))
                for parts, node, _ in t.iter_members() if node is not None]
        if len(dict(rows)) != len(rows):
            raise CodecError("Duplicate Pro G2 scalar path")
        return dict(rows)

    old = signatures(owner.tree)
    paths = tuple(old)
    bound = {paths[i]: old[paths[i]] for i in owner.indices}
    targeted = {".".join(parts): parts for parts, node, _ in owner.tree.iter_members()
                if node is not None and parts[0] == alias and ".".join(parts) in bound}
    if previous:
        # Preserve the exact stored group spelling, even across case-only driver changes.
        groups = {m.name.casefold(): m.name for m in owner.tree.by_name()[previous.type_name].members}
        for group_member in types[target.type_name].members:
            key = group_member.name.casefold()
            if key in ("blocks", "tags") and key in groups and group_member.name != groups[key]:
                moves[alias + "." + group_member.name + "."] = alias + "." + groups[key] + "."
                group_member.name = groups[key]
    current = signatures(tree)

    def group(table, key):
        parent = target if table is types else previous
        matches = [table[m.type_name] for m in table[parent.type_name].members if m.name.casefold() == key.casefold() and m.type_name]
        if len(matches) != 1 or matches[0].kind != 2:
            raise CodecError("Pro G2 replacement would invalidate an existing channel: " + key)
        return matches[0]

    def locate(parent, wanted, prefix):
        for member in parent.members:
            child = types.get(member.type_name)
            if not child or child.kind != 2:
                continue
            if member.name in wanted:
                yield parent, member, prefix
            else:
                yield from locate(child, wanted, prefix + member.name + ".")

    for key in ("Blocks", "Tags"):
        missing = [parts for path, parts in targeted.items() if path not in current
                   and len(parts) > 3 and parts[1].casefold() == key.casefold()]
        wanted = {parts[2] for parts in missing}
        if not wanted:
            continue
        if retired is not None and not any(m.name.casefold() == key.casefold() for m in types[target.type_name].members):
            continue
        prefix = alias + "." + missing[0][1] + "."
        top = group(types, key)
        found = {}
        for parent, member, folder in locate(top, wanted, prefix):
            if member.name in found:
                raise CodecError("Ambiguous Pro DB or table: " + member.name)
            found[member.name] = (parent, member, folder)
        for name in sorted(wanted):
            if name in found:
                parent, member, folder = found[name]
                if parent is not top:
                    moves[folder + name + "."] = prefix + name + "."
                    parent.members = tuple(m for m in parent.members if m is not member)
                    top.members += (member,)
            elif (key == "Tags" and top.members
                  and len(group(owner.tree.by_name(), key).members) == 1):
                # Legacy archives have one combined variable table.
                tables = [types[m.type_name] for m in top.members]
                fields = tuple(field for table in tables for field in table.members)
                if not {parts[3] for parts in missing}.intersection(f.name for f in fields):
                    if retired is not None:
                        continue
                    raise CodecError("Pro G2 replacement would invalidate an existing channel: " + name)
                if any(t.kind != 2 for t in tables) or len({f.name for f in fields}) != len(fields):
                    raise CodecError("Ambiguous Pro DB or table: " + name)
                for table in top.members:
                    moves[prefix + table.name + "."] = prefix + name + "."
                tables[0].members = fields
                top.members = top.members[:1]
                top.members[0].name = name
            elif retired is None:
                raise CodecError("Pro G2 replacement would invalidate an existing channel: " + name)
    projected = signatures(tree)
    if len(projected) != len(current):
        raise CodecError("Pro projection changed scalar count")
    for path, sig in bound.items():
        if retired is not None and path in targeted and path not in projected:
            retired.add(path)
            continue
        if projected.get(path) != sig:
            raise CodecError("Pro G2 replacement would invalidate an existing channel: " + path)
    return tree


def table_manifest(manifest, paths):
    """Project a single localized table only after matching a symbol suffix.

    A folder between Tags and the table must never replace a real table.
    Match on components, including literal dots and numeric array indices.
    """
    from mcs_device_s7plus import _symbol_parts

    if not manifest or not manifest.get("tags"):
        return manifest
    tags = [row for row in manifest["tags"]
            if str(row.get("container_kind", "")).casefold() in ("plc_tag_table", "tag_table", "tagtable")]
    originals = {row.get("gvl") for row in tags}
    if len(originals) != 1:
        return manifest
    suffixes = {_symbol_parts(row["symbol_parts"], native=False) for row in tags if row.get("symbol_parts")}
    lengths = {len(key) for key in suffixes if key}
    tables = set()
    for path in paths:
        parts = paths.get(path) if isinstance(paths, dict) else None
        if isinstance(parts, (list, tuple)):
            if len(parts) < 4 or parts[1].casefold() != "tags":
                continue
            names = parts[2:]
        else:
            branch = re.search(r"\.tags\.", path, re.I)
            if not branch:
                continue
            names = re.split(r'\.(?=(?:[^"]*"[^"]*")*[^"]*$)', path[branch.end():])
        key = _symbol_parts(names, native=True)
        for size in lengths:
            if len(key) > size and key[-size:] in suffixes:
                tables.add(key[-size-1])
    if len(tables) != 1 or tables == originals:
        return manifest
    table, = tables
    if not isinstance(table, str):
        return manifest
    return dict(manifest, tags=[dict(t, gvl=table) if str(t.get("container_kind", "")).casefold()
                                in ("plc_tag_table", "tag_table", "tagtable") else t
                                for t in manifest["tags"]])


def project_path(path, moves):
    """Move only verified, whole-segment prefixes. Never match by DFS position."""
    if not moves:
        return path
    # Stages are root alias, group spelling, then folder projection. Alias names
    # themselves may contain dots. Do not apply another root in an alias swap.
    bound = ""
    while True:
        prefix = max((p for p in moves if len(p) > len(bound) and path.startswith(p)), key=len, default=None)
        if prefix is None:
            return path
        replacement = moves[prefix]
        if replacement == bound or (bound and not replacement.startswith(bound)):
            return path
        path = replacement + path[len(prefix):]
        bound = replacement
