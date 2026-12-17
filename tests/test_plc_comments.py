"""PLC comment extraction from detached files and an isolated iFA RPC stub."""
import csv
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from zipfile import ZipFile

from engine.adapters.plc.codesys_plcopen import CodesysPlcopenAdapter
from engine.adapters.plc.inovance_ifa import InovanceIfaAdapter, _plcopen_comments
from engine.adapters.plc.tabular_plc import TabularPlcAdapter
from engine.adapters.plc.tia_portal import TiaPortalAdapter
from engine.adapters.plc.variable_comments import localized_comment
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig


FIXTURES = Path(__file__).resolve().parent / "fixtures"
IFA = FIXTURES / "ifa/raw"


def by_path(tags):
    return {t.symbolic_path: t for t in tags}


class PlcComments(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_nonempty_locale_order_and_normalization(self):
        values = {"es": "primero", "en-US": "Us", "ZH_tw": "  繁體\r\n第二行 ",
                  "zh-CN": "首选\r第二行  "}
        for expected in ("首选\n第二行", "繁體\n第二行", "Us", "primero", ""):
            selected, normalized = localized_comment(values)
            self.assertEqual(selected, expected)
            if expected:
                key = next(k for k, v in normalized.items() if v == expected)
                values[key] = "   "

    def test_simaticml_struct_array_udt_tags_and_cache(self):
        raw = self.work / "raw"
        for folder in ("db", "tag_tables", "types"):
            shutil.copytree(FIXTURES / folder, raw / folder)
        shutil.copyfile(FIXTURES / "tag_attributes.json", raw / "tag_attributes.json")
        dbfile = raw / "db/DB_工艺.xml"
        extra = """
          <Member Name="数组" Datatype="Array[1..2] of Int">
            <Comment><MultiLanguageText Lang="en-US">English</MultiLanguageText>
              <MultiLanguageText Lang="zh-TW"> 繁體&#13;&#10;注釋 </MultiLanguageText></Comment>
            <Subelement Path="2"><Comment>
              <MultiLanguageText Lang="zh-CN">第二项</MultiLanguageText></Comment></Subelement>
          </Member>
          <Member Name="结构" Datatype="Struct">
            <Member Name="值" Datatype="Int">
              <Comment><MultiLanguageText Lang="zh-CN">结构成员</MultiLanguageText></Comment>
            </Member>
          </Member>"""
        dbfile.write_text(dbfile.read_text("utf-8").replace("</Section>", extra + "</Section>"), "utf-8")
        table = raw / "tag_tables/默认变量表.xml"
        table.write_text(table.read_text("utf-8").replace(
            '<MultilingualText ID="2"', """
            <MultilingualText CompositionName="Title"><ObjectList><MultilingualTextItem>
              <AttributeList><Culture>zh-CN</Culture><Text>标题</Text></AttributeList>
            </MultilingualTextItem></ObjectList></MultilingualText>
            <MultilingualText ID="2" """).replace(
            '<MultilingualTextItem ID="3"', """
            <MultilingualTextItem><AttributeList><Culture>en-US</Culture><Text/></AttributeList>
            </MultilingualTextItem><MultilingualTextItem ID="3" """), "utf-8")
        ledger = RegistryDB(self.work / "state.sqlite3")
        self.addCleanup(ledger.close)
        binding = ledger.save_binding(BindingConfig())
        adapter = TiaPortalAdapter(ledger)

        def collect():
            return by_path(adapter.collect(binding, raw_root=raw))

        tags = collect()
        for suffix, expected in (("数组[1]", "繁體\n注釋"), ("数组[2]", "第二项"),
                                 ("结构.值", "结构成员"), ("温区[1].温度", "实测温度"),
                                 ("温区[2].温度", "实测温度"), ("启动", "启动信号")):
            matches = [t for k, t in tags.items() if k.endswith("." + suffix) or k == suffix]
            self.assertEqual(len(matches), 1, (suffix, list(tags)))
            found, = matches
            self.assertEqual(found.comment, expected)
        collect()
        self.assertTrue(adapter.last_receipt["ir_cache_hit"])
        table.write_text(table.read_text("utf-8").replace("启动信号", ""), "utf-8")
        cleared, = [t for k, t in collect().items() if k.endswith(".启动") or k == "启动"]
        self.assertFalse(adapter.last_receipt["ir_cache_hit"])
        self.assertEqual(cleared.comment, "")
        self.assertTrue(cleared.comment_available)

    def test_csv_no_column_blank_and_multiline(self):
        src = self.work / "points.csv"
        adapter = TabularPlcAdapter()
        binding = BindingConfig(plc_platform="tabular_plc", plc_project_path=str(src))
        for comment in (None, "", '   管道/"A"\r\n第二行  '):
            with src.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["变量名", "数据类型", "地址"] + ([] if comment is None else ["注释"]))
                writer.writerow(["Enable", "BOOL", "DB10.DBX0.1"] + ([] if comment is None else [comment]))
            tag, = adapter.collect(binding)
            self.assertEqual(tag.comment_available, comment is not None)
            self.assertEqual(tag.comment, '管道/"A"\n第二行' if comment else "")

    def test_xlsx_excel_escaped_cr_and_literal(self):
        src = self.work / "points.xlsx"
        def cells(values):
            return "<row>" + "".join(f'<c t="inlineStr"><is><t>{v}</t></is></c>' for v in values) + "</row>"

        with ZipFile(src, "w") as archive:
            archive.writestr("xl/worksheets/sheet1.xml", "<worksheet><sheetData>" +
                             cells(["变量名", "数据类型", "地址", "注释"]) +
                             cells(["Enable", "BOOL", "DB10.DBX0.1", "标题_x000D_&#10;文本_x005F_x000D_"]) +
                             "</sheetData></worksheet>")
        tag, = TabularPlcAdapter().collect(BindingConfig(plc_platform="tabular_plc", plc_project_path=str(src)))
        self.assertEqual(tag.comment, "标题\n文本_x000D_")
        self.assertTrue(tag.comment_available)

    def test_codesys_tc6_xhtml_explicit_empty_and_inheritance(self):
        src = self.work / "tc6.xml"
        xml = (FIXTURES / "generic_plc/tc6.xml").read_text("utf-8").replace(
            "电机运行", "电机<xhtml:b>运</xhtml:b>行<xhtml:br/>第二行</xhtml:p><xhtml:p>第三行")
        xml = xml.replace("<type><wstring length=\"24\"/></type>", "<type><wstring length=\"24\"/></type><documentation/>")
        src.write_text(xml, "utf-8")
        tags = by_path(CodesysPlcopenAdapter().collect(
            BindingConfig(plc_platform="codesys_plcopen", plc_project_path=str(src))))
        self.assertEqual(tags["GVL.Motors[1].State.Running"].comment, "电机运行\n第二行\n第三行")
        self.assertEqual(tags["GVL.Motors[2].State.Speed"].comment, "输送电机")
        self.assertEqual(tags["GVL.Motors[2].Label"].comment, "")
        self.assertTrue(tags["GVL.Motors[2].Label"].comment_available)
        self.assertFalse(tags["GVL.Ready"].comment_available)

    def test_codesys_symbolconfiguration_member_node_and_missing(self):
        src = FIXTURES / "generic_plc/codesys.xml"
        tags = by_path(CodesysPlcopenAdapter().collect(
            BindingConfig(plc_platform="codesys_plcopen", plc_project_path=str(src))))
        self.assertEqual(tags["Application.GVL.Motors[0].Speed"].comment, "实时转速")
        self.assertEqual(tags["Application.GVL.Title"].comment, "班次")
        self.assertFalse(tags["Application.GVL.Trigger"].comment_available)

    def test_ifa_freetag_xml_empty_missing_and_array(self):
        src = self.work / "plc_symbols.xml"
        src.write_text((IFA / src.name).read_text("utf-8").replace(
            'name="温度"', 'name="温度" comment=""').replace(
            'name="温区"', 'name="温区" Comment=" 温区&#13;&#10;反馈 "'), "utf-8")
        adapter = InovanceIfaAdapter(cache_root=self.work / "cache")
        tags = by_path(adapter.collect(BindingConfig(plc_platform="inovance_ifa"), raw_root=src))
        self.assertFalse(tags["Application.触摸屏保持.启动"].comment_available)
        self.assertTrue(tags["Application.触摸屏保持.温度"].comment_available)
        self.assertEqual(tags["Application.触摸屏保持.温度"].comment, "")
        self.assertEqual(tags["Application.触摸屏保持.温区[1]"].comment, "温区\n反馈")

    def test_ifa_manifest_comments(self):
        src = self.work / "plc_tags_manifest.json"
        data = json.loads((IFA / src.name).read_text("utf-8"))
        first = data["tags"][0]
        first.pop("comment", None)
        first["comments_by_locale"] = {"de": "A", "en-US": "B", "zh-Hant": "  中文\r\n说明 "}
        src.write_text(json.dumps(data), "utf-8")
        adapter = InovanceIfaAdapter(cache_root=self.work / "cache")
        tags = by_path(adapter.collect(BindingConfig(plc_platform="inovance_ifa"), raw_root=src))
        self.assertEqual(tags[first["plc_tag"]].comment, "中文\n说明")

    def test_ifa_plcopen_nested_struct_array(self):
        xml = """<project><types><dataTypes><dataType name="Zone"><baseType><struct>
            <variable name="PV"><type><REAL/></type><documentation> 实测温度 </documentation></variable>
            </struct></baseType></dataType></dataTypes></types>
            <addData><data><globalVars name="GVL">
            <variable name="Zones"><type><array><baseType><derived name="Zone"/></baseType></array></type>
            <documentation>温区</documentation></variable></globalVars></data></addData></project>"""
        data = {"tags": [{"gvl": "GVL", "plc_tag": "Application.GVL.Zones[5].PV"}]}
        _plcopen_comments(StringIO(xml), data)
        self.assertEqual(data["tags"][0]["comment"], "实测温度")

    def test_ifa_offline_plcopen_matches_manifest_and_reparse_after_clear(self):
        src = self.work / "plcopen.xml"
        shutil.copyfile(IFA / src.name, src)
        adapter = InovanceIfaAdapter(cache_root=self.work / "cache")
        binding = BindingConfig(plc_platform="inovance_ifa")
        original = adapter.collect(binding, raw_root=IFA / "plc_tags_manifest.json")
        exported = adapter.collect(binding, raw_root=src)
        self.assertEqual([t.content_hash for t in exported], [t.content_hash for t in original])
        src.write_text(src.read_text("utf-8").replace("实测温度", ""), "utf-8")
        changed = by_path(adapter.collect(binding, raw_root=src, baseline_tags=original))
        self.assertTrue(changed["Application.触摸屏保持.温度"].comment_available)
        self.assertEqual(changed["Application.触摸屏保持.温度"].comment, "")
        self.assertEqual(adapter.last_receipt["reused_count"], 0)

    def test_ifa_single_openapi_response_keeps_documentation_without_second_rpc(self):
        def isolated_export(command, **kwargs):
            # Exercise the installed CLI parser/exporter in isolation. All RPCs are tests.
            hook = command.index("-c") + 1
            bootstrap = command[hook]
            marker = "raise SystemExit(_export_live(plc_export_tags,sys.argv[1:]))"
            self.assertIn(marker, bootstrap)
            command[hook] = bootstrap.replace(marker, """
import json
from pathlib import Path
calls = []
def stub(tool, args, addr):
    calls.append(args[0])
    if args == ['devices']:
        return json.dumps({'data':[{'Identity':'PLC-1', 'Name':'PLC_1'}]})
    assert args[:2] == ['call', 'GetPlcNodeItemsToXml']
    return json.dumps({'data': Path(%r).read_text('utf-8')})
plc_export_tags._run_ifa_cli = stub
code = _export_live(plc_export_tags,sys.argv[1:])
assert calls == ['devices', 'call']
raise SystemExit(code)
""" % str(IFA / "plcopen.xml"))
            return subprocess.run(command, **kwargs)

        from tests.test_ifa_sources import synthetic_ifa_tool
        adapter = InovanceIfaAdapter(cache_root=self.work / "cache", ifa_tool=synthetic_ifa_tool(self, self.work),
                                     runner=isolated_export)
        binding = BindingConfig(plc_platform="inovance_ifa", plc_filter={"ifa_mode": "openapi"})
        tags = by_path(adapter.collect(binding))
        self.assertEqual(tags["Application.触摸屏保持.温度"].comment, "实测温度")
        self.assertFalse(tags["Application.触摸屏保持.启动"].comment_available)
        self.assertFalse(list((self.work / "cache").rglob("plcopen.xml")))
