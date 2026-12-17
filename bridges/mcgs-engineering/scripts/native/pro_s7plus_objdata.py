"""Pro ObjData adapter for byte-preserving S7Plus scalar imports.

Import this module alongside the native codec. Existing records are framed by
the installed Pro reader, never regenerated from a default scalar template.
"""
from dataclasses import dataclass
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import struct

import mcs_device_freetag as shared
import mcgs_native_zip as envelope
from 对象归档 import validate_objects, 对象


def _load_format():
    skill = Path(shared.__file__).resolve().parents[2]
    source = skill / "assets/pro-3.5-cli/scripts/native_format.py"
    spec = spec_from_file_location("pro_s7plus_objdata_native_format", source)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_format = _load_format()


@dataclass(frozen=True)
class ProRecord:
    name: shared.MfcString
    id: int
    kind: int
    suffix: tuple
    members: tuple
    data: bytes

    def encode(self):
        return self.data


def _name(row):
    return shared.BinaryCursor(row["_text_source"]["name"][1]).read_mfc_string()


def checked_objdata(raw):
    plain = envelope.unpack_if_wrapped(raw)
    records = _format.variables(plain)
    names = {row["id"]: _name(row) for row in records}
    out = []
    pos = 12
    for row in records:
        ext = row["extension"]
        count = _format.u32(ext, 0)
        ident = row["id"]
        members = []
        if count:
            if row["kind"] != 0xffffffff:
                raise ValueError("Unsupported scalar member vector in Pro ObjData")
            if ident in records.group_member_spans:
                a, b = records.group_member_spans[ident]
                cursor = shared.BinaryCursor(plain[a:b])
                members = [cursor.read_mfc_string() for _ in range(count)]
                if cursor.remaining:
                    raise ValueError("Pro CString group vector extent mismatch")
            elif ident in records.group_id_member_spans:
                a, b = records.group_id_member_spans[ident]
                ids = struct.unpack("<" + "I" * count, plain[a:b])
                if any(value not in names for value in ids):
                    raise ValueError("Pro group has a dangling object ID")
                members = [names[value] for value in ids]
            else:
                raise ValueError("Unknown nonempty Pro group member layout")
        prefix = row["prefix"]
        suffix = struct.unpack("<6I", prefix[-24:]) + (count,)
        segments = [row["_text_source"][key][1] for key in ("name", "note", "unit")]
        encoded = b"".join((*segments, prefix, ext))
        if plain[pos:pos+len(encoded)] != encoded:
            raise ValueError("Pro ObjData record extent mismatch")
        pos += len(encoded)
        out.append(ProRecord(names[ident], ident, row["kind"], suffix, tuple(members), encoded))
    if pos != len(plain):
        raise ValueError("Pro ObjData trailing bytes")
    validate_objects(out)
    if _format.pack_variables(records) != plain or envelope.pack_like(raw, plain) != raw:
        raise ValueError("Pro ObjData native roundtrip mismatch")
    return records.document_header, out


def make_device_objdata_record(name, kind, obj_id, comment="", unit=""):
    if type(obj_id) is not int or not 0 <= obj_id <= 0xffffffff:
        raise ValueError("Invalid Pro ObjData ID")
    if kind not in (1, 2, 3) or not name or any("\0" in field for field in (name, comment, unit)):
        raise ValueError("Invalid Pro scalar kind or CString")
    record = shared.make_device_objdata_record(name=name, kind=kind, obj_id=obj_id,
                                             comment=comment, unit=unit)
    # Keep new scalars editable until the destination framing is known.
    # Existing ProRecord instances always retain their complete original bytes.
    record.suffix = tuple(record.suffix)
    record.tail = []
    return record


def serialize_objdata_blob(original_raw, version, objects):
    original = envelope.unpack_if_wrapped(original_raw)
    if original[:4] != version:
        raise ValueError("Pro ObjData version preimage mismatch")
    validate_objects(objects)
    additions = [obj for obj in objects if isinstance(obj, 对象)]
    if additions:
        source = _format.variables(original)
        if source.record_tail not in (0, 12):
            raise ValueError("Cannot append to ambiguous Pro ObjData record tail layout")
        # Use the scalar factory defaults for the extended layout. Never clone
        # opaque per-object values (alarm state, group links or other flags).
        for obj in additions:
            obj.tail = [0, 2, 0] if source.record_tail else []
    body = struct.pack("<I", len(objects)) + b"".join(obj.encode() for obj in objects)
    plain = version + struct.pack("<I", len(body)) + body
    if plain != original:
        candidate = _format.variables(plain)
        if additions and candidate.record_tail != source.record_tail:
            raise ValueError("Pro ObjData record tail layout changed during append")
        if _format.pack_variables(candidate) != plain:
            raise ValueError("Pro ObjData candidate failed format roundtrip")
    return envelope.pack_like(original_raw, plain)
