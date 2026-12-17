"""Synthetic point lists for protocol normalization and controller inspection."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from engine.adapters.plc.tabular_plc import (
    TabularPlcAdapter, access_mode, inspect_tabular_cpus, parse_address, type_info,
)
from engine.ir.models import BindingConfig


class AddressParsing(unittest.TestCase):
    def test_protocol_prefixes_bit_zero_and_opaque_paths(self):
        for source, target in (("4X:0001.7", "40001.7"), ("保持寄存器:1.0", "HR1.0"),
                               ("输入寄存器 2", "30002"), ("离散输入:4", "10004"), ("线圈:5", "00005")):
            self.assertEqual(parse_address(source), parse_address(target), source)
        self.assertEqual(parse_address("%IX10"), parse_address("%IX1.2", "IEC"))
        for source, vendor in (("SB1A", "Q06UDV"), ("SW10", "iQ-R"), ("STN3", "iQ-F"),
                               ("TD5", "XC3"), ("CD5", "XD5"), ("SFD1", "XD5"), ("HTD11", "XDM-32")):
            self.assertEqual(parse_address(source), parse_address(source, vendor), source)
        for path in ("Door1", "CDATA.Status", "TD_Pump.Speed", "SFD.Device.State", "HMI.Panel.Enabled", "FACE"):
            opaque = parse_address(path)
            self.assertEqual((opaque["logical_address"], opaque["byte_offset"]), (path, None))
        self.assertEqual(parse_address("4X:0000.15", zero_based=True), parse_address("40001.15"))
        for source in ("4X:0000.0", "4X:0001.16", "线圈:1.0"):
            with self.subTest(address=source), self.assertRaises(ValueError):
                parse_address(source)

    def test_type_and_access_with_width_and_bilingual_notation(self):
        for label, kind in (("signed 16-bit integer", "Int16"), ("32-bit unsigned int", "UInt32"),
                            ("UINT (16 bits)", "UInt16"), ("32-bit float", "Float32"),
                            ("64 位浮点型", "Float64"), ("1-bit", "Bool")):
            self.assertEqual(type_info(label)[0], kind, label)
        for label, direction in (("读写(R/W)", "RW"), ("R|W", "RW"), ("只写 (WO)", "WO"),
                                 ("只读(R)", "RO"), ("0x01", "RO"), ("0x00", "NONE")):
            self.assertEqual(access_mode(label), direction, label)
        with self.assertRaises(ValueError):
            access_mode("-1")

    def test_modbus_bit_suffix_zero_base_and_register_ranges(self):
        for address in ("40001.0", "4X0001.0", "HR1.0", "HoldingRegister1.0"):
            with self.subTest(address=address):
                info = parse_address(address)
                self.assertEqual((info["register_type"], info["logical_address"], info["byte_offset"],
                                  info["bit_offset"]), ("HoldingRegister", "40001.0", 0, 0))
        self.assertEqual(parse_address("HR0.15", modbus_zero_based=True), parse_address("40001.15"))
        self.assertEqual(parse_address("40000", zero_based=True), parse_address("HR1"))
        self.assertEqual(parse_address("30001.4", modbus_zero_based=True), parse_address("IR2.4"))
        self.assertEqual(parse_address("0x0000", modbus_zero_based=True), parse_address("00001"))
        self.assertEqual(parse_address("DI8", zero_based=True), parse_address("10009"))
        self.assertEqual(parse_address("HR65535", zero_based=True)["byte_offset"], 131070)
        for address in ("HR-1", "HR1.16", "30001.", "00001.0", "DI2.1", "HR65536"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                parse_address(address, "Modbus RTU", modbus_zero_based=True)

    def test_siemens_language_variants_peripherals_and_64_bit_db(self):
        for a, b in (("E0.2", "%IX0.2"), ("%A0.7", "%Q0.7"), ("EW4", "IW4"), ("AD6", "QD6"),
                     ("PIW128", "%IW128:P"), ("%PEW132", "PIW132"), ("PAW10", "PQW10"),
                     ("%SM0.2", "SM0.2"), ("%DB12.DBL4", "DB12.DBL4")):
            with self.subTest(a=a, b=b):
                self.assertEqual(parse_address(a), parse_address(b))
        db = parse_address("DB0001.DBL0008", "S7-1500")
        self.assertEqual((db["register_type"], db["byte_offset"], db["db_bit_offset"]), ("DBL", 8, 64))
        for addr, area in (("SMB0", "SM"), ("SMW2", "SM"), ("AIW20", "AI"), ("AQW20", "AQ"),
                           ("PIW2", "PI"), ("PQW4", "PQ")):
            self.assertEqual(parse_address(addr)["address_area"], area)

    def test_mitsubishi_and_xinje_radix_and_special_areas(self):
        for vendor in ("FX5U", "三菱 FX3U", "iQ-F", "Mitsubishi iQ-F", "XD5", "XC3"):
            self.assertEqual(parse_address("X10", vendor)["byte_offset"], 1, vendor)
        for vendor in ("Q06UDV", "iQ-R", "Mitsubishi Q", "MELSEC-Q"):
            self.assertEqual(parse_address("X10", vendor)["byte_offset"], 2, vendor)
        for vendor, address, byte, bit in (
                ("XD5", "FD020", 40, None), ("XC3", "SM10", 1, 2), ("XD5", "S10", 1, 2),
                ("XC3", "T9", 1, 1), ("XD5", "C2", 0, 2), ("XC3", "TD12", 24, None),
                ("iQ-R", "B1A", 3, 2), ("三菱", "R15.7", 30, 7), ("Q06UDV", "ZR10", 20, None),
                ("iQ-F", "SD20", 40, None), ("三菱", "SM13", 1, 5), ("", "FD18", 36, None)):
            with self.subTest(vendor=vendor, address=address):
                info = parse_address(address, vendor)
                self.assertEqual((info["byte_offset"], info["bit_offset"]), (byte, bit))

    def test_iec_locations_preserve_rack_slot_and_channel(self):
        for address, expected in (("%IX01.02.03", "%IX1.2.3"), ("%QW2.4", "%QW2.4"),
                                  ("%MD1.2.3.4", "%MD1.2.3.4")):
            location = parse_address(address, "IEC 61131-3")
            self.assertEqual(location["logical_address"], expected)
            self.assertIsNone(location["byte_offset"])
            self.assertEqual(parse_address(address), location)
        self.assertEqual(parse_address("%IX10", "codesys"), parse_address("%IX1.2", "iec"))
        self.assertEqual(parse_address("%MW8", "iec")["byte_offset"], 16)
        self.assertEqual(parse_address("%MW8")["byte_offset"], 8)

    def test_type_and_permission_aliases(self):
        for name, expected in (
                ("布尔型", "Bool"), ("有符号16位整数", "Int16"), ("16位无符号整型", "UInt16"),
                ("REAL32", "Float32"), ("32 位浮点数", "Float32"), ("FP64", "Float64"),
                ("uint32_t", "UInt32"), ("U64", "UInt64"), ("I8", "Int8"), ("DT", "DateTime"),
                ("LTIME_OF_DAY", "Time"), ("WORD32", "DWord"), ("BIT", "Bool")):
            self.assertEqual(type_info(name)[0], expected, name)
        self.assertEqual(type_info("VARCHAR(80)"), ("String", 3, 80))
        self.assertEqual(type_info("WCHAR"), ("WString", 3, 1))
        self.assertEqual(type_info("WSTRING[254]"), ("WString", 3, 254))
        self.assertEqual(type_info("CHAR"), ("String", 3, 1))
        for value, expected in ((0, "NONE"), ("1", "RO"), ("2", "WO"), (3, "RW"), ("public", "RW"),
                                ("Full access", "RW"), ("可读/可写", "RW"), ("R+W", "RW"),
                                ("read-only", "RO"), ("Write Only", "WO"), ("no access", "NONE")):
            self.assertEqual(access_mode(value), expected, value)


class PointLists(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "input.csv"
        self.adapter = TabularPlcAdapter()

    def collect(self, data, **filters):
        self.source.write_text(data, encoding="utf-8")
        binding = BindingConfig(plc_platform="tabular_plc", plc_project_path=str(self.source), plc_filter=filters)
        return self.adapter.collect(binding)

    def test_modbus_base_from_filter_and_row_override(self):
        data = ("CPU,Name,Address,Address Base,Access,Byte Order\n"
                "Line,Enable,40000.5,,RW,AB\n"
                "Line,Trip,IR12.1,1,RW,BA\n"
                "Line,Value,HR100,,Public,Word Swap\n")
        for filters in (dict(modbus_base=0), dict(modbus_zero_based=True), dict(zero_based=True)):
            tags = self.collect(data, **filters)
            self.assertEqual([t.logical_address for t in tags], ["40001.5", "30012.1", "40101"])
            self.assertEqual([t.byte_order for t in tags], ["big", "little", "CDAB"])
            self.assertEqual([t.canonical_type for t in tags], ["Bool", "Bool", "Word"])
            self.assertEqual([t.access for t in tags], ["RW", "RO", "RW"])
            cpu, = inspect_tabular_cpus(self.source, plc_filter=filters)
            self.assertIn("3 个标签", cpu["summary"])

    def test_brand_aliases_pass_through_without_fabricated_offsets(self):
        samples = [
            ("欧姆龙", "CIO100.02", "omron"), ("台达", "D120", "delta"), ("汇川", "GVL.温度", "inovance"),
            ("Allen-Bradley", "Local:1:I.Data.0", "ab"), ("松下", "DT500", "panasonic"),
            ("施耐德", "%MW1", "schneider"), ("Custom XYZ", "Machine 1/Status[3]", "customxyz"),
        ]
        data = "品牌,名称,PLC地址,类型,读写方式\n" + "".join(
            f"{brand},Data{index},{addr},UInt16,RO\n" for index, (brand, addr, _) in enumerate(samples))
        tags = self.collect(data)
        self.assertEqual([tag.logical_address for tag in tags], [addr for _, addr, _ in samples])
        for tag, (_, _, family) in zip(tags, samples, strict=True):
            self.assertEqual(tag.container_kind, family + "_table")
            self.assertIsNone(tag.byte_offset)
            self.assertIsNone(tag.bit_offset)
            self.assertIsNone(tag.byte_order)
        chosen, = self.collect(data, include_vendors=["AB"])
        self.assertEqual(chosen.logical_address, "Local:1:I.Data.0")

    def test_brand_model_combinations_select_address_family(self):
        samples = [("三菱电机 FX3U", "X10", "mitsubishi", 1), ("MELSEC iQ-F", "X10", "mitsubishi", 1),
                   ("R04CPU", "X10", "mitsubishi", 2), ("XDH-60", "X10", "xinje", 1),
                   ("CPU1215C", "IW8", "siemens", 8), ("A-B CompactLogix", "Local:1:O.Data", "ab", None),
                   ("CJ2M", "CIO1.2", "omron", None), ("NX102", "State", "omron", None),
                   ("FP-XH", "DT1", "panasonic", None), ("TM241", "%MW1", "schneider", None),
                   ("Modicon M340", "%MW2", "schneider", None), ("Easy521", "Main.Val", "inovance", None)]
        data = "点位编号,品牌型号,点位地址,点位类型\n" + "".join(
            f"P{i},{brand},{address},BOOL\n" for i, (brand, address, _, _) in enumerate(samples))
        tags = self.collect(data)
        for tag, (_, address, family, offset) in zip(tags, samples, strict=True):
            self.assertEqual((tag.container_kind, tag.byte_offset), (family + "_table", offset))
            if offset is None:
                self.assertEqual((tag.logical_address, tag.bit_offset, tag.byte_order), (address, None, None))
        self.assertEqual([t.symbolic_path for t in self.collect(data, include_vendors=["Omron"])], ["P6", "P7"])

    def test_model_col_vendor_inference_read_only_and_byte_order(self):
        tags = self.collect(
            "名称,设备型号,地址,读写方式,字序\n"
            "Enable,200SMART,SM0.0,读写,大端序\n"
            "Analog,1200,AIW10,可读可写,MSB First\n"
            "Input,1500,PIW128,RW,1234\n"
            "Data,,SD0,RW,小端序\n"
            "Memory,XD5,FD10,RW,交换字节\n"
            "State,XC3,SM11,RW,LSB\n"
            "Digital,Q06UDV,X10,只读,BA\n"
            "Output,iQ-F,Y10,只写,4321\n")
        self.assertEqual(self.adapter.last_receipt["vendor_counts"], {"siemens": 3, "mitsubishi": 3, "xinje": 2})
        self.assertEqual([t.byte_order for t in tags], ["big", "big", "ABCD", "little", "BADC", "little", "little", "DCBA"])
        self.assertEqual([t.access for t in tags], ["RW", "RO", "RO", "RW", "RW", "RW", "RO", "WO"])
        self.assertEqual([t.byte_offset for t in tags], [0, 10, 128, 0, 20, 1, 2, 1])
        self.assertEqual(tags[3].container_kind, "mitsubishi_table")
        self.assertEqual(tags[4].canonical_type, "Word")

    def test_filters_discovery_and_collection_use_same_rules(self):
        data = ("CPU,Name,Group,Address,Model,Type\n"
                "First,Pump,Machine,DB1.DBW0,1200,UINT\n"
                "First,Pump,Unused,DB1.DBX0.8,1200,BOOL\n"
                "First,Probe,Machine,DB2.DBW0,1500,VendorType\n"
                "Second,Pump,Machine,X10,XC3,BOOL\n")
        filters = dict(include_cpus="FIRST", include_groups="Machine", only_eligible=True,
                       include_vendors="S7-1200", prefix="P")
        tag, = self.collect(data, **filters)
        self.assertEqual(tag.symbolic_path, "Machine.Pump")
        self.assertEqual(self.adapter.last_receipt["filtered_count"], 2)
        cpu, = inspect_tabular_cpus(self.source, plc_filter=filters)
        self.assertEqual((cpu["name"], cpu["db_count"], cpu["tag_table_count"]), ("First", 1, 1))
        self.assertIn("1 个标签", cpu["summary"])

    def test_persist_filtered_points_as_excluded_for_reconciliation(self):
        self.adapter = TabularPlcAdapter(retain_filtered=True)
        tags = self.collect("Name,Vendor,Address\nFirst,Q06UDV,SD1\nSecond,XD5,FD2\n",
                            include_vendors="XC3", eligible_only=True)
        self.assertEqual([t.eligibility for t in tags], ["excluded", "eligible"])
        self.assertIn("binding_filter", tags[0].exclusion_reasons)
