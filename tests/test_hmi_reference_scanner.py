"""No editor, automation, ACE or live project. All native scans target isolated copies."""
from dataclasses import FrozenInstanceError, replace
import hashlib
import os
from pathlib import Path
import shutil
import struct
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zlib

from engine.adapters.hmi.driver_registry import _stu_leaves
from tests.external_samples import bridge_root, native_enabled, sample
from engine.core.hmi_reference_scanner import (
    HmiReferenceScanResult, VariableReferenceReport, _Index, _Jet, _devices, _table_rows,
    scan_hmi_references,
)


R8 = sample("R8_PROJECT")
R8_REFERENCED = os.environ.get("PLCMCGSSYNC_TEST_R8_REFERENCED", "")
PRO = sample("PRO_TEMPLATE")
NATIVE = bridge_root() / "scripts/native"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.index = _Index()
        for ident, name in enumerate(("InputSTime", "温度1", "温度10", "Q13_7", "DO_Q13_7", "ALIAS", "$time")):
            self.index.register(name, ident)

    def report(self, name):
        return self.index.finish("Stu", "0" * 64, ()).variables[name.casefold()]

    def test_frozen_contract_and_deletion_vetoes(self):
        report = VariableReferenceReport("test", None, False, ("D:X",), (), True)
        self.assertTrue(report.safe_to_delete_variable)
        for change in ({"is_system": True}, {"scan_complete": False}, {"external_references": ("Prog:x",)}):
            self.assertFalse(replace(report, **change).safe_to_delete_variable)
        with self.assertRaises(FrozenInstanceError):
            report.var_id = 3
        self.assertFalse(self.report("$TIME").safe_to_delete_variable)
        self.assertTrue(self.report("inputstime").safe_to_delete_variable)
        self.assertEqual(self.report("inputstime").var_id, 0)

    def test_synthetic_typed_tables(self):
        data = {
            "Alarm": [{"iDataObjID": 1, "iRelatePointID": 2}],
            "DDEConnection": [{"iDataID": 0}],
            "Recipe": [{"name": "配方甲", "binding": "alias"}],
            "Prog": [{"name": "后台", "source": "IF 温度10 > 0 THEN DO_Q13_7 = 1"}],
            "DataSave": [{"target_id": 1}],
            "ObjRef": [{"var_id": 5}],
            "Ref": [{"target": "温度10"}],
            "SysReg": [{"target_name": "ALIAS"}],
        }
        for table, rows in data.items():
            _table_rows(self.index, table, rows)
        self.index.channel("设备0", "PLC.Tags.默认变量表.Q13_7", "q13_7", 3)
        result = self.index.finish("Pro", "a" * 64, data)
        self.assertTrue(result.scan_complete)
        self.assertEqual(set(result.covered_tables), set(data))
        self.assertEqual(result.variables["alias"].external_references,
                         ("ObjRef:0", "Recipe:配方甲", "SysReg:0"))
        self.assertEqual(result.variables["温度1"].external_references, ("Alarm:0", "DataSave:0"))
        self.assertEqual(result.variables["温度10"].external_references, ("Alarm:0", "Prog:后台", "Ref:0"))
        self.assertEqual(result.variables["q13_7"].external_references, ())
        self.assertEqual(result.variables["q13_7"].device_channels, ("设备0:PLC.Tags.默认变量表.Q13_7",))
        self.assertEqual(result.variables["inputstime"].external_references, ("DDEConnection:0",))

    def test_boundaries_comments_strings_and_casefold(self):
        self.index.expression(
            '温度10 = ALias + alias // 温度1\n'
            'DO_Q13_7 = 1 /* Q13_7 */\n'
            '  \' 温度1\nx="温度1 ""Q13_7"""\n扩展温度1 = 温度1A + $温度1\n', "Prog:one")
        self.assertEqual(self.report("温度1").external_references, ())
        self.assertEqual(self.report("Q13_7").external_references, ())
        for name in ("ALIAS", "DO_Q13_7", "温度10"):
            self.assertEqual(self.report(name).external_references, ("Prog:one",))

    def test_opaque_table_blocks_even_unmatched_variables(self):
        for text in (b"\0" + " 温度10 ".encode("utf-16le"), " ALIAS ".encode("gbk")):
            _table_rows(self.index, "NewArchive", [{"payload": text}])
        result = self.index.finish("Stu", "0" * 64, ("NewArchive",))
        self.assertFalse(result.scan_complete)
        self.assertIn("NewArchive:payload", result.uncovered_areas)
        self.assertNotIn("NewArchive", result.covered_tables)
        self.assertTrue(self.report("温度10").external_references)
        self.assertTrue(self.report("ALIAS").external_references)
        self.assertEqual(self.report("温度1").external_references, ())
        self.assertTrue(all(not v.safe_to_delete_variable for v in result.variables.values()))

    def test_binary_script_in_known_column_is_only_a_candidate(self):
        _table_rows(self.index, "Prog", [{"script": b"\0" + " 温度1 ".encode("utf-16le")}])
        result = self.index.finish("Stu", "0" * 64, ("Prog",))
        self.assertEqual(result.variables["温度1"].external_references, ("Prog:0:candidate",))
        self.assertEqual(result.uncovered_areas, ("Prog:script",))
        self.assertFalse(result.scan_complete)
        self.assertFalse(result.variables["温度10"].safe_to_delete_variable)

    def test_unresolved_numeric_binding_and_collisions(self):
        self.index.channel("设备0", "X", "Q13_7", 5)
        self.assertIn("WndDevice:binding ID mismatch", self.report("ALIAS").uncovered_areas)
        self.index.reference(999, "Alarm:missing")
        self.assertIn("Alarm:unresolved target", self.index.gaps)
        with self.assertRaises(ValueError):
            self.index.register("q13_7", 789)
        with self.assertRaises(ValueError):
            self.index.register("another", 3)

    def test_jet_binary_boundaries(self):
        with self.assertRaises(ValueError):
            _Jet(b"damaged file")
        data = bytearray(4096 * 4)
        data[4:20] = b"Standard Jet DB\0"
        data[20] = 1
        page = 4096 * 3
        data[page] = 1
        data[page + 4:page + 8] = b"LVAL"
        struct.pack_into("<HH", data, page + 12, 1, 4092)
        struct.pack_into("<I", data, page + 4092, 3 << 8)
        jet = _Jet(bytes(data))
        with self.assertRaisesRegex(ValueError, "cycle"):
            jet.blob(struct.pack("<III", 4, 3 << 8, 0))
        with self.assertRaisesRegex(ValueError, "size mismatch"):
            jet.blob(struct.pack("<III", 0x80000008, 0, 0) + b"abc")

    def test_jet_resaved_lval_after_deleted_page_end_slot(self):
        # ACE re-saving a 1074-byte WndDevice value in place frees slot 0,
        # then records slot 1 at the same physical address.
        data = bytearray(4096 * 4)
        data[4:20] = b"Standard Jet DB\0"
        data[20] = 1
        page = memoryview(data)[3 * 4096:]
        page[0] = 1
        page[4:8] = b"LVAL"
        struct.pack_into("<HHH", page, 12, 2, 0xd000, 0x0bce)
        value = bytes(i % 251 for i in range(1074))
        page[-len(value):] = value
        jet = _Jet(bytes(data))
        self.assertEqual(jet.row(page, 0), (0xc000, b""))
        self.assertEqual(jet.blob(struct.pack("<III", 0x40000432, 3 << 8 | 1, 0)), value)
        with self.assertRaisesRegex(ValueError, "unsupported long-value slot"):
            jet.blob(struct.pack("<III", 0x40000432, 3 << 8, 0))

    def test_jet_repeated_deleted_slots_preserve_live_boundaries(self):
        page = bytearray(4096)
        struct.pack_into("<6H", page, 12, 5, 0xd000, 0xd000, 4092, 0xcffc, 4088)
        page[-8:] = b"NEXTLAST"
        self.assertEqual([_Jet.row(page, i) for i in range(5)], [
            (0xc000, b""), (0xc000, b""), (0, b"LAST"), (0xc000, b""), (0, b"NEXT")])

    def test_jet_invalid_offsets_still_fail_closed(self):
        for previous, current in ((0xd001, 4092), (0xd000, 0x1001), (4090, 4092),
                                  (0xd000, 17), (0xd000, 0x1000), (0x1000, 4092),
                                  (4090, 0xcfff), (0xd000, 0xe020)):
            with self.subTest(previous=hex(previous), current=hex(current)):
                page = bytearray(4096)
                struct.pack_into("<HHH", page, 12, 2, previous, current)
                with self.assertRaisesRegex(ValueError, "bad row boundary"):
                    _Jet.row(page, 1)

    @unittest.skipUnless((NATIVE / "mcs_device_s7plus.py").is_file(), "needs native Stu codecs")
    def test_stu_before_first_symbol_import(self):
        with (patch.dict(sys.modules), patch.object(sys, "dont_write_bytecode", True),
              patch.object(sys, "path", [str(NATIVE), *sys.path])):
            import mcs_device_freetag as ft
            import mcs_device_s7plus as s7

            def tlv(entries):
                return ft.TlvContainer(40000, 0, [ft.TlvEntry(k, v) for k, v in entries]).encode()

            string = ft.encode_mfc_string
            header = struct.pack("<IBd", 4, 0, 12345.6) + string("MCGS-SET DOCUMENT;VERSION 01.00")
            self.assertEqual(_stu_leaves(header + b"\0\0"), [])
            module = "Siemens_S7plus_1200_1500_Tag.ui"
            status = (string("通讯状态") + string("") * 3
                      + struct.pack("<IIiIBiIB", 0xffffffff, 1, -1, 1, 0, -2, 0, 0))
            leaf = (header + struct.pack("<HHHH", 1, 0xffff, 0, 13) + b"CDeviceDllTag"
                    + string("设备0") + string("S7Plus") + bytes(20) + string(module)
                    + bytes(13) + status + bytes(4))
            wire = zlib.compress(bytes(4))
            settings = s7.DriverSettings((0, 0, 0, 0), ()).encode()

            def archive(cache=b"", tree=bytes(8), tag_map=wire):
                inner = tlv([(1, bytes(4)), (2, bytes(4)), (3, tree), (4, bytes(12)), (5, tag_map),
                             (6, struct.pack("<Q", 4)), (7, struct.pack("<Q", len(tag_map)))])
                payload = tlv([(1, settings), (5, cache), (10, struct.pack("<III", 1, 0, 1)),
                               (99, bytes(8)), (65535, inner)])
                return leaf + struct.pack("<I", len(payload)) + payload + b"\0\0"

            raw = archive()
            self.assertEqual(_stu_leaves(raw), [("设备0", "S7Plus", module, 0, ("设备0",))])
            index = _Index()
            _devices(index, "Stu", raw)
            self.assertEqual(index.stats["channel_records"], 1)  # status only
            self.assertFalse(index.channels)
            self.assertNotIn("WndDevice:S7Plus private payload", index.gaps)
            for private in (archive(cache=b"x"), archive(tree=bytes(7)), archive(tag_map=zlib.compress(bytes(5)))):
                _devices(_Index(), "Stu", private)
            for damaged in (raw[:-1], raw + b"x"):
                with self.assertRaises(ValueError):
                    _devices(_Index(), "Stu", damaged)


class NativeProjectTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="mcgs-reference-scan-")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def isolated(self, source):
        before = digest(source)
        copy = self.directory / source.name
        shutil.copyfile(source, copy)
        self.assertEqual(digest(copy), before)
        try:
            result = scan_hmi_references(copy)
        finally:
            self.assertEqual(digest(source), before)
            self.assertEqual(digest(copy), before)
        self.assertIsInstance(result, HmiReferenceScanResult)
        self.assertEqual(result.project_sha256, before)
        self.assertTrue(all(k == v.var_name.casefold() for k, v in result.variables.items()))
        self.assertEqual(len(result.summary["tables_seen"]), 12)
        self.assertEqual(result.summary["system_variables"], 4)
        self.assertTrue(result.uncovered_areas)
        self.assertFalse(result.scan_complete)
        self.assertFalse(any(v.safe_to_delete_variable for v in result.variables.values()))
        return result

    @unittest.skipUnless(native_enabled() and R8.is_file() and R8_REFERENCED,
                         "需要启用实物验证并配置 PLCMCGSSYNC_TEST_R8_PROJECT 和 PLCMCGSSYNC_TEST_R8_REFERENCED")
    def test_r8_live_truth_offline_copy(self):
        result = self.isolated(R8)
        self.assertEqual(result.project_family, "Stu")
        self.assertEqual(len(result.variables), 8239)
        self.assertEqual(result.summary["windows"], 12)
        self.assertEqual(result.summary["strategy_nodes"], 58)
        self.assertEqual(result.summary["triggers"], 3)
        self.assertEqual(result.summary["matched_trigger_mirrors"], 3)
        for table in ("Stgy", "Trigger"):
            self.assertNotIn(table, result.covered_tables)
            self.assertIn(table + ":unverified numeric attributes", result.uncovered_areas)
        tag = result.variables[R8_REFERENCED.casefold()]
        self.assertEqual(tag.var_id, 7361)
        # The registered controls and strategy nodes are distinct from group membership.
        registered = [r for r in tag.external_references if r.startswith(("WndUser:", "Prog:"))]
        self.assertEqual(len(registered), 8)
        scopes = {tuple(r.split(":", 2)[:2]) for r in registered}
        self.assertGreaterEqual(sum(area == "WndUser" for area, _ in scopes), 2)
        self.assertTrue(any(area == "Prog" for area, _ in scopes))
        self.assertTrue(any(r.startswith("DataSave:") for r in tag.external_references))
        spare = result.variables["设备0_PLC_Tags_默认变量表_Q13_7".casefold()]
        self.assertEqual(spare.var_id, 7332)
        self.assertEqual(spare.device_channels, ("设备0:PLC.Tags.默认变量表.Q13_7",))
        self.assertEqual(spare.external_references, ())
        self.assertFalse(spare.safe_to_delete_variable)
        self.assertTrue(result.variables["do_q13_7"].external_references)
        self.assertNotIn("q13_7", result.variables)

    @unittest.skipUnless(native_enabled() and PRO.is_file(),
                         "需要启用实物验证并配置 PLCMCGSSYNC_TEST_PRO_TEMPLATE")
    def test_pro_template_copy(self):
        result = self.isolated(PRO)
        self.assertEqual(result.project_family, "Pro")
        self.assertGreater(len(result.variables), 4)
        self.assertEqual(result.summary["triggers"], 4)
        self.assertEqual(result.summary["matched_trigger_mirrors"], 4)
        self.assertNotIn("Trigger:registry mismatch", result.uncovered_areas)
        self.assertGreater(result.summary["referenced_variables"], 0)

    @unittest.skipUnless((NATIVE / "mcgs_native_zip.py").is_file(), "需要桥接源码中的离线编解码器")
    def test_corrupt_project(self):
        copy = self.directory / "broken.MCS"
        copy.write_bytes(b"not a project")
        report = scan_hmi_references(copy)
        self.assertFalse(report.scan_complete)
        self.assertIn("Jet:catalog or file layout", report.uncovered_areas)
        self.assertFalse(report.variables)

    def test_missing_codecs(self):
        copy = self.directory / "broken.MCS"
        copy.write_bytes(b"not a project")
        with self.assertRaises(FileNotFoundError):
            scan_hmi_references(copy, skill_root=self.directory)


if __name__ == "__main__":
    unittest.main()
