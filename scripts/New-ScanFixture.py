"""Build a disposable binary input for Verify-All's read-only HTTP scan.

This is a minimal Jet 4 table fixture, not a deployable McgsStu project.
It contains no user data. One SMART channel matches Smart.SetPoint in
tests/fixtures/generic_plc/siemens.csv. Never open this file in an editor.
"""
from pathlib import Path
from struct import pack, pack_into
import sys


def _text(value):
    return value.encode("utf-16le")


def _string(value):
    """Short MFC Unicode CString."""
    raw = _text(value)
    return b"\xff\xfe\xff" + bytes([len(raw) // 2]) + raw


def _objects():
    # One enabled device-backed numeric scalar, ID 1, with no alarm or groups.
    record = b"".join((
        _string("SetPoint"), _string("给定"), _string(""),
        pack("<9I", 2, 0x3f800000, 100, 0, 0, 0, 0, 0xffffffff, 0),
        _string(""), pack("<7I", 0, 0, 0, 10, 0, 0, 0), _string("0"),
        pack("<9I", 0x501502f9, 0xd01502f9, 0, 1, 1, 0, 0, 0, 0),
        _string(""), pack("<3I", 0, 2, 0),
    ))
    return pack("<fII", 16.0, 4 + len(record), 1) + record


def _devices():
    def node(kind, name, driver):
        return pack("<HHH", 0xffff, 0, len(kind)) + kind + _string(name) + _string(driver)

    def channel(address, name="", ident=0):
        return (_string(address) + _string(name) + _string("") * 2
                + pack("<4IB", ident, 2, int(bool(name)), 1, 0))

    # Same TCP/IP parent and SMART leaf layout as tests/test_driver_registry.py.
    return b"".join((
        pack("<IBd", 4, 0, 12345.6), _string("MCGS-SET DOCUMENT;VERSION 01.00"),
        pack("<H", 1), node(b"CDevHalTcpip", "父设备", "TCPIP"), bytes(18),
        pack("<H", 1), node(b"CDeviceDllPlc", "设备0", "Smart200"), bytes(20),
        _string(r"C:\Drivers\Smart200_Ex.ui"), bytes(13), channel("通讯状态"),
        pack("<I", 1), channel("VW100", "SetPoint", 1), bytes(4),
        bytes(6), _string("") * 2, bytes(16),
    ))


def _table(number, fields, rows):
    """One definition page and one data page with short, non-null records."""
    definition, page = bytearray(4096), bytearray(4096)
    definition[0], page[0] = 2, 1
    pack_into("<I", definition, 16, len(rows))
    pack_into("<H", definition, 45, len(fields))
    pack_into("<I", page, 4, number)
    pack_into("<H", page, 12, len(rows))
    # Fields are fixed integers first, followed by text and inline long values.
    names = 63 + 25 * len(fields)
    fixed_offset = variable_index = 0
    for column, (name, kind) in enumerate(fields):
        offset = 63 + 25 * column
        width = {3: 2, 4: 4}.get(kind, 0)
        definition[offset] = kind
        pack_into("<HH", definition, offset + 5, column, variable_index)
        definition[offset + 15] = int(bool(width))
        pack_into("<HH", definition, offset + 21, fixed_offset, width)
        fixed_offset += width
        variable_index += int(not width)
        encoded = _text(name)
        pack_into("<H", definition, names, len(encoded))
        names += 2
        definition[names:names + len(encoded)] = encoded
        names += len(encoded)

    end = len(page)
    for slot, values in enumerate(rows):
        record = bytearray(pack("<H", len(fields)))
        offsets = []
        for (_, kind), value in zip(fields, values, strict=True):
            if kind in (3, 4):
                record += pack("<h" if kind == 3 else "<i", value)
            else:
                offsets.append(len(record))
                if kind == 10:
                    record += _text(value)
                elif kind == 11:
                    record += pack("<III", 0x80000000 | len(value), 0, 0) + value
                else:
                    raise ValueError(f"Unsupported fixture field {kind}")
        # End of data, reverse variable offsets, count, then non-null bitmap.
        record += pack("<H", len(record))
        for start in reversed(offsets):
            record += pack("<H", start)
        record += pack("<HB", len(offsets), (1 << len(fields)) - 1)
        end -= len(record)
        if end < 14 + 2 * len(rows):
            raise ValueError("Fixture rows exceed their page")
        page[end:end + len(record)] = record
        pack_into("<H", page, 14 + 2 * slot, end)
    return definition + page


def fixture():
    header = bytearray(8192)
    header[4:20] = b"Standard Jet DB\0"
    pack_into("<I", header, 20, 1)
    return bytes(header) + b"".join((
        _table(2, [("Id", 4), ("Type", 3), ("Name", 10)],
               [(4, 1, "System"), (6, 1, "WndDevice")]),
        _table(4, [("strName", 10), ("lbContext", 11)],
               [("MCGSVER", _text("McgsStu")), ("ObjData", _objects())]),
        _table(6, [("iWndDevID", 4), ("lbObjects", 11)], [(1, _devices())]),
    ))


if __name__ == "__main__":
    if len(sys.argv) != 2 or Path(sys.argv[1]).suffix.casefold() != ".mcs":
        raise SystemExit("Usage: New-ScanFixture.py <new-test-file.MCS>")
    data = fixture()
    with Path(sys.argv[1]).open("xb") as output:
        output.write(data)
