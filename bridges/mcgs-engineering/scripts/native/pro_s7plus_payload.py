"""Pro G2 private CDevDll data: framed directory, DFS index and symbol tree."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import re
import struct

from mcs_device_freetag import CodecError, TlvContainer
from mcs_device_s7plus import (
    AGLINK_HEADER, DriverSettings, SymbolProject, SymbolTree,
    check_tlv_ids, decode_projects, encode_projects, plc_roots, select_root, apply_saved_aliases,
    manifest_cache_bound,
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
        if len({path.casefold() for path in paths}) != len(paths):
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


def _identities(tree):
    """Index original member boundaries and array axes, independent of the display path."""
    from itertools import product

    types = tree.by_name()
    rows = {}
    seen = set()
    remaining = 1_000_000
    for definition in tree.types:
        names = {m.name.casefold() for m in definition.members}
        if "" in names or len(names) != len(definition.members):
            raise CodecError("Ambiguous Pro DB or table: " + definition.name)

    def walk(name, parts, shape, active):
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or name in active or len(active) > 256:
            raise CodecError("Cyclic or oversized Pro G2 tree")
        if not name:
            return
        node = types[name]
        if node.kind == 0:
            path = ".".join(parts)
            if path.casefold() in seen:
                raise CodecError("Duplicate Pro G2 scalar path: " + path)
            seen.add(path.casefold())
            rows[path] = (parts, shape, (name, node.type_code, node.byte_size, node.access))
        elif node.kind == 1:
            size = 1
            for lo, hi in node.dimensions:
                size *= hi - lo + 1
            if not parts or len(node.dimensions) > 32 or size > remaining:
                raise CodecError("Oversized Pro G2 array")
            for indices in product(*(range(lo, hi + 1) for lo, hi in node.dimensions)):
                field = parts[-1] + "".join(f"[{i}]" for i in indices)
                axes = (*shape[-1], (name, node.dimensions, indices, node.element_type))
                walk(node.element_type, (*parts[:-1], field), (*shape[:-1], axes), (*active, name))
        else:
            for member in node.members:
                # CPU aliases, group spellings and localized table names can change.
                # The DB and all nested type references remain part of the identity.
                typed = len(parts) >= 2 and not (len(parts) == 2 and parts[1].casefold() == "tags")
                target = types.get(member.type_name)
                link = ((member.type_name, member.auxiliary, target.kind, target.type_code,
                         target.byte_size, target.access) if typed and target else ())
                walk(member.type_name, (*parts, member.name), (*shape, link), (*active, name))

    walk(tree.root, (), (), ())
    return rows


def _declared_db(manifest, row):
    """Do not infer a folder from selectable tag rows alone, even after staging."""
    capture = manifest.get("capture") or {}
    coverage = manifest.get("coverage") or {}
    inventory = coverage.get("inventory_comparison", {}).get("db_inventory", {})
    if (manifest.get("source") != "tia-openness-native-simaticml-read-only"
            or any(capture.get(k) is not True for k in ("complete", "save_state_known", "saved_revision_stable"))
            or capture.get("preview_only") is not False or manifest.get("preview_only")
            or capture.get("catalog_errors") or capture.get("incomplete_reasons") or capture.get("skipped_blocks")
            or inventory.get("missing_names") or inventory.get("extra_names")
            or (manifest.get("project") or {}).get("is_modified") is True
            or row.get("source") not in coverage.get("files", {}).get("db", ())):
        return False
    candidates = [item for item in manifest.get("containers", ())
                  if item.get("kind") in ("global_db", "instance_db", "array_db")
                  and str(item.get("name")).casefold() == str(row.get("gvl")).casefold()]
    if len(candidates) != 1:
        return False
    item, = candidates
    return (not item.get("unit_name") and not row.get("unit_name")
            and type(item.get("number")) is int and type(row.get("db_number")) is int
            and item.get("kind") == row.get("container_kind") and item.get("name") == row.get("gvl")
            and item.get("source") == row.get("source") and item.get("number") == row.get("db_number")
            and item.get("folder_path") == row.get("folder_path")
            and bool(re.fullmatch(r"[a-f0-9]{64}", item.get("source_xml_sha256") or "")))


def _prove_db(manifest, cpu, folders, name, required):
    """Only a PLC inventory can distinguish a folder from an enclosing DB/UDT."""
    from mcs_device_s7plus import _index_manifest, _symbol_parts

    _, blocks = _index_manifest(manifest)
    plc = (manifest or {}).get("plc") or {}
    names = {str(plc[k]).rsplit("/", 1)[-1].casefold() for k in ("name", "plc_name", "software_name") if plc.get(k)}
    folder_key = _symbol_parts(folders, native=True)
    parent_names = {str(f).casefold() for f in folder_key}
    db, = _symbol_parts([name], native=True)
    entries = [row for items in blocks.values() for row in items
               if str(row.get("gvl")).casefold() == db.casefold()]
    identities = {(row.get("gvl"), row.get("unit_name"), row.get("db_number"), row.get("source"),
                   row["container_kind"], tuple(row.get("folder_path", ()))) for row in entries}
    if (names != {cpu.casefold()} or len(identities) != 1 or not entries or not _declared_db(manifest, entries[0])
            or entries[0].get("gvl") != db or entries[0].get("unit_name")
            or type(entries[0].get("db_number")) is not int or entries[0]["db_number"] < 0
            or tuple(entries[0].get("folder_path", ())) != folder_key
            or any(str(row.get("gvl")).casefold() in parent_names
                   for items in blocks.values() for row in items)
            or any(len(blocks.get((*folder_key, *_symbol_parts(parts[2:], native=True)), ())) != 1
                   for parts in required)):
        raise CodecError("Ambiguous Pro DB or table: missing independent top-level DB evidence for " + name)


def _align_groups(prior, tree, bound):
    """Apply the same saved group names on every known CPU as the native reader."""
    old_types, types = prior.by_name(), tree.by_name()
    roots = {m.name: m for m in plc_roots(prior)}
    bound_tables = {parts[:3] for parts, _, _ in bound.values()
                    if len(parts) > 3 and parts[1].casefold() == "tags"}
    direct = {parts[:3] for parts, _, _ in bound.values() if len(parts) == 4}
    groups, tables = {}, {}
    for root in plc_roots(tree):
        previous = roots.get(root.name)
        if not previous:
            continue
        saved = {m.name.casefold(): m for m in old_types[previous.type_name].members}
        for branch in types[root.type_name].members:
            key = branch.name.casefold()
            if key not in ("blocks", "tags", "udts") or key not in saved:
                continue
            old = saved[key]
            groups[root.name, branch.name] = old.name
            branch.name = old.name
            if key != "tags" or not old.type_name or not branch.type_name:
                continue
            prior_top, top = old_types[old.type_name], types[branch.type_name]
            if len(prior_top.members) != 1 or len(top.members) != 1:
                continue
            original, table = prior_top.members[0], top.members[0]
            if (table.name == original.name or (root.name, old.name, original.name) not in bound_tables):
                continue
            if ((root.name, old.name, original.name) not in direct
                    or not table.type_name or types[table.type_name].kind != 2
                    or not original.type_name or old_types[original.type_name].kind != 2
                    or sum(m.type_name == top.name for item in tree.types for m in item.members) != 1):
                raise CodecError("Invalid or shared Pro tag table")
            tables[root.name, old.name, table.name] = original.name
            table.name = original.name
    return groups, tables


def decoded_tree_proof(cache, tree):
    """Record the exact pair returned by the isolated cache decoder, before projection."""
    return {"cache_sha256": sha256(cache).hexdigest(),
            "decoded_tree_sha256": sha256(tree.encode()).hexdigest()}


def _section(types, cpu, group):
    root = types.get(cpu)
    if root:
        return next((types.get(m.type_name) for m in root.members if m.name.casefold() == group), None)
    return None


def _members(node):
    return {m.name: m for m in node.members} if node and node.kind == 2 else {}


def _same_layout(a, b):
    return (a.kind, a.type_code, a.byte_size, a.access, a.dimensions) == (
        b.kind, b.type_code, b.byte_size, b.access, b.dimensions)


def _compact_equivalent(old, new, cpu, db):
    """A pruned *saved* cache can inline declared UDTs as per-instance types.

    Check the whole bound DB, not just the selected leaf names. In particular
    the instance name of an array element uses the lower bound of every axis.
    """
    left, right = _section(old, cpu, "blocks"), _section(new, cpu, "blocks")
    prior = _members(left).get(db)
    current = _members(right).get(db)
    definitions = _section(old, cpu, "udts")
    remaining = _section(new, cpu, "udts")
    if (not prior or not current or prior.type_name != current.type_name or prior.auxiliary != current.auxiliary
            or left.name != right.name or prior.type_name != left.name + "." + db
            or not definitions or definitions.kind != 2
            or (remaining and (remaining.kind != 2 or remaining.members))):
        return False
    declared = set()

    def collect(node):
        for child in node.members:
            if child.type_name == node.name + "." + child.name and child.type_name not in declared:
                declared.add(child.type_name)
                collect(old[child.type_name])

    collect(definitions)
    matched = set()

    def same(left, right, location):
        if not left or not right:
            return left == right
        x, y = old[left], new[right]
        if not _same_layout(x, y):
            return False
        if x.kind == 0:
            return left == right
        if x.kind == 1:
            first = "".join(f"[{lo}]" for lo, _ in x.dimensions)
            return (left.endswith(x.element_type) and right == left[:-len(x.element_type)] + y.element_type
                    and same(x.element_type, y.element_type, location + first))
        if left != right:
            if left not in declared or right != location or right in matched:
                return False
            matched.add(right)
        return (len(x.members) == len(y.members) and
                all((a.name, a.auxiliary) == (b.name, b.auxiliary) and
                    same(a.type_name, b.type_name, location + "." + a.name)
                    for a, b in zip(x.members, y.members)))

    return same(prior.type_name, current.type_name, prior.type_name) and bool(matched)


def _namespace_moves(old, new, cpu):
    """Prove a namespace-only upgrade using *both* complete catalogs.

    G2 gives folders and structures the same kind. An address suffix or
    even one isomorphic DB is insufficient. Require a bijection of the old
    DB and UDT declarations, their typed edges and every array dimension.
    """
    from collections import Counter

    uses = Counter(m.type_name for node in new.values() for m in node.members)
    uses.update(node.element_type for node in new.values() if node.kind == 1)
    refs = {}
    moved_udts = set()
    destinations = {}
    for group in ("blocks", "udts"):
        left, right = _section(old, cpu, group), _section(new, cpu, group)
        if (not left or not right or not left.members or left.name != right.name or uses[right.name] != 1
                or not _same_layout(left, right) or left.name != cpu + "." + next(
                    m.name for m in old[cpu].members if m.name.casefold() == group)):
            return {}
        wanted = _members(left)
        located = {}

        def visit(node, path):
            for m in node.members:
                if not m.type_name:  # empty organizational placeholder
                    continue
                target = new[m.type_name]
                if (target.kind != 2 or m.type_name != node.name + "." + m.name
                        or uses[m.type_name] != 1 and group == "blocks"):
                    return False
                if m.name in wanted:
                    previous = wanted[m.name]
                    if (m.name in located or previous.type_name != left.name + "." + m.name
                            or previous.auxiliary != m.auxiliary):
                        return False
                    located[m.name] = path
                    refs[previous.type_name] = target.name
                    if group == "udts" and path:
                        moved_udts.add(previous.type_name)
                elif (m.name.casefold() in folded or uses[m.type_name] != 1
                      or m.auxiliary != 0 or not _same_layout(target, right)
                      or not visit(target, (*path, m.name))):
                    return False
            return True

        folded = {key.casefold() for key in wanted}
        if not visit(right, ()) or located.keys() != wanted.keys():
            return {}
        if group == "blocks":
            destinations = located

    if not moved_udts or len(set(refs.values())) != len(refs):
        return {}
    proof = _compare_declarations(old, new, refs, moved_udts)
    top = _members(_section(old, cpu, "blocks"))
    return {name: path for name, path in destinations.items() if path and proof.get(top[name].type_name)}


def _compare_declarations(old, new, refs, moved_udts=()):
    """Map verified declarations to whether they reference a relocated UDT."""
    # Type references are compared as components, including array element
    # links. An unrelated type with the same primitive leaves is not a match.
    checked = {}

    def compare(left, right):
        if not left or not right:
            return left == right, False
        pair = left, right
        if pair in checked:
            return checked[pair]
        x, y = old[left], new[right]
        if not _same_layout(x, y):
            return False, False
        if x.kind == 0:
            return left == right, False
        if x.kind == 1:
            if not left.endswith(x.element_type) or right != left[:-len(x.element_type)] + y.element_type:
                return False, False
            return compare(x.element_type, y.element_type)
        expected = refs.get(left, left)
        if left not in refs and left != right:
            prefixes = [key for key in refs if left.startswith(key + ".")]
            if len(prefixes) != 1:
                return False, False
            prefix, = prefixes
            expected = refs[prefix] + left[len(prefix):]
        if right != expected or len(x.members) != len(y.members):
            return False, False
        cross_link = left in moved_udts
        for a, b in zip(x.members, y.members):
            if (a.name, a.auxiliary) != (b.name, b.auxiliary):
                return False, False
            ok, link = compare(a.type_name, b.type_name)
            if not ok:
                return False, False
            cross_link |= link
        checked[pair] = True, cross_link
        return checked[pair]

    if not all(compare(k, v)[0] for k, v in refs.items()):
        return {}
    return {k: compare(k, v)[1] for k, v in refs.items()}


def _require_db_source(manifest, cache, provenance):
    """Only the replacement bytes can bind an XML inventory to this projection."""
    if not manifest_cache_bound(manifest, cache, provenance):
        raise CodecError("Pro DB projection requires a matching manifest cache hash or verified snapshot")


def verify_saved_tree(owner, decoded, moves=None, *, manifest=None):
    """Compare a fresh read of TLV 5 with the selected indices in TLV 65535."""
    return align_tree(owner, decoded, moves, cache=owner.cache, manifest=manifest,
                      provenance=decoded_tree_proof(owner.cache, decoded), saved=True)


def align_tree(owner, incoming, moves=None, *, cpu=None, allow_rename=False, retired=None, manifest=None,
               cache=None, provenance=None, saved=False, discovery=False):
    """Project only proven container moves and read every identity back from encoded bytes."""
    tree = SymbolTree.parse(incoming.encode())
    types = tree.by_name()
    cpu = cpu or owner.cpu
    raw = _identities(tree)
    aliases = apply_saved_aliases(owner, tree, cpu, allow_rename=allow_rename)
    target = select_root(tree, cpu)
    alias = target.name
    old = _identities(owner.tree)
    paths = owner._checked_paths()
    if tuple(old) != paths:
        raise CodecError("Pro G2 original scalar order differs from saved indices")
    bound = {paths[i]: old[paths[i]] for i in owner.indices}
    by_root = {}
    for path, (parts, _, _) in bound.items():
        by_root.setdefault(parts[0], {})[path] = parts
    targeted = by_root.get(alias, {})
    groups, tables = _align_groups(owner.tree, tree, bound)
    prior_types = owner.tree.by_name()
    verified = (cache and cache.startswith(AGLINK_HEADER) and len(cache) > len(AGLINK_HEADER)
                and all((provenance or {}).get(k) == v for k, v in decoded_tree_proof(cache, incoming).items()))
    if saved and (not verified or cache != owner.cache or retired is not None or allow_rename or discovery
                  or (manifest is not None and (manifest.get("provenance") or {}).get("aglink_cache_sha256")
                      != provenance["cache_sha256"])):
        raise CodecError("Pro saved tree lacks original cache evidence")
    namespace = None
    relocated = set()
    replayed = False
    containers = {}
    current = _identities(tree)
    # A saved tree may contain independent projections on several CPUs. Only
    # the selected root owns the XML. Peers may replay their exact saved type
    # reference, never a migration inferred from another CPU's declaration.
    roots = plc_roots(tree) if saved else (target,)
    branches = ((root, branch) for root in roots for branch in types[root.type_name].members)
    for root, branch in branches:
        peer = root.name != alias
        scoped = by_root.get(root.name, {})
        xml = None if peer else manifest
        key = branch.name.casefold()
        if key not in ("blocks", "tags"):
            continue
        wanted = {parts[2] for path, parts in scoped.items()
                  if path not in current and len(parts) > 3 and parts[1] == branch.name}
        if not wanted:
            continue
        top = types.get(branch.type_name)
        if not top or top.kind != 2:
            raise CodecError("Invalid Pro source group: " + branch.name)
        for name in sorted(wanted):
            required = [p for p in scoped.values() if p[1:3] == (branch.name, name)]
            if any(m.name == name for m in top.members):
                continue  # Never replace a partial direct DB with a different subtree.
            if key == "tags":
                raise CodecError("Ambiguous Pro DB or table: " + name)

            candidates = {p[2:i] for p, _, _ in current.values() if p[:2] == (root.name, branch.name)
                          for i in range(2, len(p) - 1) if p[i].casefold() == name.casefold()}
            if not candidates:
                continue
            if len(candidates) != 1 or () in candidates:
                raise CodecError("Ambiguous Pro DB or table: " + name)
            folders, = candidates
            if xml is not None:
                _prove_db(xml, root.type_name, folders, name, required)
                proof = xml.get("provenance") or {}
                if (cache is None and retired is not None and moves is not None
                        and any(proof.get(k) for k in ("aglink_cache_sha256", "snapshot_files_sha256",
                                                      "tia_snapshot_files_sha256"))):
                    continue
                _require_db_source(xml, cache, provenance)
            elif discovery:
                # Query original DTOs. The byte-backed plan below must still
                # independently prove both namespaces before moving anything.
                continue
            if not peer and namespace is None:
                namespace = _namespace_moves(prior_types, types, target.type_name)
            if not peer and namespace.get(name) == folders:
                relocated.add(name)
            old_member = _members(_section(prior_types, root.type_name, "blocks")).get(name)
            full = ".".join((top.name, *folders, name))
            if xml is None:
                replay = cache == owner.cache and old_member and old_member.type_name == full
                if not verified or (not replay and (peer or name not in relocated)):
                    raise CodecError("Ambiguous Pro DB or table: missing independent top-level DB evidence for " + name)
                replayed |= bool(replay)
            if any(".".join((*p[:2], *folders, *p[2:])) not in current for p in required):
                raise CodecError("Pro DB would invalidate a bound channel: " + name)
            parent = top
            for folder in folders:
                item = next((m for m in parent.members if m.name == folder), None)
                if not item or not item.type_name or types[item.type_name].kind != 2:
                    raise CodecError("Invalid Pro DB folder: " + folder)
                parent = types[item.type_name]
            item = next((m for m in parent.members if m.name == name), None)
            if (not item or not item.type_name or types[item.type_name].kind != 2
                    or (xml is None and item.type_name != full)
                    or any(not m.type_name or types[m.type_name].kind != 2 for m in parent.members)):
                raise CodecError("Ambiguous Pro DB or table: " + name)
            if (xml is not None and name not in relocated and old_member
                    and old_member.auxiliary == item.auxiliary and old_member.type_name == top.name + "." + name
                    and item.type_name == full
                    and _compare_declarations(prior_types, types, {old_member.type_name: full})):
                # A bound XML declaration independently identifies this DB.
                # Requalification alone does not require the UDT catalog to move.
                relocated.add(name)
            containers.setdefault(root.name, {})[(branch.name, *folders, name)] = (branch.name, name)
            parent.members = tuple(m for m in parent.members if m is not item)
            top.members += (item,)

    # Project the *raw* component tuples independently. This also catches shared
    # definitions edited through another root, literal dots and array lookalikes.
    expected, translations = {}, {}
    for path, (parts, shape, scalar) in raw.items():
        root = aliases.get(parts[0] + ".", parts[0] + ".")[:-1]
        rest = parts[1:]
        if rest:
            rest = (groups.get((root, rest[0]), rest[0]), *rest[1:])
        if len(rest) > 1:
            rest = (rest[0], tables.get((root, *rest[:2]), rest[1]), *rest[2:])
        if root in containers and rest:
            for start, end in containers[root].items():
                if rest[:len(start)] == start:
                    rest = (*end, *rest[len(start):])
                    shape = (*shape[:2], *shape[len(start):])
                    break
        parts = (root, *rest)
        projected_path = ".".join(parts)
        if projected_path in expected:
            raise CodecError("Duplicate Pro projected channel: " + projected_path)
        expected[projected_path] = (parts, shape, scalar)
        translations[path] = projected_path

    tree = SymbolTree.parse(tree.encode())
    if (replayed or (saved and manifest is not None)) and tree.encode() != owner.tree.encode():
        if saved and manifest is not None:
            raise CodecError("Pro 保存树与清单投影不一致")
        raise CodecError("Pro saved projection differs from original folder boundaries or layout")
    projected = _identities(tree)
    if projected != expected:
        raise CodecError("Pro projection differs from the original scalar identities")
    localized = {(r, g, name) for (r, g, _), name in tables.items()}
    compact = {}
    for path, identity in bound.items():
        if (retired is not None and path in targeted and path not in projected
                and identity[0][:3] not in localized):
            retired.add(path)
        elif projected.get(path) != identity:
            parts, _, scalar = identity
            actual = projected.get(path)
            if (actual and path in targeted and len(parts) > 3 and parts[1].casefold() == "blocks"
                    and actual[0] == parts and actual[2] == scalar):
                db = parts[2]
                if db in relocated:
                    continue
                if saved:
                    if db not in compact:
                        compact[db] = _compact_equivalent(prior_types, types, target.type_name, db)
                    if compact[db]:
                        continue
            raise CodecError("Pro G2 replacement would invalidate an existing channel: " + path)
    if moves is not None:
        moves.clear()
        if any(path != target_path for path, target_path in translations.items()):
            moves.update(translations)
    return tree


def table_manifest(manifest, paths, moves=None, *, cache=None, provenance=None):
    """Project a single localized table only after matching a symbol suffix.

    A folder between Tags and the table must never replace a real table.
    Match on components, including literal dots and numeric array indices.
    """
    from mcs_device_s7plus import _symbol_parts

    if not manifest or not manifest.get("tags"):
        return manifest
    if moves and isinstance(paths, dict):
        # A DB was moved only if the exact original scalar, including the
        # attested folder, maps to this projected scalar. Keep all access flags.
        moved = set()
        for original, projected in moves.items():
            parts = paths.get(projected)
            if original == projected or not parts or len(parts) < 4 or parts[1].casefold() != "blocks":
                continue
            tail = "." + ".".join(parts[2:])
            if not original.endswith(tail):
                continue
            prefix = original[:-len(tail)]
            components = re.split(r'\.(?=(?:[^"]*"[^"]*")*[^"]*$)', prefix)
            groups = [i for i, part in enumerate(components[1:], 1) if part.casefold() == "blocks"]
            if len(groups) > 1 and groups[-1] < len(components) - 1:
                raise CodecError("Ambiguous Pro DB folder or root in projected inventory")
            if groups and groups[-1] < len(components) - 1:
                moved.add((_symbol_parts(components[groups[-1]+1:], native=True),
                           _symbol_parts(parts[2:], native=True)))
        if moved:
            _require_db_source(manifest, cache, provenance)
            rows, verified = [], set()
            for row in manifest["tags"]:
                folders = tuple(row.get("folder_path", ()))
                if (row.get("container_kind") in ("global_db", "instance_db", "array_db")
                        and not row.get("unit_name")
                        and (folders, _symbol_parts(row["symbol_parts"], native=False)) in moved):
                    identity = (row.get("gvl"), row["container_kind"], row.get("source"), row.get("db_number"), folders)
                    if identity not in verified and not _declared_db(manifest, row):
                        raise CodecError("Missing independent top-level DB evidence for staged Pro projection")
                    verified.add(identity)
                    row = dict(row, folder_path=[])
                rows.append(row)
            manifest = dict(manifest, tags=rows)
    tags = [row for row in manifest["tags"]
            if str(row.get("container_kind", "")).casefold() in ("plc_tag_table", "tag_table", "tagtable")]
    originals = {row.get("gvl") for row in tags}
    if len(originals) != 1:
        return manifest
    suffixes = {_symbol_parts(row["symbol_parts"], native=False) for row in tags if row.get("symbol_parts")}
    scopes = {(row.get("unit_name"), tuple(row.get("folder_path", ()))) for row in tags}
    if len(scopes) != 1:
        return manifest
    (unit, folder), = scopes
    if unit:
        folder = (unit, *folder)
    tables, branches = set(), set()
    for path in paths:
        parts = paths.get(path) if isinstance(paths, dict) else None
        if isinstance(parts, (list, tuple)):
            if len(parts) < 4 or parts[1].casefold() != "tags":
                continue
            names = parts[2:]
        else:
            components = re.split(r'\.(?=(?:[^"]*"[^"]*")*[^"]*$)', path)
            groups = [i for i, name in enumerate(components[1:], 1)
                      if name.casefold() in ("blocks", "tags", "udts")]
            if len(groups) != 1 or components[groups[0]].casefold() != "tags":
                continue
            names = components[groups[0] + 1:]
        if len(names) < 2:
            continue
        key = _symbol_parts(names, native=True)
        if key[:len(folder)] != folder or len(key) < len(folder) + 2:
            continue
        branches.add(key[len(folder)])
        if key[len(folder)+1:] in suffixes:
            tables.add(key[len(folder)])
    if len(tables) != 1 or len(branches) != 1 or tables == originals:
        return manifest
    table, = tables
    if not isinstance(table, str):
        return manifest
    return dict(manifest, tags=[dict(t, gvl=table) if str(t.get("container_kind", "")).casefold()
                                in ("plc_tag_table", "tag_table", "tagtable") else t
                                for t in manifest["tags"]])


def project_path(path, moves):
    """Use the per-scalar map for Pro, preserving legacy root-only aliases."""
    if not moves:
        return path
    if path in moves:
        return moves[path]
    if not next(iter(moves)).endswith("."):
        raise CodecError("Unknown original Pro G2 scalar before projection: " + path)
    # Stages are root alias, group spelling, then folder projection. Alias names
    # themselves may contain dots. Do not apply another root in an alias swap.
    bound = ""
    while True:
        prefixes = [p for p in moves if len(p) > len(bound) and path.startswith(p)]
        if not prefixes:
            return path
        if len(prefixes) > 1:
            prefixes = [p for p in prefixes if path[len(p):].partition(".")[0].casefold()
                        in ("blocks", "tags", "udts")]
            if len(prefixes) != 1:
                raise CodecError("Ambiguous S7Plus root alias without native member evidence")
        prefix, = prefixes
        replacement = moves[prefix]
        if replacement == bound or (bound and not replacement.startswith(bound)):
            return path
        path = replacement + path[len(prefix):]
        bound = replacement
