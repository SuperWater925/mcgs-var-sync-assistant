"""Read-only detached Siemens exporter regression tests."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
import zipfile

import plc_export_tags
import plc_export_tia_tags as tia


PROJECT = r"D:\TIA Example\示例站.ap21"
SNAPSHOT = r"C:\Test\snapshot\示例站.ap21"
REVISION = "2026-12-10T11:42:29.1008646Z"
CPU = "G2_PLC_1"
_TRUE_FLAGS = dict.fromkeys(tia.FLAGS, True)


def row(name="急停", *, group="默认变量表", kind="plc_tag_table", datatype="BOOL", **updates):
    item = {
        "plc_tag": name,
        "symbol_parts": [name],
        "hmi_name": name,
        "gvl": group,
        "container_kind": kind,
        "source": "tag_tables/Furnace.xml",
        "iec_type": datatype,
        "mcgs_kind": 1,
        "access": "readwrite",
        "external_flags": dict(_TRUE_FLAGS),
    }
    item.update(updates)
    return item


def fixture(*rows):
    project = {
        "name": "示例站",
        "path": PROJECT,
        "device_name": CPU,
        "saved_last_modified_utc": REVISION,
        "process_id": 123,
    }
    before = {"Path": PROJECT, "LastModified": REVISION, "IsModified": False}
    return {
        "schema_version": 1,
        "source": tia.TIA_SOURCE,
        "project": project,
        "capture": {
            "binding": {
                "projectName": "示例站",
                "projectPath": PROJECT,
                "processId": 123,
                "processStartUtc": "2026-12-10T07:23:42Z",
                "tiaMajorVersion": 21,
            },
            "project_before": before,
            "project_after": dict(before),
            "saved_revision_stable": True,
            "snapshot": {"project_path": SNAPSHOT, "saved_native_revision": REVISION, "matching_file_count": 3},
        },
        "tags": list(rows),
    }


class ManifestTests(unittest.TestCase):
    def test_single_cpu_and_preserved_exact_symbol(self):
        tag = row('PLC."钟面".回读[-2]', kind="global_db", group="炉温.DB",
                  symbol_parts=["炉温.DB", '字面"."', [-2]],
                  array_dimensions=[{"part_index": 2, "bounds": [[-3, -1]]}])
        result = tia.normalize_manifest(fixture(tag), tia_plc="g2_PLC_1")
        self.assertEqual((result["schema"], result["driver_family"]), (tia.SCHEMA, tia.DRIVER))
        self.assertEqual(result["plc"]["selector"], CPU)
        self.assertEqual(result["tags"][0]["plc_tag"], tag["plc_tag"])
        self.assertEqual(result["tags"][0]["symbol_parts"], tag["symbol_parts"])
        self.assertEqual(result["tags"][0]["array_dimensions"], tag["array_dimensions"])
        self.assertEqual(result["provenance"]["tia_openness"]["saved_revision"], REVISION)

    def test_multiple_cpu_requires_exact_selector(self):
        value = fixture()
        value["plcs"] = [
            {"selector": "First", "tags": [row("一")]},
            {"selector": "Second", "tags": [row("二")]},
        ]
        with self.assertRaisesRegex(ValueError, "需要 --tia-plc"):
            tia.normalize_manifest(value)
        result = tia.normalize_manifest(value, tia_plc="SECOND")
        self.assertEqual([tag["plc_tag"] for tag in result["tags"]], ["二"])
        with self.assertRaisesRegex(ValueError, "无法唯一选择"):
            tia.normalize_manifest(value, tia_plc="Third")

    def test_cpu_selectors_cannot_collide_case_insensitively(self):
        value = fixture()
        value["plcs"] = [{"selector": "PLC", "tags": []}, {"selector": "plc", "tags": []}]
        with self.assertRaisesRegex(ValueError, "不唯一"):
            tia.normalize_manifest(value, tia_plc="PLC")

    def test_stable_output_with_duplicate_and_reordered_input(self):
        a, b = row("Alpha"), row("Beta")
        first = tia.normalize_manifest(fixture(a, b, a))
        second = tia.normalize_manifest(fixture(b, a))
        self.assertEqual(first, second)
        self.assertEqual(first, tia.normalize_manifest(first))

    def test_case_address_and_type_conflicts_rejected(self):
        combinations = [
            [row("Alpha"), row("alpha")],
            [row("Alias", logical_address="%I0.1"), row("Alias", logical_address="%Q0.1")],
            [row("Alias"), row("Alias", datatype="REAL", mcgs_kind=2)],
        ]
        for rows in combinations:
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "冲突"):
                tia.normalize_manifest(fixture(*rows))

    def test_equal_symbol_in_distinct_containers_preserves_both(self):
        manifest = tia.normalize_manifest(fixture(row("温度", group="炉一"), row("温度", group="炉二")))
        self.assertEqual(len(manifest["tags"]), 2)
        self.assertIn("symbol_text_requires_container_identity", {item["code"] for item in manifest["warnings"]})
        self.assertEqual(manifest, tia.normalize_manifest(manifest))

    def test_unknown_and_denied_flags_are_never_promoted(self):
        result = tia.normalize_manifest(fixture(
            row("允许只读", logical_address="%I0.1"),
            row("隐藏", external_flags={**_TRUE_FLAGS, tia.FLAGS[1]: False}),
            row("拒绝", external_flags={**_TRUE_FLAGS, tia.FLAGS[0]: False}),
            row("未证", external_flags={**_TRUE_FLAGS, tia.FLAGS[0]: None}),
        ))
        tags = {r["plc_tag"]: r for r in result["tags"]}
        self.assertEqual(tags["允许只读"]["recommended_access"], "read")
        self.assertTrue(tags["允许只读"]["is_input"])
        self.assertFalse(tags["允许只读"]["write_intent_verified"])
        self.assertEqual(tags["隐藏"]["support_status"], "excluded")
        self.assertEqual(tags["拒绝"]["support_status"], "excluded")
        self.assertEqual(tags["未证"]["support_status"], "pending_validation")
        self.assertIsNone(tags["未证"]["external_flags"][tia.FLAGS[0]])
        self.assertEqual(len(result["unsupported"]), 3)

    def test_system_type_and_string_limits_and_provisional_char_classification(self):
        result = tia.normalize_manifest(fixture(
            row("合法符号OB_x", datatype="INT", mcgs_kind=2),
            row("系统类型", datatype="OB_ANY", mcgs_kind=2),
            row("字符码", datatype="CHAR", mcgs_kind=3),
            row("字符串", datatype="WString[20]", mcgs_kind=3),
            row("超长", datatype="String[255]", mcgs_kind=3),
            row("指针", datatype="POINTER", mcgs_kind=None),
        ))
        tags = {r["plc_tag"]: r for r in result["tags"]}
        self.assertEqual(tags["合法符号OB_x"]["support_status"], "eligible")
        self.assertEqual(tags["系统类型"]["support_status"], "excluded")
        self.assertEqual((tags["字符码"]["source_mcgs_kind"], tags["字符码"]["mcgs_kind"]), (3, 2))
        self.assertIn("string_driver_variant_requires_proof", tags["字符串"]["support_reasons"])
        self.assertIn("string_length_requires_proof", tags["超长"]["support_reasons"])
        self.assertIsNone(tags["指针"]["mcgs_kind"])

    def test_malformed_bounds_flags_identity_and_checksum_rejected(self):
        values = [
            fixture(row("Broken", external_flags={tia.FLAGS[0]: "true"})),
            fixture(row("Broken", symbol_parts=["X", [-3]],
                        array_dimensions=[{"part_index": 1, "bounds": [[-2, 0]]}])),
            fixture(row("Broken", symbol_parts=[[0]])),
        ]
        for bad in values:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                tia.normalize_manifest(bad)
        signed = tia.normalize_manifest(fixture(row()))
        signed["tags"][0]["hmi_name"] = "tampered"
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            tia.normalize_manifest(signed)

    def test_stale_or_wrong_capture_is_rejected(self):
        value = fixture(row())
        value["capture"]["project_after"]["LastModified"] = "different"
        with self.assertRaisesRegex(ValueError, "稳定"):
            tia.normalize_manifest(value)
        value = fixture(row())
        value["capture"]["binding"]["projectPath"] = r"D:\Different.ap21"
        with self.assertRaisesRegex(ValueError, "不一致"):
            tia.normalize_manifest(value)

    def test_snapshot_file_hashes_allow_alias_and_reject_changed_database(self):
        with TemporaryDirectory() as temp:
            project = Path(temp) / "snapshot" / "same_content.ap20"
            content = {"示例站.ap21": b"in-place metadata", "System/PEData.plf": b"db", "System/PEData.idx": b"idx"}
            hashes = {name: tia.sha_bytes(data) for name, data in content.items()}
            project.parent.mkdir()
            project.write_bytes(content["示例站.ap21"])
            for name in tia.CORE_COMPONENTS:
                item = project.parent / name
                item.parent.mkdir(exist_ok=True)
                item.write_bytes(content[name])
            evidence = {
                "source_ap21": PROJECT, "snapshot_ap21": SNAPSHOT,
                "source_before_snapshot_destination_and_source_after_hashes_identical": True,
                "files": {name: {f"sha256_{state}": digest for state in ("copy", "before", "after")}
                          for name, digest in hashes.items()},
            }
            data = tia.normalize_manifest(fixture(row()), snapshot_evidence=evidence)
            self.assertEqual(data["provenance"]["snapshot_files_sha256"], hashes)
            tia.check_snapshot(project, hashes)
            archive = Path(temp) / "backup.zap21"
            with zipfile.ZipFile(archive, "w") as zipped:
                for name, body in content.items():
                    zipped.writestr(name, body)
            tia.check_snapshot(archive, hashes)
            (project.parent / tia.CORE_COMPONENTS[0]).write_bytes(b"changed DB")
            with self.assertRaisesRegex(ValueError, "PEData.plf"):
                tia.check_snapshot(project, hashes)

    def test_duplicate_json_properties_rejected_and_existing_output_untouched(self):
        with TemporaryDirectory() as temp:
            output = Path(temp) / "manifest.json"
            output.write_text('{"tags":[],"tags":[]}', encoding="utf-8")
            before = output.read_bytes()
            with self.assertRaisesRegex(ValueError, "重复 JSON"):
                tia.load_manifest(output)
            with self.assertRaises(FileExistsError):
                tia.write_manifest(output, tia.normalize_manifest(fixture(row())))
            self.assertEqual(output.read_bytes(), before)


class NativeXmlAndCliTests(unittest.TestCase):
    def test_read_only_raw_tag_table_db_and_negative_array_bounds(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "readonly_raw"
            tag_folder, db_folder = root / "tag_tables", root / "db"
            tag_folder.mkdir(parents=True)
            db_folder.mkdir()
            (root / "capture_evidence.json").write_bytes(tia.canonical_payload(fixture()["capture"]))
            (tag_folder / "Native.xml").write_text(
                """<Document><SW.Tags.PlcTagTable><AttributeList><Name>默认变量表</Name></AttributeList>
                <ObjectList><SW.Tags.PlcTag ExternalAccessible="true" ExternalVisible="true" ExternalWritable="false">
                <AttributeList><Name>炉门</Name><DataTypeName>Bool</DataTypeName><LogicalAddress>%I8.1</LogicalAddress>
                </AttributeList></SW.Tags.PlcTag></ObjectList></SW.Tags.PlcTagTable></Document>""", encoding="utf-8")
            (db_folder / "NativeDB.xml").write_text(
                """<Document><SW.Blocks.GlobalDB><AttributeList><Name>炉温.DB</Name><Number>1</Number>
                <Interface><Sections><Section Name="Static">
                <Member Name="模拟[量]" Datatype="Array[-2..0] of Int" ExternalAccessible="true"
                ExternalVisible="true" ExternalWritable="true"/></Section></Sections></Interface>
                </AttributeList></SW.Blocks.GlobalDB></Document>""", encoding="utf-8")
            before = {filename: filename.read_bytes() for filename in root.rglob("*") if filename.is_file()}
            result = tia.build_native_manifest(root, tia_plc=CPU)
            self.assertEqual({filename: filename.read_bytes() for filename in root.rglob("*") if filename.is_file()}, before)
            by_kind = {kind: [r for r in result["tags"] if r["container_kind"] == kind]
                       for kind in ("plc_tag_table", "global_db")}
            self.assertEqual(by_kind["plc_tag_table"][0]["logical_address"], "%I8.1")
            self.assertEqual(len(by_kind["global_db"]), 3)
            self.assertEqual({row["symbol_parts"][2][0] for row in by_kind["global_db"]}, {-2, -1, 0})
            for item in by_kind["global_db"]:
                self.assertEqual(item["symbol_parts"][0], "炉温.DB")
                self.assertEqual(item["array_dimensions"], [{"part_index": 2, "bounds": [[-2, 0]]}])
            self.assertEqual(result, tia.normalize_manifest(result))

    def test_generic_cli_dispatch_canonical_output_without_ifa_source(self):
        with TemporaryDirectory() as temp:
            source = Path(temp) / "source.json"
            target = Path(temp) / "exported.json"
            raw = tia.canonical_payload(fixture(row()))
            source.write_bytes(raw)
            with mock.patch.object(plc_export_tags, "load_model_from_live_ifa") as live:
                with redirect_stdout(StringIO()) as report:
                    code = plc_export_tags.main([
                        "--driver", tia.DRIVER, "--tia-tags-manifest", str(source),
                        "--tia-plc", CPU, "--manifest-out", str(target),
                    ])
                live.assert_not_called()
            self.assertEqual(code, 0)
            self.assertEqual(source.read_bytes(), raw)
            self.assertTrue(json.loads(report.getvalue())["read_only_source"])
            self.assertEqual(len(tia.load_manifest(target)["tags"]), 1)

    def test_inovance_default_keeps_old_xml_and_json_contract(self):
        old_tag = plc_export_tags.VarDef("旧输入", ("simple", "BOOL", None), "readwrite")
        model = plc_export_tags.SymbolModel(
            containers=[plc_export_tags.ContainerDef("TestGVL", "GVL", [old_tag])],
            source="offline fixture",
        )
        with TemporaryDirectory() as temp, mock.patch.object(
            plc_export_tags, "load_model_from_inoapp", return_value=model
        ) as load, mock.patch.object(tia, "run_export") as new_export:
            with redirect_stdout(StringIO()):
                code = plc_export_tags.main(["--inoapp", "old.inoapp", "--out-dir", temp])
            self.assertEqual(code, 0)
            load.assert_called_once_with("old.inoapp")
            new_export.assert_not_called()
            xml = (Path(temp) / "generated_plc.PLC_1.Application.xml").read_text(encoding="utf-8")
            manifest = json.loads((Path(temp) / "plc_tags_manifest.json").read_text(encoding="utf-8"))
        self.assertIn('<Node name="旧输入" type="T_BOOL" access="readwrite" offset="0" />', xml)
        self.assertEqual(manifest["tags"][0]["plc_tag"], "Application.TestGVL.旧输入")
        self.assertEqual(manifest["summary"]["by_mcgs_kind"]["1_bool"], 1)
        self.assertNotIn("driver_family", manifest)

    def test_generic_cli_rejects_mixed_sources_before_legacy_lookup(self):
        with mock.patch.object(plc_export_tags, "load_model_from_live_ifa") as live:
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                plc_export_tags.main(["--driver", tia.DRIVER, "--tia-tags-manifest", "legacy.json",
                                      "--project", "fake.fasln"])
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                plc_export_tags.main(["--tia-tags-manifest", "legacy.json"])
            live.assert_not_called()


if __name__ == "__main__":
    unittest.main()
