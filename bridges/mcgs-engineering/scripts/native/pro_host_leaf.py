"""Pro CDevDll archive body. Host fields are independent of driver-specific bytes."""
from dataclasses import dataclass
import struct

from mcs_device_freetag import BinaryCursor, CodecError, MfcString


def _strings(items):
    return b"".join(s.encode() for s in items)


def _count16(cur):
    count = cur.u16()
    if count == 0xffff:
        count = cur.u32()
    if count > cur.remaining:
        raise CodecError("MFC collection exceeds its enclosing archive")
    return count


def encode_count(count):
    return struct.pack("<HI", 0xffff, count) if count >= 0xffff else struct.pack("<H", count)


def _array(items, encoder):
    return encode_count(len(items)) + b"".join(encoder(i) for i in items)


@dataclass
class ProProcessing:
    methods: tuple
    fields: tuple
    summary: MfcString

    @classmethod
    def parse(cls, cur, read_class):
        methods = []
        for _ in range(_count16(cur)):
            start = cur.pos
            read_class(cur, None)
            token = cur.data[start:cur.pos]
            # Four pairs; first DWORD stores the bits of a float32.
            methods.append((token, struct.unpack("<8I", cur.read(32))))
        fields = struct.unpack("<II", cur.read(8))
        return cls(tuple(methods), fields, cur.read_mfc_string())

    def encode(self):
        return _array(self.methods, lambda m: m[0] + struct.pack("<8I", *m[1])) + struct.pack(
            "<II", *self.fields) + self.summary.encode()


@dataclass
class ProChannel:
    start: int
    end: int
    plc_tag: MfcString
    hmi_name: MfcString
    reserved_s3: MfcString
    reserved_s4: MfcString
    obj_id: int
    obj_kind: int
    lookup_field: int
    enable_field: int
    processing: ProProcessing | None

    @classmethod
    def parse(cls, cur, read_class):
        start = cur.pos
        text = tuple(cur.read_mfc_string() for _ in range(4))
        fields = struct.unpack("<4I", cur.read(16))
        flag = cur.u8()
        if flag not in (0, 1):
            raise CodecError("Unknown Pro channel processing marker")
        processing = ProProcessing.parse(cur, read_class) if flag else None
        return cls(start, cur.pos, *text, *fields, processing)

    def encode(self):
        return (_strings((self.plc_tag, self.hmi_name, self.reserved_s3, self.reserved_s4)) +
                struct.pack("<4IB", self.obj_id, self.obj_kind, self.lookup_field, self.enable_field,
                            self.processing is not None) + (self.processing.encode() if self.processing else b""))


@dataclass
class ProLeaf:
    start: int
    end: int
    name: MfcString
    driver_name: MfcString
    device_fields: tuple
    names: tuple
    ids: tuple
    kinds: tuple
    ui_path: MfcString
    poll_interval_ms: int
    flag: int
    parameter: int
    status: ProChannel
    channels_start: int
    channels_end: int
    channels: tuple
    payload_start: int
    payload: bytes

    def encode(self):
        def word(n):
            return struct.pack("<I", n)
        return b"".join((_strings((self.name, self.driver_name)), struct.pack("<3I", *self.device_fields),
            _array(self.names, lambda s: s.encode()), _array(self.ids, word), _array(self.kinds, word),
            b"\0\0", self.ui_path.encode(), struct.pack("<IBI", self.poll_interval_ms, self.flag, self.parameter),
            self.status.encode(), word(len(self.channels)), *(c.encode() for c in self.channels),
            word(len(self.payload)), self.payload))


def parse_leaf(data: bytes, offset: int, *, read_method_class=None):
    """Offset is just after a CDevDll MFC class tag. Channel span excludes count."""
    cur = BinaryCursor(data, offset)
    if read_method_class is None:
        def read_method_class(cur, expected):
            tag = cur.u16()
            if tag != 0xffff:
                raise CodecError("Processing class reference requires the enclosing MFC class map")
            schema, size = cur.u16(), cur.u16()
            if not cur.read(size):
                raise CodecError("Unexpected Pro processing class")
    name, key = cur.read_mfc_string(), cur.read_mfc_string()
    fields = struct.unpack("<3I", cur.read(12))
    names = tuple(cur.read_mfc_string() for _ in range(_count16(cur)))
    ids = tuple(cur.u32() for _ in range(_count16(cur)))
    kinds = tuple(cur.u32() for _ in range(_count16(cur)))
    if _count16(cur) != 0:
        raise CodecError("Child device inside CDevDll leaf")
    path = cur.read_mfc_string()
    interval, flag, parameter = struct.unpack("<IBI", cur.read(9))
    status = ProChannel.parse(cur, read_method_class)
    count = cur.u32()
    if count > cur.remaining // 21:
        raise CodecError("Pro channel count exceeds remaining bytes")
    channels_start = cur.pos
    channels = tuple(ProChannel.parse(cur, read_method_class) for _ in range(count))
    channels_end = cur.pos
    size = cur.u32()
    payload_start = cur.pos
    payload = cur.read(size)
    return ProLeaf(offset, cur.pos, name, key, fields, names, ids, kinds, path, interval, flag, parameter,
                   status, channels_start, channels_end, channels, payload_start, payload)
