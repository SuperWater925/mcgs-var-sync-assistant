"""Synthetic detached TIA permissions, from XML through manifest and IR."""
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engine.adapters.plc.simaticml import SimaticML, _skill


class TiaSourcePermissions(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.xml = self.root / "signals.xml"
        self.reader = SimaticML()
        self.rules = _skill()[1]

    def read_both(self):
        tags, _, _, warnings = self.reader.read(self.root, {}, {})
        self.assertFalse(warnings)
        manifest = self.rules.build_native_manifest(self.root)
        rows = {row["plc_tag"]: row for row in manifest["tags"]}
        self.assertEqual(set(rows), {t.symbolic_path for t in tags})
        for tag in tags:
            row = rows[tag.symbolic_path]
            self.assertEqual(tag.access, "RW" if row["recommended_access"] == "readwrite" else "RO")
            self.assertEqual(tag.eligibility, row["support_status"])
            self.assertEqual(row["external_flags"], dict(ExternalAccessible=tag.external_accessible,
                                                        ExternalWritable=tag.external_writable,
                                                        ExternalVisible=tag.external_visible))
            self.assertIs(row["source_external_writable"], tag.external_writable)
            self.assertIsNone(tag.rw_dir)
        return {t.symbolic_path: t for t in tags}, rows

    def test_same_node_permission_denial_wins_in_both_orders(self):
        for attr, nested in (("true", "false"), ("false", "true"), ("true", "true")):
            with self.subTest(attribute=attr, nested=nested):
                self.xml.write_text(f"""<SW.Blocks.GlobalDB Name="DB" Number="3"><AttributeList><Interface><Sections>
                    <Section Name="Static"><Member Name="X" Datatype="Bool"
                    ExternalVisible="true" ExternalAccessible="true" ExternalWritable="{attr}">
                    <AttributeList><BooleanAttribute Name="ExternalWritable">{nested}</BooleanAttribute>
                    </AttributeList></Member></Section></Sections></Interface></AttributeList></SW.Blocks.GlobalDB>""", encoding="utf-8")
                tags, rows = self.read_both()
                writable = attr == nested == "true"
                self.assertIs(tags["DB.X"].external_writable, writable)
                self.assertEqual(tags["DB.X"].access, "RW" if writable else "RO")
                self.assertIs(rows["DB.X"]["external_flags"]["ExternalWritable"], writable)

    def test_preview_named_live_xml_is_source_and_only_guid_directory_is_pruned(self):
        folder = self.root / "db"
        folder.mkdir()
        model, _ = _skill()
        document = b'<SW.Tags.PlcTagTable Name="Signals"><SW.Tags.PlcTag Name="Run" DataTypeName="Bool"/></SW.Tags.PlcTagTable>'
        live = folder / ".preview-Live.xml"
        live.write_bytes(document)
        hidden = folder / (".preview-" + "b" * 32)
        hidden.mkdir()
        (hidden / "ignored.xml").write_bytes(b"not-xml")
        receipt = {"cache_index": {"db/" + live.name: dict(name="Signals", collection="tag_tables",
                                                             sha256=sha256(document).hexdigest())}}
        tags, *_ = self.reader.read(self.root, receipt, {})
        self.assertEqual([t.symbolic_path for t in tags], ["Run"])
        for segment in (".preview-keep", ".preview-" + "F" * 32, ".PREVIEW-" + "1" * 32):
            path = folder / segment
            path.mkdir()
            (path / "Live.xml").write_bytes(document)
            self.assertIn((path / "Live.xml"), dict(model.xml_inputs(self.root)).values())
            with self.assertRaisesRegex(ValueError, "清单|回执"):
                self.reader.read(self.root, receipt, {})

    def test_false_missing_true_and_cache_invalidation(self):
        self.xml.write_text("""<SW.Tags.PlcTagTable Name="IO">
            <SW.Tags.PlcTag Name="PV" LogicalAddress="%MW8" DataTypeName="Int"
                ExternalAccessible="true" ExternalVisible="true"/>
            </SW.Tags.PlcTagTable>""", encoding="utf-8")
        sidecar = self.root / "tag_attributes.json"
        previous = None
        for flag, access in ((False, "RO"), (None, "RO"), (True, "RW"), (None, "RO")):
            with self.subTest(flag=flag):
                attrs = {} if flag is None else {"ExternalWritable": flag}
                sidecar.write_text(json.dumps({"IO": {"PV": attrs}}), encoding="utf-8")
                tags, rows = self.read_both()
                tag = tags["PV"]
                self.assertFalse(self.reader.ir_cache_hit)
                self.assertIs(tag.external_writable, flag)
                self.assertEqual((tag.access, tag.byte_offset, tag.eligibility), (access, 8, "eligible"))
                self.assertIs(rows["PV"]["external_flag_evidence"]["ExternalWritable"][0][1], flag)
                self.assertNotEqual(previous, tag.content_hash)
                previous = tag.content_hash
                self.assertEqual(self.reader.read(self.root, {}, {})[0], [tag])
                self.assertTrue(self.reader.ir_cache_hit)

    def test_parent_denial_unknown_access_and_inputs(self):
        self.xml.write_text("""<Document>
          <SW.Tags.PlcTagTable Name="IO">
            <SW.Tags.PlcTag Name="Legacy" LogicalAddress="%MW8" DataTypeName="Int"/>
            <SW.Tags.PlcTag Name="OnlyWritable" ExternalWritable="true" DataTypeName="Bool"/>
            <SW.Tags.PlcTag Name="Input" ExternalAccessible="true" ExternalWritable="true"
                            DataTypeName="Array[0..1] of Int" LogicalAddress="%EW12:P"/>
            <SW.Tags.PlcTag Name="Output" ExternalAccessible="true" ExternalWritable="true"
                            DataTypeName="Int" LogicalAddress="%QW8"/>
            <SW.Tags.PlcTag Name="Hidden" ExternalAccessible="true" ExternalVisible="false"
                            ExternalWritable="true" DataTypeName="Bool"/>
          </SW.Tags.PlcTagTable>
          <SW.Blocks.GlobalDB Name="DB" Number="3"><AttributeList><Interface><Sections><Section Name="Static">
            <Member Name="Parent" Datatype="Struct" ExternalAccessible="true" ExternalWritable="false">
              <Member Name="Leaf" Datatype="Int" ExternalAccessible="true" ExternalWritable="true"/>
            </Member></Section></Sections></Interface></AttributeList></SW.Blocks.GlobalDB>
          </Document>""", encoding="utf-8")
        tags, rows = self.read_both()
        self.assertEqual({k for k, tag in tags.items() if tag.access == "RW"}, {"Output"})
        self.assertEqual(tags["Hidden"].eligibility, "excluded")
        self.assertIs(tags["DB.Parent.Leaf"].external_writable, False)
        self.assertIsNone(tags["Legacy"].external_writable)
        self.assertIsNone(tags["OnlyWritable"].external_accessible)
        self.assertIs(tags["OnlyWritable"].external_writable, True)
        for name in ("Input[0]", "Input[1]"):
            self.assertTrue(rows[name]["is_input"])
            self.assertEqual(rows[name]["root_logical_address"], "%EW12:P")
            self.assertEqual((tags[name].address_area, tags[name].byte_offset), ("I", None))
            self.assertIs(tags[name].external_writable, True)

    def test_legacy_manifest_cannot_promote_unknown_or_denied_ancestor(self):
        for parent in (None, False, True):
            chain = {"ExternalWritable": [["Parent", parent], ["Parent.Leaf", True]]}
            raw = dict(plc_tag="Parent.Leaf", gvl="DB", symbol_parts=["Parent", "Leaf"],
                       container_kind="global_db", source="db.xml", iec_type="INT",
                       external_flags=dict.fromkeys(self.rules.FLAGS, True), external_flag_evidence=chain,
                       recommended_access="readwrite")
            _, row = self.rules.normalize_tag(raw)
            self.assertIs(row["external_flags"]["ExternalWritable"], parent)
            self.assertIs(raw["external_flags"]["ExternalWritable"], True)
            self.assertEqual(row["external_flag_evidence"], chain)
            self.assertEqual(row["recommended_access"], "readwrite" if parent is True else "read")
            self.assertEqual(self.rules.normalize_tag(row)[1], row)
            with self.assertRaises(ValueError):
                self.rules.normalize_tag(dict(raw, external_flag_evidence={"ExternalWritable": [["X", 1]]}))

    def test_index_override_keeps_parent_denial_and_unknown_in_all_readers(self):
        scripts = Path(self.rules.__file__).parent
        with patch.object(sys, "path", [str(scripts / "native"), *sys.path]):
            from mcs_device_s7plus import _permissions, _tia_writable
        for key in ("ExternalAccessible", "ExternalWritable"):
            for parent in (False, None, True):
                attrs = {"ExternalAccessible": True, "ExternalWritable": True, key: parent}
                permissions = " ".join(f'{k}="{str(v).lower()}"' for k, v in attrs.items() if v is not None)
                self.xml.write_text(f"""<SW.Blocks.GlobalDB Name="DB" Number="3">
                  <AttributeList><Interface><Sections><Section Name="Static">
                  <Member Name="A" Datatype="Array[0..1] of Int" {permissions}>
                  <Subelement Path="0" {key}="true"/></Member>
                  </Section></Sections></Interface></AttributeList></SW.Blocks.GlobalDB>""", encoding="utf8")
                with self.subTest(key=key, parent=parent):
                    tags, rows = self.read_both()
                    row = rows["DB.A[0]"]
                    self.assertEqual([tuple(x) for x in row["external_flag_evidence"][key]],
                                     [("DB.A", parent), ("DB.A[0]", True)])
                    for tag in tags.values():
                        self.assertEqual(tag.access, "RW" if parent is True else "RO")
                    self.assertIs(row["external_flags"][key], parent)
                    # A legacy row may still claim the last override as its effective flag.
                    forged = dict(row, external_flags=dict(row["external_flags"], **{key: True}))
                    self.assertIs(_permissions(forged)[key], parent)
                    self.assertIs(_tia_writable(forged, _permissions(forged)), parent is True)
                    self.assertIs(self.rules.normalize_tag(forged)[1]["external_flags"][key], parent)

    def test_multidimensional_array_of_udt_cannot_elevate_member_or_sibling(self):
        self.xml.write_text("""<Document><DocumentInfo><ExportSetting>WithDefaults</ExportSetting></DocumentInfo>
          <SW.Types.PlcStruct Name="Motor">
            <Member Name="Locked" Datatype="Int" ExternalAccessible="true" ExternalWritable="false"/>
            <Member Name="Speed" Datatype="Int" ExternalAccessible="true" ExternalWritable="true"/>
          </SW.Types.PlcStruct>
          <SW.Blocks.GlobalDB Name="DB" Number="3"><AttributeList><Interface><Sections><Section Name="Static">
            <Member Name="A" Datatype="Array[-1..0,2..2] of &quot;Motor&quot;"
                    ExternalAccessible="true" ExternalWritable="true">
              <Subelement Path="-1, 2" ExternalWritable="false"/>
              <Member Name="Locked" Datatype="Int" ExternalAccessible="true" ExternalWritable="true"/>
            </Member>
          </Section></Sections></Interface></AttributeList></SW.Blocks.GlobalDB></Document>""", encoding="utf8")
        tags, rows = self.read_both()
        self.assertEqual([t.symbol_parts for t in tags.values() if t.access == "RW"], [["DB", "A", [0, 2], "Speed"]])
        denied = next(row for row in rows.values() if row["symbol_parts"] == ["DB", "A", [-1, 2], "Speed"])
        self.assertEqual([v for _, v in denied["external_flag_evidence"]["ExternalWritable"]], [True, False, True])

    def test_sparse_index_and_sidecar_cannot_override_denied_xml_or_unknown_index(self):
        self.xml.write_text("""<SW.Tags.PlcTagTable Name="IO">
            <SW.Tags.PlcTag Name="A" DataTypeName="Array[0..1] of Int"
                ExternalAccessible="true" ExternalWritable="false">
              <Subelement Path="0" ExternalWritable="true"/>
            </SW.Tags.PlcTag>
            <SW.Tags.PlcTag Name="B" DataTypeName="Array[0..1] of Int"
                ExternalAccessible="true" ExternalWritable="true">
              <Subelement Path="0" ExternalWritable="unknown"/>
              <Subelement Path="1"><Comment><MultiLanguageText Lang="en-US">B1</MultiLanguageText></Comment></Subelement>
            </SW.Tags.PlcTag></SW.Tags.PlcTagTable>""", encoding="utf8")
        (self.root / "tag_attributes.json").write_text('{"IO":{"A":{"ExternalWritable":true}}}', encoding="utf8")
        tags, rows = self.read_both()
        self.assertEqual({t.symbolic_path for t in tags.values() if t.access == "RW"}, {"B[1]"})
        self.assertEqual(tags["B[1]"].comment, "B1")
        self.assertIsNone(tags["B[0]"].external_writable)
        self.assertEqual([v for _, v in rows["A[0]"]["external_flag_evidence"]["ExternalWritable"]],
                         [False, True, True])

    def test_unit_folder_and_array_evidence_survives_manifest_ir_and_cache(self):
        receipt = dict(schema="tia-openness-collector/v1", ok=True, command="export", access_mode="attach",
                       cpu_name="CPU", project=dict(path=str(self.root / "demo.ap21"), is_modified=False),
                       capture=dict(complete=True, preview_only=False, saved_revision_stable=True, save_state_known=True),
                       cache_index={})
        for n, unit in enumerate(("Unit-A", "Unit-B")):
            path = self.root / f"opaque-{n}.xml"
            path.write_text("""<SW.Blocks.GlobalDB Name="DB" Number="3"><AttributeList><Interface>
                <Sections><Section Name="Static"><Member Name="X" Datatype="Array[-1..0] of Int"
                ExternalAccessible="true" ExternalWritable="true"/></Section></Sections>
                </Interface></AttributeList></SW.Blocks.GlobalDB>""", encoding="utf8")
            receipt["cache_index"][path.name] = dict(collection="db", name=unit + "/DB", source_name="DB",
                unit_name=unit, folder_path=["线.1", "组" + str(n)], sha256=sha256(path.read_bytes()).hexdigest())
        (self.root / "collector_receipt.json").write_text(json.dumps(receipt), encoding="utf8")
        tags, _, _, issues = self.reader.read(self.root, receipt, {})
        self.assertFalse(issues)
        data = self.rules.build_native_manifest(self.root)
        self.assertEqual(self.rules.normalize_manifest(data), data)
        rows = {r["plc_tag"]: r for r in data["tags"]}
        self.assertEqual(len(tags), 4)
        with patch.object(sys, "path", [str(Path(self.rules.__file__).parent / "native"), *sys.path]):
            from mcs_device_s7plus import _index_manifest, _match_manifest
        tables, blocks = _index_manifest(data)
        for t in tags:
            row = rows[t.symbolic_path]
            unit, raw = t.symbolic_path.split("/")
            expected = ["线.1", "组0" if unit == "Unit-A" else "组1"]
            self.assertEqual((t.unit_name, t.folder_path, t.container_name), (unit, expected, "DB"))
            self.assertEqual((row["unit_name"], row["folder_path"]), (unit, expected))
            self.assertEqual(t.symbol_parts, ["DB", "X", [-1 if raw.endswith("[-1]") else 0]])
            self.assertEqual(t.symbol_parts, row["symbol_parts"])
            member = "X[" + str(t.symbol_parts[-1][0]) + "]"
            native = ("Root.1", "Blocks", unit, '"线.1"', expected[1], "DB", member)
            self.assertEqual(_match_manifest(native, tables, blocks), [row])
            self.assertEqual(_match_manifest(native[:2] + native[3:], tables, blocks), [])
        tags[0].folder_path.append("corrupted")
        cached = self.reader.read(self.root, receipt, {})[0]
        self.assertTrue(self.reader.ir_cache_hit)
        self.assertNotIn("corrupted", cached[0].folder_path)
        receipt["cache_index"]["opaque-0.xml"]["folder_path"] = ["Moved"]
        moved = self.reader.read(self.root, receipt, {})[0]
        self.assertFalse(self.reader.ir_cache_hit)
        self.assertEqual(moved[0].folder_path, ["Moved"])
        self.assertNotEqual(moved[0].content_hash, cached[0].content_hash)
        for malformed in ("Folder", [""], [1], None):
            receipt["cache_index"]["opaque-0.xml"]["folder_path"] = malformed
            with self.assertRaises(ValueError):
                self.reader.read(self.root, receipt, {})

    def test_xml_inputs_prunes_unreadable_preview_stage_and_recovery_before_descent(self):
        from engine.adapters.hmi.s7_cache import _manifest_key

        model, _ = _skill()
        self.xml.write_text("<Document/>", encoding="utf8")
        (self.root / "db").mkdir()
        key = _manifest_key(self.root, {"cache_index": {}}, model.COLLECTIONS)
        protected = []
        for parent in (self.root, self.root / "db"):
            for prefix in (".preview-", ".stage-", ".recovered-"):
                path = parent / (prefix + "a" * 32)
                path.mkdir(parents=True)
                (path / "ignored.xml").write_bytes(b"bad")
                protected.append(path)
        original = os.scandir
        visits = []

        def guarded(path):
            visits.append(Path(path))
            if Path(path) in protected:
                raise PermissionError("private cache")
            return original(path)

        with patch.object(os, "scandir", guarded):
            self.assertEqual(list(model.xml_inputs(self.root)), [(self.xml.name, self.xml)])
            self.assertEqual(_manifest_key(self.root, {"cache_index": {}}, model.COLLECTIONS), key)
            self.assertTrue(set(visits).isdisjoint(protected))
            protected.append(self.root / "db")
            with self.assertRaises(PermissionError):
                list(model.xml_inputs(self.root))
