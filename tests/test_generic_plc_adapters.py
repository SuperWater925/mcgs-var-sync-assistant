"""Offline contract tests for the generic PLC source adapters."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from engine.adapters.plc.base import IPlcSourceAdapter
from engine.adapters.plc.codesys_plcopen import CodesysPlcopenAdapter
from engine.adapters.plc.tabular_plc import TabularPlcAdapter, guard_address_changes, parse_address
from engine.core.diff_engine import build_plan
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, HmiChannelSnapshot

FIXTURES = Path(__file__).parent / "fixtures" / "generic_plc"


def binding(path, **filters):
    platform = "codesys_plcopen" if path.suffix == ".xml" else "tabular_plc"
    return BindingConfig(plc_platform=platform, plc_project_path=str(path), plc_filter=filters)


def indexed(tags):
    return {t.symbolic_path: t for t in tags}


class Inputs(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory(dir=FIXTURES)
        self.addCleanup(work.cleanup)
        self.temp = Path(work.name)

    def source(self, content, suffix=".csv", encoding="utf-8"):
        path = self.temp / ("tags" + suffix)
        path.write_text(content, encoding=encoding, newline="")
        return path


class TableTests(Inputs):
    def setUp(self):
        super().setUp()
        self.reader = TabularPlcAdapter()

    def test_csv_db_and_non_db_offsets(self):
        source = FIXTURES / "siemens.csv"
        tags = self.reader.collect(binding(source))
        self.assertEqual(len(tags), 11)
        self.assertIsInstance(self.reader, IPlcSourceAdapter)
        self.assertEqual(self.reader.capabilities.platform, "tabular_plc")
        self.assertEqual(self.reader.last_receipt["encoding"], "utf-8-sig")
        self.assertTrue(all(t.platform == "tabular_plc" and t.addressing_mode == "hybrid" for t in tags))
        points = indexed(tags)
        for name, offset, bit, kind, canonical in [
            ("Enable", 0, 1, "DBX", "Bool"), ("Status", 2, None, "DBB", "Byte"),
            ("Count", 4, None, "DBW", "Int16"), ("Temp", 8, None, "DBD", "Float32"),
        ]:
            t = points["炉区." + name]
            self.assertEqual((t.db_number, t.address_area, t.byte_offset, t.bit_offset), (10, "DB", offset, bit))
            self.assertEqual(t.db_bit_offset, 8 * offset + (bit or 0))
            self.assertEqual((t.byte_order, t.register_type, t.canonical_type), ("big", kind, canonical))
        self.assertEqual(points["炉区.Temp"].comment, "温度, 摄氏度")
        self.assertEqual(points["炉区.Status"].access, "RO")
        self.assertEqual(points["IO.Ready"].access, "RO")
        self.assertEqual(points["IO.Lamp"].access, "RW")
        for t, expected in zip(tags[4:], [
            ("%I0.0", "I", 0, 0), ("%Q1.2", "Q", 1, 2), ("%M10.5", "M", 10, 5),
            ("VW100", "V", 100, None), ("VD200", "V", 200, None),
            ("MB12", "M", 12, None), ("MD20", "M", 20, None),
        ], strict=True):
            self.assertEqual((t.logical_address, t.address_area, t.byte_offset, t.bit_offset), expected)

    def test_xlsx_mitsubishi_xinje_and_modbus(self):
        tags = self.reader.collect(binding(FIXTURES / "mixed.xlsx"))
        self.assertEqual(self.reader.last_receipt["vendor_counts"], {"mitsubishi": 7, "xinje": 7, "modbus": 6})
        self.assertEqual(len(tags), 20)
        self.assertEqual([t.logical_address for t in tags[:7]], "X0 Y10 M100 D200 D200.3 W1A L50".split())
        self.assertEqual([t.logical_address for t in tags[7:14]], "X0 Y0 M0 HM0 D100 HD100 SD0".split())
        self.assertEqual([t.address_area for t in tags[7:14]], "X Y M HM D HD SD".split())
        self.assertEqual((tags[0].access, tags[1].access), ("RO", "RW"))
        self.assertEqual((tags[1].byte_offset, tags[1].bit_offset), (1, 0))  # FX Y10 octal
        self.assertEqual((tags[4].byte_offset, tags[4].bit_offset, tags[4].byte_order), (400, 3, "little"))
        self.assertEqual(tags[5].byte_offset, 52)
        self.assertEqual(tags[12].byte_offset, 200)
        self.assertEqual(tags[12].comment, "点位 HD100")
        self.assertEqual(tags[-1].byte_order, "CDAB")
        self.assertEqual([t.register_type for t in tags[14:]], [
            "Coil", "DiscreteInput", "InputRegister", "HoldingRegister", "HoldingRegister", "HoldingRegister"])
        self.assertEqual([t.access for t in tags[14:]], ["RW", "RO", "RO", "RW", "RW", "RW"])
        self.assertEqual([t.logical_address for t in tags[14:]], "00001 10001 30001 40001 40001 40100".split())
        self.assertEqual(tags[-1].byte_offset, 198)

    def test_xlsx_inline_only_without_shared_strings_and_sparse_columns(self):
        path = self.temp / "inline.xlsx"
        with ZipFile(path, "w") as book:
            book.writestr("xl/worksheets/sheet1.xml", """<worksheet><sheetData>
            <row r="4"><c r="A4" t="inlineStr"><is><t>Name</t></is></c>
            <c r="AA4" t="inlineStr"><is><t>Address</t></is></c></row>
            <row r="7"><c r="A7" t="inlineStr"><is><t>阀门</t></is></c>
            <c r="AA7" t="inlineStr"><is><t>DB10.DBX0.0</t></is></c></row>
            </sheetData></worksheet>""")
        tag, = self.reader.collect(binding(path))
        self.assertEqual((tag.symbolic_path, tag.canonical_type), ("阀门", "Bool"))
        self.assertEqual(self.reader.last_receipt["header_row"], 4)

    def test_xlsx_rejects_formula_and_bad_shared_index(self):
        path = self.temp / "broken.xlsx"
        for content in ('<c><f>1+2</f><v>3</v></c>', '<c t="s"><v>-1</v></c>'):
            with ZipFile(path, "w") as book:
                book.writestr("xl/worksheets/sheet1.xml", f"<worksheet><sheetData><row>{content}</row></sheetData></worksheet>")
            with self.assertRaises(ValueError):
                self.reader.collect(binding(path))
            self.assertFalse(self.reader.last_receipt["ok"])

    def test_gbk_and_utf8_tsv_normalize_same_fields(self):
        content = "名称,类型,逻辑地址,读写权限,说明,DB,品牌\n设定值,REAL,db0010.dbd008,只读,炉温,加热,西门子\n"
        original, = self.reader.collect(binding(self.source(content, encoding="gbk")))
        self.assertEqual(self.reader.last_receipt["encoding"], "gbk")
        other, = self.reader.collect(binding(self.source(content.replace(",", "\t"), ".tsv")))
        self.assertEqual(self.reader.last_receipt["encoding"], "utf-8")
        self.assertEqual(original.logical_address, "DB10.DBD8")
        self.assertEqual(original.content_hash, other.content_hash)
        self.assertEqual(len(original.content_hash), 64)
        self.assertEqual(original.normalized_key, original.canonical_key.casefold())
        self.assertNotEqual(original.source_file, other.source_file)
        self.assertTrue(original.source_modified_utc.endswith("Z"))
        self.assertEqual(original, CanonicalTagIR.from_json(original.to_json()))

    def test_address_only_and_string_lengths(self):
        path = self.source("Address,Type,Length\nVW100,WORD,\nDB2.DBB24,STRING[20],\nDB3.DBB8,WSTRING,32\n")
        tags = self.reader.collect(binding(path))
        self.assertEqual([t.addressing_mode for t in tags], ["absolute"] * 3)
        self.assertEqual([t.mcgs_kind for t in tags], [2, 3, 3])
        self.assertEqual([t.string_length for t in tags], [None, 20, 32])
        self.assertEqual(tags[1].symbolic_path, "DB2.DBB24")

    def test_group_vendor_and_prefix_filters(self):
        path = FIXTURES / "mixed.xlsx"
        selected = self.reader.collect(binding(path, include_vendors=["信捷"], include_groups=["xc"],
                                              include_prefixes=["XC_"], exclude_prefixes=["xc_0"]))
        self.assertEqual(len(selected), 6)
        self.assertEqual(self.reader.last_receipt["filtered_count"], 14)
        self.assertTrue(all(t.container_name == "XC" for t in selected))
        points = self.reader.collect(binding(path, vendor="Modbus", group="RTU", prefix="RTU.mb_5"))
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0].logical_address, "40100")

    def test_diagnostics_and_eligible_only(self):
        path = self.source("Name,Type,Address,Access\nOk,BOOL,%I0.0,RW\nBad,CUSTOM,DB3.DBW0,RW\n"
                           "Wrong,INT,%Q2.2,RW\nBlocked,BOOL,%M0.1,NONE\n")
        tags = self.reader.collect(binding(path))
        self.assertEqual([t.eligibility for t in tags], ["eligible","pending_validation","pending_validation","excluded"])
        self.assertEqual(tags[0].access, "RO")
        self.assertFalse(tags[-1].external_accessible)
        self.assertFalse(tags[-1].external_visible)
        self.assertEqual({d["code"] for d in self.reader.last_receipt["diagnostics"]},
                         {"unknown_type", "bit_type_mismatch", "read_only_input"})
        self.assertEqual(self.reader.collect(binding(path, eligible_only=True)), tags[:1])

    def test_invalid_and_case_duplicate_dont_leak_partial_results(self):
        path = self.source("Name,Address,Type\nGood,VW100,INT\nSame,MD20,REAL\nsame,MD24,REAL\n"
                           "Bad,DB1.DBX0.8,BOOL\nOops,40000,WORD\n")
        with self.assertRaises(ValueError):
            self.reader.collect(binding(path))
        report = self.reader.last_receipt
        self.assertFalse(report["ok"])
        self.assertEqual((report["invalid_count"], report["duplicate_count"]), (2, 1))
        self.assertEqual([d["row"] for d in report["diagnostics"]], [4, 5, 6])
        review = TabularPlcAdapter(strict=False)
        self.assertEqual([t.symbolic_path for t in review.collect(binding(path))], ["Good"])
        self.assertFalse(review.last_receipt["ok"])

    def test_bad_header_and_access_are_not_silent_deletes(self):
        for data in ("Name,Comment\nx,y", "Name,Address,Addr\nA,D0,D1", "Tag,Address,Access\nA,VW20,Z"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.reader.collect(binding(self.source(data)))
            self.assertFalse(self.reader.last_receipt["ok"])

    def test_ambiguous_devices_and_default_vendor(self):
        path = self.source("Name,Address\nDrive,D200\nRun,M100\n")
        tags = self.reader.collect(binding(path))
        self.assertTrue(all(t.container_kind == "mitsubishi_table" for t in tags))
        self.assertEqual([d["code"] for d in self.reader.last_receipt["diagnostics"]], ["ambiguous_vendor"] * 2)
        other = self.reader.collect(binding(path, default_vendor="信捷"))
        self.assertTrue(all(t.container_kind == "xinje_table" for t in other))
        self.assertNotEqual(tags[0].canonical_key, other[0].canonical_key)
        self.assertEqual(parse_address("M0.5"), parse_address("%M0.5"))
        self.assertEqual(parse_address("I0.3"), parse_address("%I0.3"))

    def test_raw_root_directory_and_empty_source(self):
        path = self.source("Name,Address\n")
        with self.assertRaisesRegex(ValueError, "No input rows"):
            self.reader.collect(binding(path))
        self.source("Name,Address\nReady,%I0.0\n")
        tag, = self.reader.collect(binding(FIXTURES / "siemens.csv"), raw_root=self.temp, force_full=True)
        self.assertEqual(tag.symbolic_path, "Ready")
        self.assertEqual(self.reader.collect(binding(path, include_groups=["不存在"])), [])
        self.source("Name\tAddress\nCount\tVW100\n", ".tsv")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.reader.collect(binding(path), raw_root=self.temp)

    def test_address_ranges_and_model_radix(self):
        self.assertEqual(parse_address("Y10", "Mitsubishi Q")["byte_offset"], 2)
        self.assertEqual(parse_address("Y10", "FX")["byte_offset"], 1)
        self.assertEqual(parse_address("W1A", "iQ-R")["byte_offset"], 52)
        self.assertEqual(parse_address("D200.F", "三菱")["bit_offset"], 15)
        self.assertEqual(parse_address("4x0001"), parse_address("40001"))
        self.assertEqual(parse_address("00010")["bit_offset"], 1)
        for text, vendor in [("X8", "FX"), ("D200.16","三菱"), ("HMA","信捷"), ("DB0.DBW0",""),
                             ("DB10.DBB1.1",""), ("%Q0.8",""), ("00000",""), ("4x0000",""),
                             ("HR-1",""), ("300000",""), ("HR65537",""), ("VW1;2",""), ("D100","西门子")]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_address(text, vendor)


class XmlTests(Inputs):
    def setUp(self):
        super().setUp()
        self.reader = CodesysPlcopenAdapter()

    def parse(self, xml, **filters):
        return self.reader.collect(binding(self.source(xml, ".xml"), **filters))

    def test_tc6_array_of_nested_structs_and_multidimensional_array(self):
        tags = self.reader.collect(binding(FIXTURES / "tc6.xml"))
        points = indexed(tags)
        self.assertEqual(len(tags), 16)
        self.assertEqual(self.reader.last_receipt["format"], "plcopen")
        self.assertEqual(self.reader.last_receipt["support_counts"], {"eligible": 14, "excluded": 2})
        self.assertTrue(all(t.platform == "codesys_plcopen" and len(t.content_hash) == 64 for t in tags))
        motor = points["GVL.Motors[2].State.Running"]
        self.assertEqual(motor.symbol_parts, ["GVL", "Motors", [2], "State", "Running"])
        self.assertEqual(motor.array_dimensions, [{"lower": 1, "upper": 2}])
        self.assertEqual((motor.comment, motor.access, motor.mcgs_kind), ("电机运行", "RO", 1))
        self.assertEqual(points["GVL.Motors[1].State.Speed"].comment, "输送电机")
        self.assertEqual(points["GVL.Motors[1].State.Speed"].addressing_mode, "symbolic")
        label = points["GVL.Motors[1].Label"]
        self.assertEqual((label.canonical_type, label.mcgs_kind, label.string_length), ("WString", 3, 24))
        grid = points["GVL.Grid[-1,3]"]
        self.assertEqual(grid.symbol_parts, ["GVL", "Grid", [-1, 3]])
        self.assertEqual(grid.array_dimensions, [{"lower": -1, "upper": 0}, {"lower": 2, "upper": 3}])
        self.assertFalse(points["GVL.Hidden"].external_visible)
        self.assertFalse(points["Internal.Secret"].external_accessible)

    def test_tc6_hybrid_io_program_and_constants(self):
        points = indexed(self.reader.collect(binding(FIXTURES / "tc6.xml")))
        ready = points["GVL.Ready"]
        self.assertEqual((ready.logical_address, ready.byte_offset, ready.bit_offset), ("%IX0.3", 0, 3))
        self.assertEqual((ready.addressing_mode, ready.access, ready.container_kind), ("hybrid", "RO", "gvl"))
        lamp = points["PLC_PRG.Lamp"]
        self.assertEqual((lamp.logical_address, lamp.access, lamp.container_kind), ("%QX1.2", "WO", "program"))
        self.assertTrue(lamp.external_writable)
        temp = points["PLC_PRG.SetPoint"]
        self.assertEqual((temp.logical_address, temp.register_type, temp.byte_offset), ("%MW10", "MW", 20))
        self.assertEqual((points["PLC_PRG.Version"].access, points["PLC_PRG.Version"].string_length), ("RO", 12))

    def test_codesys_symbol_configuration(self):
        tags = self.reader.collect(binding(FIXTURES / "codesys.xml"))
        self.assertEqual(len(tags), 7)
        self.assertEqual(self.reader.last_receipt["format"], "codesys")
        points = indexed(tags)
        speed = points["Application.GVL.Motors[1].Speed"]
        self.assertEqual((speed.comment, speed.canonical_type, speed.access), ("实时转速", "Float32", "RW"))
        self.assertEqual(speed.symbol_parts, ["Application", "GVL", "Motors", [1], "Speed"])
        self.assertEqual(points["Application.GVL.Motors[0].Active"].access, "RO")
        self.assertEqual(points["Application.GVL.Trigger"].access, "WO")
        self.assertEqual(points["Application.GVL.Title"].string_length, 32)
        self.assertEqual(points["Application.PLC_PRG.Pressure"].access, "RO")

    def test_xml_filters_use_complete_paths_and_leaf_names(self):
        tags = self.reader.collect(binding(FIXTURES / "tc6.xml", include_containers=["gvl", "Internal"],
                                           exclude_containers=["Internal"], include_prefixes=["GVL.Motors[1]"],
                                           exclude_prefixes=["Running"]))
        self.assertEqual([t.symbolic_path for t in tags], ["GVL.Motors[1].State.Speed", "GVL.Motors[1].Label"])
        self.assertEqual(self.reader.last_receipt["filtered_count"], 14)
        self.assertEqual(self.reader.collect(binding(FIXTURES / "tc6.xml", include_containers=["NotPresent"])), [])

    def test_symbol_permissions_only_become_more_restrictive(self):
        nodes = """<NodeList><Node name="GVL" readable="false">
           <Node name="Write" type="BOOL" access="RW"/>
           <Node name="No" type="INT" writable="false" ExternalWritable="true"/>
        </Node></NodeList>"""
        write, denied = self.parse(nodes)
        self.assertEqual(write.access, "WO")
        self.assertEqual(denied.eligibility, "excluded")
        self.assertFalse(denied.external_accessible)
        x, = self.parse("""<project><globalVars name="Glob"><variable name="Flag">
          <type><BOOL/></type><addData><data><Attributes>
          <Attribute Name="symbol" Value="read"/></Attributes></data></addData></variable></globalVars></project>""")
        self.assertEqual(x.access, "RO")

    def test_partial_symbol_tree_does_not_export_unselected_members(self):
        selected, = self.parse("""<Symbolconfiguration><TypeList><TypeUserDef name="Motor">
          <UserDefElement iecname="Speed" type="REAL"/><UserDefElement iecname="Missing" type="INT"/>
          </TypeUserDef></TypeList><NodeList><Node name="Application.GVL.Motors[0]" type="Motor">
          <Node name="Speed" type="REAL"/></Node></NodeList></Symbolconfiguration>""")
        self.assertEqual(selected.container_name, "GVL")
        self.assertEqual(selected.symbolic_path, "Application.GVL.Motors[0].Speed")

    def test_invalid_or_aggregate_address_is_not_assumed_safe(self):
        items = self.parse("""<NodeList><Node name="GVL">
          <Node name="X" type="VendorThing"/><Node name="Y" type="INT" address="%MW-1"/>
          <Node name="Mask" type="INT" address="%MX0.0"/>
          <Node name="Array" type="ARRAY [1..2] OF INT" address="%MW20"/>
          </Node></NodeList>""")
        self.assertEqual(len(items), 5)
        self.assertTrue(all(t.eligibility == "pending_validation" for t in items))
        self.assertIn("aggregate_address_layout_unknown", items[-1].exclusion_reasons)
        self.assertIsNone(items[-1].byte_offset)
        self.assertEqual(build_plan([], items).items, [])

    def test_function_block_instance_and_derived_scalar(self):
        tags = self.parse("""<project><types><dataTypes><dataType name="rpm">
           <baseType><DINT/></baseType></dataType></dataTypes><pous>
           <pou name="FB_Drive" pouType="functionBlock"><interface>
           <outputVars><variable name="Speed"><type><derived name="rpm"/></type></variable></outputVars>
           </interface></pou>
           <pou name="MAIN" pouType="program"><interface><localVars><variable name="Motor">
           <type><derived name="FB_Drive"/></type></variable></localVars></interface></pou>
           </pous></types></project>""")
        tag, = tags
        self.assertEqual((tag.symbolic_path, tag.canonical_type), ("MAIN.Motor.Speed", "Int32"))

    def test_type_cycles_are_rejected_without_partial_output(self):
        xml = """<project><types><dataTypes><dataType name="Loop"><baseType><struct>
          <variable name="Again"><type><derived name="Loop"/></type></variable></struct></baseType></dataType>
          </dataTypes></types><globalVars name="GVL"><variable name="Item"><type><derived name="Loop"/></type>
          </variable></globalVars></project>"""
        with self.assertRaisesRegex(ValueError, "cyclic_type"):
            self.parse(xml)
        self.assertFalse(self.reader.last_receipt["ok"])
        self.assertEqual(self.reader.last_receipt["tag_count"], 0)

    def test_depth_count_and_dimension_limits(self):
        for limits, code in [({"max_elements": 3}, "max_elements"), ({"max_depth": 2}, "max_depth")]:
            with self.subTest(limits=limits), self.assertRaisesRegex(ValueError, code):
                self.reader.collect(binding(FIXTURES / "tc6.xml", **limits))
        for bounds, code in [("0..999999999", "max_elements"), ("4..1", "invalid_array")]:
            with self.subTest(bounds=bounds), self.assertRaisesRegex(ValueError, code):
                self.parse(f'<NodeList><Node name="GVL.Value" type="ARRAY [{bounds}] OF BOOL"/></NodeList>')
        self.assertGreater(len(CodesysPlcopenAdapter(max_elements=2).collect(
            binding(FIXTURES / "codesys.xml", max_elements=999))), 2)
        point, = self.parse('<NodeList><Node name="GVL.Value" type="ARRAY [*] OF BOOL"/></NodeList>')
        self.assertEqual(point.eligibility, "pending_validation")

    def test_corrupt_empty_duplicate_and_dtd_input(self):
        for xml in ["<project>", "<project><globalVars/></project>", "<unknown/>",
                    '<NodeList><Node name="a" type="BOOL"/><Node name="A" type="BOOL"/></NodeList>',
                    '<!DOCTYPE project [<!ENTITY a "text">]><project/>']:
            with self.subTest(xml=xml), self.assertRaises(ValueError):
                self.parse(xml)
            self.assertFalse(self.reader.last_receipt["ok"])
            self.assertTrue(self.reader.last_receipt["diagnostics"])


class DiffTests(Inputs):
    def collect(self, rows):
        data = "Tag,Address,Type,Comment,Access,DB\n" + rows
        return TabularPlcAdapter().collect(binding(self.source(data)))

    def test_option_a_mixed_changes(self):
        baseline = self.collect("Temp,DB10.DBD8,REAL,温度,RW,Main\n"
                                "Pressure,DB10.DBD12,REAL,压力,RW,Main\n"
                                "Feed,DB10.DBX5.0,BOOL,上料,RW,Main\n"
                                "Note,DB10.DBB6,BYTE,旧注释,RW,Main\n"
                                "Removed,DB10.DBW18,INT,停用,RW,Main\n")
        current = self.collect("Temp,DB10.DBD8,DINT,温度,RW,Main\n"
                               "Pressure,DB10.DBD32,REAL,压力,RW,Main\n"
                               "Feeder,DB10.DBX5.0,BOOL,上料,RW,Main\n"
                               "Note,DB10.DBB6,BYTE,新注释,RW,Main\n"
                               "New,DB10.DBD24,UDINT,新增,RW,Main\n")
        plan = build_plan(baseline, current, policy="option_a")
        self.assertEqual(plan.summary["auto_apply_count"], 2)
        self.assertEqual(plan.summary["require_confirm_count"], 4)
        items = {item.symbolic_path: item for item in plan.items}
        for name, action in {"Temp": "UPDATE_TYPE", "Pressure": "RENAME_CANDIDATE",
                             "Feeder": "RENAME_CANDIDATE", "Note": "UPDATE_METADATA",
                             "Removed": "DELETE", "New": "ADD"}.items():
            item = items["Main." + name]
            self.assertEqual(item.action, DiffAction(action))
            self.assertEqual(item.execution_tier, "auto_apply" if name in ("New", "Note") else "require_confirm")
        self.assertEqual(items["Main.Pressure"].old_tag.logical_address, "DB10.DBD12")
        self.assertEqual(items["Main.Pressure"].new_tag.logical_address, "DB10.DBD32")
        self.assertEqual(items["Main.Feeder"].old_symbolic_path, "Main.Feed")
        self.assertTrue(items["Main.Removed"].requires_reference_check)

    def test_move_without_comment_and_move_with_hmi(self):
        old = self.collect("Temp,DB10.DBD8,REAL,,RW,DB10\n")
        new = self.collect("Temp,DB10.DBD16,REAL,,RW,DB10\n")
        item, = build_plan(old, new).items
        self.assertEqual(item.execution_tier, "require_confirm")
        self.assertEqual(item.action, DiffAction.RENAME_CANDIDATE)
        ch = HmiChannelSnapshot(canonical_key=old[0].canonical_key, symbolic_path=old[0].symbolic_path,
                                references=["趋势图"])
        moved = build_plan(old, new, [ch])
        self.assertGreater(moved.summary["total_items"], 0)
        self.assertEqual(moved.summary["auto_apply_count"], 0)
        self.assertTrue(any(i.hmi_references == ["趋势图"] for i in moved.items))

    def test_comment_and_access_policy(self):
        old = self.collect("T,DB10.DBD8,REAL,原文,RW,G\n")
        for row, action, tier in [("T,DB10.DBD8,REAL,新注释,RW,G", "UPDATE_METADATA", "auto_apply"),
                                  ("T,DB10.DBD8,REAL,原文,RO,G", "UPDATE_ACCESS", "require_confirm"),
                                  ("T,DB10.DBD8,REAL,原文,NONE,G", "VISIBILITY_REVOKED", "require_confirm")]:
            with self.subTest(row=row):
                current = self.collect(row + "\n")
                item, = build_plan(old, current).items
                self.assertEqual((item.action, item.execution_tier), (DiffAction(action), tier))
        self.assertEqual(build_plan(old, old).items, [])
        self.assertEqual(build_plan([], old, policy="option_b").summary["auto_apply_count"], 0)

    def test_string_capacity_and_renamed_register_spelling(self):
        short = self.collect("Lot,DB10.DBB0,STRING[12],批次,RW,G\n")
        long = self.collect("Lot,DB10.DBB0,STRING[24],批次,RW,G\n")
        item, = build_plan(short, long).items
        self.assertEqual((item.action, item.execution_tier), (DiffAction.UPDATE_TYPE, "require_confirm"))
        decimal = self.collect("Value,40001,WORD,,RW,G\n")
        prefixed = self.collect("Value,4x0001,WORD,,RW,G\n")
        self.assertEqual(build_plan(decimal, prefixed).items, [])
        self.assertEqual(decimal[0].content_hash, prefixed[0].content_hash)

    def test_equivalent_addresses_and_row_reordering_dont_make_changes(self):
        old = self.collect("Temp,DB10.DBD8,REAL,,RW,G\nLamp,%Q0.3,BOOL,,RW,G\n")
        new = self.collect("Lamp,%QX0.3,BOOL,,RW,G\nTemp,db010.dbd08,REAL,,RW,G\n")
        self.assertEqual(build_plan(old, new).items, [])
        self.assertEqual(old[0].canonical_key, new[1].canonical_key)
        self.assertEqual(old[0].hmi_channel_path, "")

    def test_compound_moves_without_an_hmi_snapshot(self):
        for new_type in ["REAL", "DINT"]:
            with self.subTest(new_type=new_type):
                stable = "X,DB10.DBW20,INT,,RW,G\nY,DB10.DBW22,INT,,RW,G\n"
                old = self.collect("Temp,DB10.DBD8,REAL,,RW,G\n" + stable)
                new = self.collect(stable + f"Temp,DB10.DBD16,{new_type},,RW,G\nNew,DB10.DBB2,BYTE,,RW,G\n")
                original = build_plan(old, new, policy="option_a")
                plan = guard_address_changes(original, old)
                self.assertEqual(plan.summary["auto_apply_count"], 1)
                self.assertEqual([i.symbolic_path for i in plan.items if i.execution_tier == "auto_apply"], ["G.New"])
                self.assertTrue(all(i.execution_tier == "require_confirm" for i in plan.items if i.symbolic_path == "G.Temp"))
                self.assertIsNot(original, plan)
                self.assertEqual(guard_address_changes(plan, old).to_dict(), plan.to_dict())

    def test_same_address_rename_stays_in_review_after_reorder(self):
        stable = "A,DB10.DBW22,INT,,RW,G\nB,DB10.DBW24,INT,,RW,G\n"
        old = self.collect("X,DB10.DBD8,REAL,,RW,G\n" + stable)
        new = self.collect(stable + "Z,DB10.DBD8,REAL,,RW,G\n")
        item, = build_plan(old, new).items
        self.assertEqual((item.action, item.execution_tier), (DiffAction.RENAME_CANDIDATE, "require_confirm"))

    def test_hybrid_codesys_move_is_guarded(self):
        adapter = CodesysPlcopenAdapter()
        def collect(address):
            xml = f'<NodeList><Node name="GVL.Pressure" type="INT" address="{address}"/></NodeList>'
            return adapter.collect(binding(self.source(xml, ".xml")))
        item, = build_plan(collect("%MW10"), collect("%MW12")).items
        self.assertEqual((item.action, item.execution_tier), (DiffAction.RENAME_CANDIDATE, "require_confirm"))


if __name__ == "__main__":
    unittest.main()
