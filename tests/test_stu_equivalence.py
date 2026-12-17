"""Small synthetic Jet 4 images for clean-close verification, no live project."""
from hashlib import sha256
from pathlib import Path
from struct import pack, pack_into
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engine.adapters.hmi import stu_equivalence as subject
from engine.core.hmi_reference_scanner import _REQUIRED as _CORE

_REQUIRED = _CORE | {"Alarm", "Data", "DDEConnection", "DDEConnectionPoint", "SecurityGroup",
                     "SecurityUser", "Stgy", "Trigger", "WndControl", "WndUser"}


def _image(*, compact=False, changed=None, omitted=None, rows=(2, 2, 3)):
    """Catalogue, 12 tables with a fixed integer and one variable long binary."""
    pages = [bytearray(4096) for _ in range(28 + int(not compact))]
    pages[0][4:20] = b"Standard Jet DB\0"
    pages[0][20] = 1

    def table(index, fields, data):
        definition, page = pages[index:index + 2]
        definition[0] = 2
        pack_into("<I", definition, 16, len(data))
        pack_into("<H", definition, 45, len(fields))
        pos = 63 + 25 * len(fields)
        for col, (name, kind) in enumerate(fields):
            loc = 63 + 25 * col
            definition[loc] = kind
            pack_into("<H", definition, loc + 5, col)
            if kind == 4:
                definition[loc + 15] = 1
                pack_into("<HH", definition, loc + 21, 4 * col, 4)
            elif compact:
                pack_into("<H", definition, loc + 21, 0x5a5a)  # unused offset
            raw = name.encode("utf-16le")
            pack_into("<H", definition, pos, len(raw))
            definition[pos + 2:pos + 2 + len(raw)] = raw
            pos += 2 + len(raw)
        page[0] = 1
        pack_into("<I", page, 4, index)
        pack_into("<H", page, 12, len(data))
        end = len(page)
        for slot, (fixed, value) in enumerate(data):
            head = pack("<H", len(fields)) + fixed
            mask = (1 << len(fields)) - 1
            row = head + value + pack("<HHHB", len(head) + len(value), len(head), 1, mask)
            page[end - len(row):end] = row
            end -= len(row)
            pack_into("<H", page, 14 + 2 * slot, end)

    catalogue = []
    for n, name in enumerate(sorted(_REQUIRED)):
        if name == omitted:
            continue
        index = 4 + 2 * n
        catalogue.append((pack("<II", index, 1), name.encode("utf-16le")))
        payload = b"private\x00\xff" + bytes([name == changed])
        blob = pack("<III", 0x80000000 | len(payload), 0, 0) + payload
        values = rows if name == "Trigger" else (1,)
        table(index, (("key", 4), ("blob", 11)), [(pack("<I", v), blob) for v in values])
    table(2, (("Id", 4), ("Type", 4), ("Name", 10)), catalogue)
    return b"".join(pages)


class StuEquivalenceTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.before = Path(folder.name) / "独立备份.MCS"
        self.after = Path(folder.name) / "关闭后.MCS"
        self.original = _image()
        self.before.write_bytes(self.original)
        self.pin = sha256(self.original).hexdigest()

    def compare(self, image):
        self.after.write_bytes(image)
        return subject.verify_equivalent(self.before, self.after, self.pin, sha256(image).hexdigest())

    def test_repack_and_row_reordering_are_logically_equal(self):
        result = self.compare(_image(compact=True, rows=(3, 2, 2)))
        self.assertEqual(result["tables_checked"], len(_REQUIRED))
        self.assertTrue(result["logical_equivalence_verified"])
        self.assertEqual(result["method"], "jet4")
        self.assertNotEqual(result["before_sha256"], result["after_sha256"])
        self.assertNotIn("private", str(result))
        self.assertEqual(self.before.read_bytes(), self.original)

    def test_same_claimed_hash_still_checks_both_files(self):
        self.after = self.after.with_suffix(".MCS.user.bak")
        self.assertEqual(self.compare(self.original)["method"], "sha256")
        for path in (self.before, self.after):
            path.write_bytes(_image(compact=True))
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                subject.verify_equivalent(self.before, self.after, self.pin, self.pin)
            path.write_bytes(self.original)

    def test_any_table_blob_change_is_detected_without_logging_values(self):
        for name in sorted(_REQUIRED):
            with self.subTest(table=name), self.assertRaisesRegex(ValueError, name) as caught:
                self.compare(_image(compact=True, changed=name))
            self.assertNotIn("private", str(caught.exception))

    def test_preserves_row_multiplicity_fixed_fields_and_null_markers(self):
        for rows in ((2, 3), (2, 3, 3)):
            with self.assertRaisesRegex(ValueError, "Trigger"):
                self.compare(_image(rows=rows))
        from datetime import datetime
        values = [None, "", b"", 0, False, True, 1, "1", b"1", 1.0, datetime(2026, 1, 1)]
        self.assertEqual(len({subject._row_digest(["f"], {"f": v}) for v in values}), len(values))

    def test_incomplete_or_malformed_catalogue_and_races_fail_closed(self):
        for invalid in (_image(omitted="SecurityGroup"), b"bad", self.original[:-4096 * 2]):
            with self.assertRaisesRegex(ValueError, "工程表"):
                self.compare(invalid)
        with patch.object(subject, "_sha256", return_value="0" * 64):
            with self.assertRaisesRegex(ValueError, "核验期间"):
                self.compare(_image(compact=True))
