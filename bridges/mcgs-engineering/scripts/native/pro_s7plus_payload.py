"""Pro G2 private CDevDll data: framed directory, DFS index and symbol tree."""

from __future__ import annotations

from dataclasses import dataclass
import struct

from mcs_device_freetag import CodecError, TlvContainer
from mcs_device_s7plus import (
    AGLINK_HEADER, DriverSettings, SymbolProject, SymbolTree,
    check_tlv_ids, decode_projects, encode_projects,
)


_OUTER_IDS = (1, 5, 7, 9, 10, 11, 12, 99, 65534, 65535)
_INNER_IDS = (1, 2, 3, 4)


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
        if self.outer.reserved or self.inner.reserved:
            raise CodecError("Unknown Pro G2 directory flags")
        projects = tuple(project.name for project in self.project_list)
        root = self.tree.by_name().get(self.tree.root)
        if not projects or root is None or tuple(member.type_name for member in root.members) != projects:
            raise CodecError("Pro G2 project list differs from the type tree")
        paths = self._checked_paths()
        # On an initialized device with no selected user channels the Pro G2
        # saver can write a single opaque byte to TLV 5 (observed 00 and 43).
        # Keep that byte verbatim. A replacement must supply an actual cache.
        # verify_channels independently checks the host vector against TLV 65534.
        if len(self.cache) == 1:
            if self.indices or len(projects) != 1 or not projects[0].strip() or not paths:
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
