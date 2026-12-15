"""Detached SimaticML arrays: a member's spelling does not define its IEC type."""
from pathlib import Path
import tempfile
import unittest

from engine.adapters.plc.tia_portal import TiaPortalAdapter
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig


class StructArrayTypes(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.raw = root / "raw"
        self.db = self.raw / "db/数据块_1.xml"
        self.udt = self.raw / "types/用户数据类型_1.xml"
        for file in (self.db, self.udt):
            file.parent.mkdir(parents=True)
        ledger = RegistryDB(root / "ledger.sqlite3")
        self.addCleanup(ledger.close)
        self.binding = ledger.save_binding(BindingConfig(plc_cpu="G2_PLC_1"))
        self.adapter = TiaPortalAdapter(ledger)

    @staticmethod
    def write_xml(file, kind, section, members):
        file.write_text(f"""<Document>
          <DocumentInfo><ExportSetting>WithDefaults</ExportSetting></DocumentInfo>
          <{kind} ID="0"><AttributeList><Interface>
            <Sections xmlns="http://www.siemens.com/automation/Openness/SW/Interface/v5">
              <Section Name="{section}">{members}</Section>
            </Sections>
          </Interface><Name>{file.stem}</Name></AttributeList></{kind}>
        </Document>""", encoding="utf-8")

    def export(self, *, mixed, inline=False):
        fields = [("int", "Int"), ("bool", "Bool"), ("real", "Real")]
        members = "".join(f'<Member Name="{n}" Datatype="{t if mixed else "Bool"}" />'
                          for n, t in fields)
        datatype = "Struct"
        if not inline:
            self.write_xml(self.udt, "SW.Types.PlcStruct", "None", members)
            datatype = "&quot;用户数据类型_1&quot;"
            members = f'<Sections><Section Name="None">{members}</Section></Sections>'
        self.write_xml(self.db, "SW.Blocks.GlobalDB", "Static",
                       f'<Member Name="Static_9" Datatype="Array[0..1] of {datatype}" '
                       f'ExternalAccessible="true" ExternalWritable="true" ExternalVisible="true">'
                       f'{members}</Member>')

    def check_types(self, *, mixed):
        tags = self.adapter.collect(self.binding, raw_root=self.raw)
        boolean = ("BOOL", "Bool", 1)
        fields = {"int": ("INT", "Int16", 2), "bool": boolean, "real": ("REAL", "Float32", 2)}
        self.assertEqual(len(tags), 6)
        self.assertEqual({t.symbolic_path: (t.iec_type, t.canonical_type, t.mcgs_kind) for t in tags},
                         {f"数据块_1.Static_9[{i}].{name}": value if mixed else boolean
                          for i in (0, 1) for name, value in fields.items()})

    def test_udt_array_uses_declared_types_even_when_names_are_int_and_real(self):
        self.export(mixed=False)
        self.check_types(mixed=False)
        self.export(mixed=True)
        self.check_types(mixed=True)
        self.assertFalse(self.adapter.last_receipt["ir_cache_hit"])
        self.check_types(mixed=True)
        self.assertTrue(self.adapter.last_receipt["ir_cache_hit"])

    def test_inline_struct_array_keeps_distinct_iec_types_at_both_indices(self):
        self.export(mixed=True, inline=True)
        self.check_types(mixed=True)
