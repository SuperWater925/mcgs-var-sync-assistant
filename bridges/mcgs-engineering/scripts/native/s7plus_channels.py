"""Read the S7Plus 8.1.0.27 inner driver map and shared host channel records.

The private wire layout is backed by the original reader/writer. The two map
values are kept as key/value strings because the provided project samples have
no rows, and regular channel selection has no native fixture.
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

from mcs_device_freetag import BinaryCursor, CodecError, DeviceChannel, MfcString, pack_utf8_len32


@dataclass(frozen=True)
class TagMapEntry:
    key: str
    value: str


def parse_tag_map(plain: bytes) -> tuple[TagMapEntry, ...]:
    cursor = BinaryCursor(plain)
    count = cursor.u32()
    if count > cursor.remaining // 8:
        raise CodecError("S7Plus tag map entry count exceeds its wire span")
    entries = tuple(TagMapEntry(cursor.read_utf8_len32(), cursor.read_utf8_len32())
                    for _ in range(count))
    if cursor.remaining:
        raise CodecError("S7Plus tag map has trailing bytes")
    return entries


def encode_tag_map(entries: tuple[TagMapEntry, ...]) -> bytes:
    return b"".join((
        struct.pack("<I", len(entries)),
        *(pack_utf8_len32(e.key) + pack_utf8_len32(e.value) for e in entries),
    ))


def parse_tag_map_tlv(wire: bytes, original_size: bytes,
                      encoded_size: bytes) -> tuple[TagMapEntry, ...]:
    plain_size, = struct.unpack("<Q", original_size)
    compressed_size, = struct.unpack("<Q", encoded_size)
    if compressed_size != len(wire):
        raise CodecError("S7Plus tag map compressed length differs from TLV")
    if not 4 <= plain_size <= 128 * 1024**2:
        raise CodecError(f"S7Plus tag map uncompressed length is out of bounds: {plain_size}")
    decoder = zlib.decompressobj()
    plain = decoder.decompress(wire, plain_size + 1)
    if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail or len(plain) != plain_size:
        raise CodecError("S7Plus tag map zlib stream/size differs from TLV")
    return parse_tag_map(plain)


def native_import_record(*, plc_tag: str, hmi_name: str, kind: int,
                         index: int, access: int, is_array_element: bool,
                         extra_name: str = "", comment: str = "") -> DeviceChannel:
    """Encode a caller-supplied verified channel row in the shared host format."""
    return DeviceChannel(
        MfcString.new(plc_tag), MfcString.new(hmi_name), MfcString.new(extra_name),
        MfcString.new(comment), 0, kind, 0, 1, 0, index, access, int(is_array_element),
    )
