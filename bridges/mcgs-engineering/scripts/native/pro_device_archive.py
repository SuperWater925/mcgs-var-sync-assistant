"""Pro version-1 WndDevice readback, including native parent/child and MFC class references."""
from __future__ import annotations

from dataclasses import dataclass
import struct
from hashlib import sha256

import mcgs_native_zip as envelope
from mcs_device_freetag import BinaryCursor, CodecError
from pro_host_leaf import ProLeaf, parse_leaf, _count16, encode_count


def _counted(items):
    return encode_count(len(items)) + b"".join(items)


class ClassMap:
    """Read class definitions and class references. Shared object references need a separate layout."""
    def __init__(self):
        self.classes = {}
        self.next_slot = 1

    def read(self, cur, expected=None):
        token = cur.u16()
        if token == 0xffff:
            schema, size = cur.u16(), cur.u16()
            name = cur.read(size)
            self.classes[self.next_slot] = name
            self.next_slot += 1
        elif token & 0x8000 and token != 0x8000:
            name = self.classes.get(token & 0x7fff)
            if name is None:
                raise CodecError(f"Unknown MFC class reference {token:#06x}")
        else:
            raise CodecError(f"Unsupported Pro object reference {token:#06x}")
        self.next_slot += 1
        if expected is not None and name != expected:
            raise CodecError(f"Expected {expected!r}, got {name!r}")
        return name


@dataclass
class ProNode:
    token: bytes
    kind: bytes
    leaf: ProLeaf | None
    name_driver: tuple
    parent_prefix: bytes
    children: tuple
    parent_tail: tuple

    def encode(self):
        if self.leaf is not None:
            return self.token + self.leaf.encode()
        return (self.token + b"".join(s.encode() for s in self.name_driver) + self.parent_prefix +
                _counted([node.encode() for node in self.children]) +
                b"".join(part if isinstance(part, bytes) else part.encode() for part in self.parent_tail))

    def leaves(self):
        if self.leaf is not None:
            yield self.leaf
        else:
            for child in self.children:
                yield from child.leaves()


def _node(cur, registry, nested=False):
    start = cur.pos
    kind = registry.read(cur)
    token = cur.data[start:cur.pos]
    if kind == b"CDevDll":
        leaf = parse_leaf(cur.data, cur.pos, read_method_class=registry.read)
        cur.pos = leaf.end
        return ProNode(token, kind, leaf, (), b"", (), ())
    if not kind.startswith(b"CDevHal"):
        raise CodecError(f"Unsupported Pro device class {kind!r}")
    name_driver = (cur.read_mfc_string(), cur.read_mfc_string())
    prefix_start = cur.pos
    cur.read(12)
    for _ in range(_count16(cur)):
        cur.read_mfc_string()
    for _ in range(2):
        cur.read(4 * _count16(cur))
    prefix = cur.data[prefix_start:cur.pos]
    children = tuple(_node(cur, registry, True) for _ in range(_count16(cur)))
    # Preserve the native TCP/IP and serial settings in their original wire form.
    if b"comm" not in kind.lower() and b"serial" not in kind.lower():
        tail = (cur.read(6), cur.read_mfc_string(), cur.read_mfc_string(), cur.read(16))
    else:
        tail = (cur.read(74), cur.read_mfc_string(), cur.read(4))
    return ProNode(token, kind, None, name_driver, prefix, children, tail)


@dataclass
class ProWndDeviceArchive:
    version: int
    flag: int
    marker: bytes
    document: object
    roots: tuple
    original_blob: bytes
    original_plain: bytes
    # A row can contain several CDevDll leaves, including identical driver UIDs.
    selected: tuple | None = None

    @classmethod
    def parse(cls, raw):
        plain = envelope.unpack_if_wrapped(raw)
        cur = BinaryCursor(plain)
        version, flag, marker = cur.u32(), cur.u8(), cur.read(8)
        doc = cur.read_mfc_string()
        if marker != struct.pack("<d", 12345.6) or not doc.value.startswith("MCGS-SET DOCUMENT"):
            raise CodecError("Unsupported Pro WndDevice document/header")
        registry = ClassMap()
        roots = tuple(_node(cur, registry) for _ in range(_count16(cur)))
        if cur.remaining:
            raise CodecError(f"Pro WndDevice has {cur.remaining} trailing bytes")
        archive = cls(version, flag, marker, doc, roots, raw, plain)
        if archive.encode_plain() != plain or archive.encode() != raw:
            raise CodecError("Pro WndDevice re-encoding differs")
        return archive

    def encode_plain(self):
        return (struct.pack("<IB", self.version, self.flag) + self.marker + self.document.encode() +
                _counted([r.encode() for r in self.roots]))

    def encode(self):
        return envelope.pack_like(self.original_blob, self.encode_plain())

    def leaves(self):
        return [leaf for root in self.roots for leaf in root.leaves()]

    def targets(self):
        from mcs_device_s7plus import is_s7plus_ui
        return [leaf for leaf in self.leaves()
                if is_s7plus_ui(leaf.ui_path.value)]

    def inventory(self):
        return {"project_family": "Pro", "root_count": len(self.roots), "roundtrip_equal": True,
                "leaf_devices": [
                    {"native_class": "CDevDll", "name": leaf.name.value, "driver": leaf.driver_name.value,
                     "ui_path": leaf.ui_path.value, "channel_count": len(leaf.channels),
                     "start": leaf.start, "end": leaf.end, "payload_start": leaf.payload_start,
                     "payload_size": len(leaf.payload), "payload_sha256": sha256(leaf.payload).hexdigest()}
                    for leaf in self.leaves()]}

    def selector(self, leaf):
        names, indices = self._identity(leaf)
        return tuple(names), tuple(indices), leaf.ui_path.value

    def select(self, name=None, identity=None, *, selector=None):
        """Pin the complete leaf address. Re-resolve it on every reparse."""
        if identity is not None and (not isinstance(identity, dict) or
                                     not {"path", "uid"} <= identity.keys()):
            raise CodecError("Invalid Pro S7Plus device identity")
        matches = []
        for leaf in self.targets():
            path, indices, uid = self.selector(leaf)
            if name and name.casefold() not in (path[-1].casefold(), "/".join(path).casefold()):
                continue
            if identity is not None and (identity["path"] != list(path) or identity["uid"] != uid
                    or identity.get("indices", list(indices)) != list(indices)):
                continue
            if selector is not None and (path, indices, uid) != selector:
                continue
            matches.append((path, indices, uid))
        if len(matches) != 1:
            raise CodecError(f"Expected exactly one Pro CDevDll S7Plus device; found {len(matches)}")
        self.selected = matches[0]
        return self

    def reparse(self, raw):
        return type(self).parse(raw).select(selector=self.selector(self.target()))

    def target(self):
        matches = [leaf for leaf in self.targets()
                   if self.selected is None or self.selector(leaf) == self.selected]
        if len(matches) != 1:
            raise CodecError(f"Expected exactly one Pro CDevDll S7Plus device; found {len(matches)}")
        return matches[0]

    def _identity(self, target):
        # Names may repeat across buses. Keep both the full path and sibling positions.
        def visit(nodes, path, positions):
            for pos, node in enumerate(nodes):
                name = node.leaf.name.value if node.leaf is not None else node.name_driver[0].value
                names, indices = [*path, name], [*positions, pos]
                if node.leaf is target:
                    return names, indices
                child = visit(node.children, names, indices)
                if child is not None:
                    return child
            return None

        found = visit(self.roots, [], [])
        if found is None:
            raise CodecError("Detached Pro device")
        return found

    def require_selection_source(self):
        from pro_s7plus_payload import ProDriverPayload
        leaf = self.target()
        if not leaf.payload:
            raise CodecError("Uninitialized Pro S7Plus device")
        payload = ProDriverPayload.parse(leaf.payload)
        if payload.encode() != leaf.payload:
            raise CodecError("Pro S7Plus driver payload roundtrip differs")
        payload.verify_channels(leaf.channels)
        return payload

    def s7plus_audit(self, od_raw=None):
        from mcs_device_s7plus import checked_objdata
        leaf = self.target()
        payload = self.require_selection_source()
        matched = None
        status_bound = False
        if od_raw is not None:
            _, objs = checked_objdata(od_raw, project_family="Pro")
            objects = {obj.id: obj for obj in objs}
            matched = 0
            for channel in (leaf.status, *leaf.channels):
                if not channel.hmi_name.value:
                    if channel.obj_id != 0xffffffff:
                        raise CodecError("Pro S7Plus unnamed channel has an object ID")
                    continue
                obj = objects.get(channel.obj_id)
                if (obj is None or obj.kind != channel.obj_kind or obj.name.value != channel.hmi_name.value
                        or channel.lookup_field != 0xffffffff):
                    raise CodecError("Pro S7Plus channel binding differs from ObjData")
                if channel is leaf.status:
                    status_bound = True
                else:
                    matched += 1
        from collections import Counter
        path, indices = self._identity(leaf)
        channel_digest = sha256(leaf.status.encode())
        for channel in leaf.channels:
            channel_digest.update(channel.encode())
        return {"project_family": "Pro", "native_class": "CDevDll", "device_name": leaf.name.value,
                "device_path": path, "device_indices": indices, "device_uid": leaf.ui_path.value,
                # Native device-catalog reads uid from CDevDll + 0x118. This is
                # the UI path, so it cannot uniquely identify sibling devices.
                "identity_source": "root-to-leaf names, sibling indices and native_fields.uid (driver UI path)",
                "status_object_id": leaf.status.obj_id, "status_count": 1,
                "bindings_sha256": channel_digest.hexdigest(),
                "unbound_user_channels": sum(not c.hmi_name.value for c in leaf.channels),
                "driver_configuration_sha256": sha256(payload.outer.get(1).payload).hexdigest(),
                "scalar_indices_sha256": sha256(payload.outer.get(65534).payload).hexdigest(),
                "cache_sha256": sha256(payload.cache).hexdigest(),
                "tree_sha256": sha256(payload.inner.get(3).payload).hexdigest(),
                "driver_name": leaf.driver_name.value, "ui_path": leaf.ui_path.value,
                "archive_variant": "pro-mcgszipe-s7plus" if self.original_blob.startswith(envelope.MARKER) else "pro-plain-s7plus",
                "channels": len(leaf.channels), "channel_count": len(leaf.channels),
                "type_counts": dict(Counter(str(item.kind) for item in payload.tree.types)),
                "roundtrip_ok": True, "roundtrip_exact": True, "roundtrip_equal": True,
                "bound_objects_checked": matched, "status_binding_checked": status_bound,
                "scalar_indices_checked": len(payload.indices), "cache_bytes": len(payload.cache)}

    def plan_sync(self, **kwargs):
        from pro_s7plus_sync import plan
        return plan(self, **kwargs)
