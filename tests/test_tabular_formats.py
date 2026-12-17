"""In-memory Excel and text exports. No Excel installation or external files."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from engine.adapters.plc.tabular_plc import TabularPlcAdapter, inspect_tabular_cpus
from engine.ir.models import BindingConfig


def binding(path, cpu="", **filters):
    return BindingConfig(plc_platform="tabular_plc", plc_project_path=str(path),
                         plc_cpu=cpu, plc_filter=filters)


def worksheet(xml, extra=""):
    return "<worksheet><sheetData>" + xml + "</sheetData>" + extra + "</worksheet>"


def inline(text, ref=""):
    position = f' r="{ref}"' if ref else ""
    return f'<c{position} t="inlineStr"><is><t>{text}</t></is></c>'


def row(*cells):
    return "<row>" + "".join(cells) + "</row>"


class TabularFormats(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.reader = TabularPlcAdapter()

    def test_text_decoding_and_header_based_delimiter(self):
        for encoding, label, suffix, sep, name in (
                ("utf-16", "utf-16", ".txt", ";", "液位"),
                ("utf-16-le", "utf-16-le", ".CSV", "\t", "Давление"),
                ("utf-16-be", "utf-16-be", ".tsv", ",", "Έλεγχος"),
                ("utf-8-sig", "utf-8-sig", ".TXT", "\t", "搬送"),
                ("gb18030", "gb18030", ".csv", ";", "测点𠀀"),
                ("cp1252", "cp1252", ".txt", ";", "Température"),
                ("cp1252", "cp1252", ".csv", ",", "Café")):
            with self.subTest(encoding=encoding, name=name):
                path = self.root / ("list" + suffix)
                text = "report, maintenance, copy\n" * 45
                text += sep.join(["Station", "Point Name", "Register Address", "Data Format", "Notes"]) + "\n"
                text += sep.join(["Left", name, "40001", "U16", '"value, in\nunits"']) + "\n"
                path.write_bytes(text.encode(encoding))
                tag, = self.reader.collect(binding(path))
                receipt = self.reader.last_receipt
                self.assertEqual((receipt["encoding"], receipt["delimiter"], receipt["header_row"]),
                                 (label, sep, 46))
                self.assertEqual((tag.symbolic_path, tag.comment), (name, "value, in\nunits"))
                self.assertEqual((tag.canonical_type, tag.logical_address), ("UInt16", "40001"))
                cpu, = inspect_tabular_cpus(path)
                self.assertEqual(cpu["name"], "Left")

    def test_bilingual_headers_translation_priority_and_reordered_sections(self):
        path = self.root / "points.txt"
        path.write_text("CPU/PLC;信号名称 / Signal Name;PLC 地址 (Address);数据类型 Data Type;读/写 (R/W);"
                        "数据字节序;描述(Description);Comment [de-DE];注释(zh_CN)\n"
                        "Unit;Speed;40001;32-bit float;读写 (R/W);大端 (ABCD);Speed;Drehzahl;转速\n"
                        ";Level;40003;UINT;RO;字交换 (CDAB);Level;;\n"
                        "Address/地址;Controller ID;Data Point Name;IEC Data Type;Access Level;功能注释\n"
                        "40004.0;Unit;Run;BIT;只读 (R);Running\n", encoding="utf-8")
        cpu, = inspect_tabular_cpus(path)
        self.assertEqual(cpu["name"], "Unit")
        self.assertIn("3 个标签", cpu["summary"])
        first, second, third = self.reader.collect(binding(path, comment_language_priority=["de", "zh"]))
        self.assertEqual((first.symbolic_path, first.comment, first.byte_order, first.access),
                         ("Speed", "Drehzahl", "ABCD", "RW"))
        self.assertEqual(first.comments_by_locale, {"de-DE": "Drehzahl", "zh_CN": "转速"})
        self.assertEqual((second.comment, second.byte_order), ("Level", "CDAB"))
        self.assertEqual((third.symbolic_path, third.bit_offset, third.access, third.comment),
                         ("Run", 0, "RO", "Running"))
        self.assertEqual(self.reader.collect(binding(path))[0].comment, "转速")

    def test_merged_cpu_can_start_on_a_section_title(self):
        path = self.root / "merge.xlsx"
        with ZipFile(path, "w") as book:
            book.writestr("xl/worksheets/sheet1.xml", worksheet(
                row(inline("Controller"), inline("PLC Tag Name"), inline("Memory Location")) +
                row(inline("Unit-1"), inline("Inputs")) +
                row(inline("Start", "B3"), inline("X10")) +
                row(inline("Stop", "B4"), inline("X11")),
                '<mergeCells><mergeCell ref="A2:A4"/></mergeCells>'))
        cpu, = inspect_tabular_cpus(path, plc_filter={"fill_down_cpu": False})
        self.assertEqual(cpu["name"], "Unit-1")
        tags = self.reader.collect(binding(path, "Unit-1", fill_down_cpu=False))
        self.assertEqual([t.symbolic_path for t in tags], ["Start", "Stop"])

    def test_section_spacers_repeated_headers_and_alias_priority(self):
        path = self.root / "points.txt"
        header = "站点;信号名称;软元件地址;变量地址;变量类型;备注;描述;说明;设备品牌;设备型号\n"
        path.write_text("sep=;\n" + header + "输入信号\n"
                        "Station-A;Ready;X10;;BOOL;信号;输入;输入;三菱;FX5U\n"
                        ";;;;;输出信号\n"
                        ";Pump;Y10;Y010;BIT;;;泵;三菱;FX5U\n" + header +
                        "Station-B;Run;;Y10;BIT;输出;;;三菱;Q06UDV\n", encoding="utf-8")
        self.assertEqual([cpu["name"] for cpu in inspect_tabular_cpus(path)], ["Station-A", "Station-B"])
        tags = self.reader.collect(binding(path, "STATION-a"))
        self.assertEqual([(t.symbolic_path, t.byte_offset, t.comment) for t in tags],
                         [("Ready", 1, "输入\n信号"), ("Pump", 1, "泵")])
        other, = self.reader.collect(binding(path, include_cpus=["station-b"]))
        self.assertEqual((other.byte_offset, other.comment), (2, "输出"))

    def test_liberal_quoting_encoding_override_and_excel_owner_file(self):
        path = self.root / "line.csv"
        path.write_bytes('Name,Address,Comment\nRun,MW2,"Müller" extra\n'.encode("cp1252"))
        (self.root / "~$line.XLSX").write_bytes(b"not a workbook")
        (self.root / "~$line.xlsm").write_bytes(b"owner")
        tag, = self.reader.collect(binding(path, encoding="cp1252"), raw_root=self.root)
        self.assertEqual(tag.comment, "Müller extra")
        self.assertEqual(inspect_tabular_cpus(self.root)[0]["name"], "line")
        with self.assertRaisesRegex(ValueError, "table file"):
            self.reader.collect(binding(self.root / "~$line.XLSX"))

    def workbook(self):
        path = self.root / "tables.XLSM"
        with ZipFile(path, "w") as book:
            book.writestr("XL/Workbook.XML", """<workbook xmlns:r="urn:relationships"><sheets>
                <sheet name="Overview" r:id="info"/><sheet name="Line A" r:id="left"/>
                <sheet name="Line B" r:id="right"/></sheets></workbook>""")
            book.writestr("xl/_RELS/Workbook.xml.RELS", """<Relationships>
                <Relationship Id="right" Type="urn/excel/worksheet" Target="/XL/WORKSHEETS/signals.XML"/>
                <Relationship Id="info" Type="urn/excel/worksheet" Target="worksheets/cover.xml"/>
                <Relationship Id="left" Type="urn/excel/worksheet" Target="worksheets/sparse%20rows.xml"/>
                <Relationship Id="strings" Type="urn/excel/sharedStrings" Target="Strings.XML"/>
                <Relationship Id="macro" Type="urn/excel/vbaProject" Target="vbaProject.bin"/>
                </Relationships>""")
            book.writestr("xl/Strings.xml", "<sst><si><r><t>Con</t></r><r><t>troller</t></r></si></sst>")
            book.writestr("xl/vbaProject.bin", b"ignored binary data")
            book.writestr("xl/worksheets/cover.xml", worksheet(row(inline("Instructions"))))
            book.writestr("xl/worksheets/sheet1.xml", "orphan part must not be parsed")
            book.writestr("xl/worksheets/Sparse Rows.xml", worksheet(
                row('<c r="A45" t="s"><v>0</v></c>', inline("Tag"), inline("Type"), inline("Address", "AA45"),
                    inline("Notes"), inline("Cost")) +
                row(inline("CPU-01"), inline("Start"), inline("Bool"),
                    '<c r="AA46" t="str"><f>CONCAT("M","1")</f><v>M1</v></c>',
                    '<c t="str"><f>UPPER("a")</f><v>A</v></c>', '<c><f>1+1</f></c>') +
                row(inline("Stop", "B48"), inline("Bool"), inline("M2", "AA48"),
                    '<c t="e"><v>#REF!</v></c>', '<c t="e"><f>1/0</f><v>#DIV/0!</v></c>'),
                '<mergeCells><mergeCell ref="A46:A48"/></mergeCells>'))
            book.writestr("xl/worksheets/signals.xml", worksheet(
                row(inline("Register"), inline("PLC Name"), inline("Signal")) +
                row("<c><f>40000+1</f><v>40001.0</v></c>", inline("CPU-02"), inline("Level"))))
        return path

    def test_relationship_order_case_shared_strings_cached_values_and_cpu_merges(self):
        path = self.workbook()
        cpus = inspect_tabular_cpus(path)
        self.assertEqual([cpu["name"] for cpu in cpus], ["CPU-01", "CPU-02"])
        self.assertIn("2 个标签", cpus[0]["summary"])
        with self.assertRaisesRegex(ValueError, "CPU-01.*CPU-02"):
            self.reader.collect(binding(path))
        first, second = self.reader.collect(binding(path, "cpu-01"))
        self.assertEqual((first.symbolic_path, first.logical_address, first.comment), ("Start", "M1", "A"))
        self.assertEqual((second.symbolic_path, second.logical_address, second.comment_available),
                         ("Stop", "M2", False))
        receipt = self.reader.last_receipt
        self.assertEqual(receipt["header_rows"], {"Line A": 45, "Line B": 1})
        self.assertEqual([d["code"] for d in receipt["diagnostics"]],
                         ["sheet_without_header", "ambiguous_vendor", "uncached_cell", "ambiguous_vendor"])
        self.assertEqual(receipt["diagnostics"][2]["row"], 48)
        last, = self.reader.collect(binding(path, "CPU-02"))
        self.assertEqual((last.symbolic_path, last.logical_address), ("Level", "40001"))

    def test_sheet_selection_and_cpu_discovery_consistency(self):
        path = self.workbook()
        filters = dict(include_sheets=["line a", "LINE B"], exclude_sheets=["Line A"], sheet_as_group=True)
        cpu, = inspect_tabular_cpus(path, plc_filter=filters)
        tag, = self.reader.collect(binding(path, **filters))
        self.assertEqual(cpu["name"], "CPU-02")
        self.assertEqual(self.reader.last_receipt["resolved_cpu"], cpu["name"])
        self.assertEqual(tag.symbolic_path, "Line B.Level")
        self.assertIn("Line B", cpu["summary"])

    def test_unavailable_address_formula_is_diagnosed_without_evaluation(self):
        path = self.root / "missing.xlsx"
        with ZipFile(path, "w") as book:
            book.writestr("xl/worksheets/points.xml", worksheet(
                row(inline("Name"), inline("Address")) + row(inline("Bad"), "<c><f>2+1</f></c>") +
                row(inline("Good"), inline("D2"))))
        review = TabularPlcAdapter(strict=False)
        tag, = review.collect(binding(path))
        self.assertEqual(tag.symbolic_path, "Good")
        problem, warning = review.last_receipt["diagnostics"]
        self.assertEqual(warning["code"], "ambiguous_vendor")
        self.assertEqual((problem["sheet"], problem["row"], problem["code"]), ("points", 2, "invalid_address"))
        self.assertIn("cached", problem["message"])

    def test_archive_references_never_escape_or_execute(self):
        path = self.root / "invalid.xlsx"
        for target in ("../../outside.xml", "http://invalid.test/data.xml", "%2e%2e/%2e%2e/not-a-sheet"):
            with self.subTest(target=target):
                with ZipFile(path, "w") as book:
                    book.writestr("xl/workbook.xml", "<workbook/>")
                    book.writestr("xl/_rels/workbook.xml.rels",
                                  f'<Relationships><Relationship Id="s" Target="{target}"/></Relationships>')
                with self.assertRaisesRegex(ValueError, "relationship"):
                    self.reader.collect(binding(path))

    def test_archive_duplicate_casefolded_parts_rejected(self):
        path = self.root / "ambiguous.xlsx"
        with ZipFile(path, "w") as book:
            for part in ("XL/worksheets/tag.xml", "xl/Worksheets/Tag.xml"):
                book.writestr(part, worksheet(row(inline("Address")) + row(inline("D1"))))
        with self.assertRaisesRegex(ValueError, "Duplicate OOXML"):
            self.reader.collect(binding(path))
