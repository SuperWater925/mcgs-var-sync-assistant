"""Read-only detached Siemens exporter regression tests."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import gzip
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
import xml.etree.ElementTree as ET
import zipfile

import plc_export_tags
import plc_export_tia_tags as tia


PROJECT = r"D:\TIA Example\示例站.ap21"
SNAPSHOT = r"C:\Test\snapshot\示例站.ap21"
REVISION = "2026-12-10T11:42:29.1008646Z"
CPU = "工位-CPU_02"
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
    def test_preview_survives_normalization_and_blocks_detached_and_attested_writes(self):
        from native_tool import check_s7plus_manifest_source
        for field, value in (("preview_only", True), ("complete", False), ("save_state_known", False),
                             ("warnings", ["Software units: Access denied"]), ("skipped_blocks", ["DB1"])):
            for nested in (False, True):
                with self.subTest(field=field, nested=nested):
                    data = fixture(row())
                    (data["capture"] if nested else data)[field] = value
                    result = tia.normalize_manifest(data)
                    self.assertTrue(result["capture"]["preview_only"])
                    self.assertEqual(tia.normalize_manifest(result), result)
                    self.assertEqual(len(result["tags"]), 1)
                    for supplied in (None, "must-not-read.json"):
                        with self.assertRaisesRegex(ValueError, "预览"):
                            check_s7plus_manifest_source(result, supplied, None, None)
        self.assertEqual(check_s7plus_manifest_source(tia.normalize_manifest(fixture(row())), None, None, None),
                         "detached_manifest_no_fingerprint")

    def test_collector_manifest_cannot_lose_mode_save_state_or_inventory_failure_on_reload(self):
        for defect in ("access_mode", "is_modified", "unknown_modified", "inventory", "control"):
            with self.subTest(defect=defect):
                data = dict(schema=tia.SCHEMA, source="synthetic", driver_family=tia.DRIVER, tags=[],
                            plc=dict(name="CPU"), project=dict(path="Unit.ap21", is_modified=False),
                            capture=dict(access_mode="headless", save_state_known=True, saved_revision_stable=True,
                                         preview_only=False, complete=True))
                if defect == "access_mode":
                    del data["capture"]["access_mode"]
                elif defect == "is_modified":
                    del data["project"]["is_modified"]
                elif defect == "unknown_modified":
                    data["project"]["is_modified"] = None
                elif defect == "inventory":
                    data["coverage"] = dict(unresolved=[dict(code="capture_inventory_disagrees")])
                result = tia.normalize_manifest(data)
                self.assertEqual(tia.normalize_manifest(result), result)
                self.assertEqual(result["capture"]["preview_only"], defect != "control")
                if defect == "control":
                    tia.require_writable_manifest(result)
                else:
                    with self.assertRaisesRegex(ValueError, "预览"):
                        tia.require_writable_manifest(result)

    def test_single_cpu_and_preserved_exact_symbol(self):
        tag = row('PLC."钟面".回读[-2]', kind="global_db", group="炉温.DB",
                  symbol_parts=["炉温.DB", '字面"."', [-2]],
                  array_dimensions=[{"part_index": 2, "bounds": [[-3, -1]]}])
        result = tia.normalize_manifest(fixture(tag), tia_plc=CPU.swapcase())
        self.assertEqual((result["schema"], result["driver_family"]), (tia.SCHEMA, tia.DRIVER))
        self.assertEqual(result["plc"]["selector"], CPU)
        self.assertEqual(result["tags"][0]["plc_tag"], tag["plc_tag"])
        self.assertEqual(result["tags"][0]["symbol_parts"], tag["symbol_parts"])
        self.assertEqual(result["tags"][0]["array_dimensions"], tag["array_dimensions"])
        self.assertEqual(result["provenance"]["tia_openness"]["saved_revision"], REVISION)

    def test_explicit_selection_validates_manifest_digest_and_keeps_capture_and_denials(self):
        from native_tool import load_explicit_s7plus_tags
        value = fixture(row(external_flags=dict(_TRUE_FLAGS, ExternalWritable=False)))
        value["provenance"] = {"aglink_cache_sha256": "a" * 64}
        manifest = tia.normalize_manifest(value)
        with TemporaryDirectory() as temp:
            path = Path(temp) / "points.json"
            raw = b"\xef\xbb\xbf" + tia.canonical_payload(manifest)
            path.write_bytes(raw)
            self.assertEqual(tia.read_explicit_selection(path, tia_plc=CPU), (manifest, tia.sha_bytes(raw)))
            self.assertEqual(load_explicit_s7plus_tags(path, expected_sha256=tia.sha_bytes(raw)), manifest)
            with self.assertRaisesRegex(ValueError, "changed"):
                load_explicit_s7plus_tags(path, expected_sha256="0" * 64)
            manifest["tags"][0]["external_flags"]["ExternalWritable"] = True
            path.write_bytes(tia.canonical_payload(manifest))
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                tia.read_explicit_selection(path)
            path.write_bytes(b'{"capture":{"preview_only":true},"capture":{},"tags":["PLC.Tags.X"]}')
            with self.assertRaisesRegex(ValueError, "重复 JSON"):
                tia.read_explicit_selection(path)

    def test_explicit_plain_path_lists_remain_selectors_without_stripping_tag_evidence(self):
        paths = ["PLC.Tags.X", {"path": "PLC.Tags.Y", "rw_dir": 0}, {"plc_tag": "PLC.Tags.Z"}]
        for data in (paths, {"tags": paths}):
            self.assertEqual(tia.explicit_selection(data), paths)
        for data in ([{"path": "PLC.Tags.X", "external_flags": {"ExternalWritable": False}}],
                     [row(), "PLC.Tags.X"], {"tags": paths, "capture": {"complete": False}}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                tia.explicit_selection(data)

    def test_station_and_software_selectors_require_unique_manifest_cpu(self):
        value = fixture()
        value["plcs"] = [dict(qualified_name="Line-A/CPU_1", tags=[row("A")])]
        for selector in ("CPU_1", "line-a", "LINE-A/cpu_1"):
            with self.subTest(selector=selector):
                self.assertEqual(tia.normalize_manifest(value, tia_plc=selector)["tags"][0]["plc_tag"], "A")
        with self.assertRaisesRegex(ValueError, "唯一"):
            tia.normalize_manifest(value, tia_plc="Line-B/CPU_1")
        value["plcs"].append(dict(qualified_name="Line-B/CPU_1", tags=[row("B")]))
        with self.assertRaisesRegex(ValueError, "唯一"):
            tia.normalize_manifest(value, tia_plc="CPU_1")
        self.assertEqual(tia.normalize_manifest(value, tia_plc="Line-B")["tags"][0]["plc_tag"], "B")
        value["plcs"] = [dict(software_name="CPU_1", tags=[row("C")])]
        self.assertEqual(tia.normalize_manifest(value, tia_plc="Line-A/CPU_1")["tags"][0]["plc_tag"], "C")

    def test_multiple_cpu_requires_unique_selector(self):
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

    def test_stations_disambiguate_same_software_name_without_reordering_input(self):
        value = fixture()
        value["plcs"] = [
            {"name": CPU, "device_name": station, "tags": [row(station)]}
            for station in ("Line-A", "Line-B")
        ]
        original = tia.canonical_payload(value)
        for selector in ("line-b", f"LINE-B/{CPU.lower()}"):
            with self.subTest(selector=selector):
                result = tia.normalize_manifest(value, tia_plc=selector)
                self.assertEqual(result["plc"]["selector"], f"Line-B/{CPU}")
                self.assertEqual(result["plc"]["plc_name"], CPU)
                self.assertEqual([t["plc_tag"] for t in result["tags"]], ["Line-B"])
                self.assertEqual(tia.normalize_manifest(result, tia_plc=selector), result)
        with self.assertRaisesRegex(ValueError, "唯一"):
            tia.normalize_manifest(value, tia_plc=CPU)
        self.assertEqual(tia.canonical_payload(value), original)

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

    def test_missing_permissions_stay_unknown_without_excluding_legacy_tags(self):
        result = tia.normalize_manifest(fixture(
            row("允许只读", logical_address="%I0.1"),
            row("外设输入", logical_address="%EW12:P", external_flags={}),
            row("禁止写入", external_flags={"ExternalWritable": False}),
            row("隐藏", external_flags={**_TRUE_FLAGS, tia.FLAGS[1]: False}),
            row("拒绝", external_flags={**_TRUE_FLAGS, tia.FLAGS[0]: False}),
            row("未证", external_flags={**_TRUE_FLAGS, tia.FLAGS[0]: None}),
            row("旧版无属性", external_flags={}),
        ))
        tags = {r["plc_tag"]: r for r in result["tags"]}
        for name in ("允许只读", "外设输入", "禁止写入"):
            self.assertEqual(tags[name]["recommended_access"], "read")
            self.assertEqual(tags[name]["is_input"], name != "禁止写入")
        for name in ("隐藏", "拒绝"):
            self.assertEqual(tags[name]["support_status"], "excluded")
            self.assertEqual(tags[name]["recommended_access"], "none")
        self.assertEqual({r["plc_tag"] for r in result["unsupported"]}, {"隐藏", "拒绝"})
        for name in ("未证", "旧版无属性"):
            self.assertEqual(tags[name]["support_status"], "eligible")
            self.assertEqual(tags[name]["recommended_access"], "read")
        self.assertIsNone(tags["未证"]["external_flags"][tia.FLAGS[0]])
        self.assertEqual(tags["旧版无属性"]["external_flags"], dict.fromkeys(tia.FLAGS))
        self.assertIsNone(tags["旧版无属性"]["source_external_writable"])
        for tag in tags.values():
            self.assertIs(tag["write_intent_verified"], False)

    def test_system_types_and_character_string_boundaries(self):
        result = tia.normalize_manifest(fixture(
            row("合法符号OB_x", datatype="INT", mcgs_kind=2),
            row("TO_User", datatype="INT", mcgs_kind=2),
            row("轴位置", kind="technology_object", datatype="REAL", mcgs_kind=2),
            row("系统类型", datatype="OB_ANY", mcgs_kind=2),
            row("字符码", datatype="CHAR", mcgs_kind=3),
            row("宽字符", datatype="WCHAR", mcgs_kind=2),
            row("默认长度", datatype="STRING", mcgs_kind=3),
            row("最大长度", datatype="String[254]", mcgs_kind=3),
            row("字符串", datatype="WString[20]", mcgs_kind=3),
            row("宽下限", datatype="WString[1]", mcgs_kind=3),
            row("宽上限", datatype="WString[16382]", mcgs_kind=3),
            row("超长", datatype="String[255]", mcgs_kind=3),
            row("宽超长", datatype="WString[16383]", mcgs_kind=3),
            row("零长度", datatype="WString[0]", mcgs_kind=3),
            row("指针", datatype="POINTER", mcgs_kind=None),
        ))
        tags = {r["plc_tag"]: r for r in result["tags"]}
        self.assertEqual(tags["合法符号OB_x"]["support_status"], "eligible")
        self.assertEqual(tags["TO_User"]["support_status"], "eligible")
        self.assertEqual(tags["轴位置"]["support_status"], "excluded")
        self.assertEqual(tags["系统类型"]["support_status"], "excluded")
        self.assertEqual(tags["字符码"]["source_mcgs_kind"], 3)
        self.assertEqual(tags["宽字符"]["source_mcgs_kind"], 2)
        for key in ("字符码", "宽字符", "默认长度", "最大长度", "字符串", "宽下限", "宽上限"):
            with self.subTest(key=key):
                self.assertEqual(tags[key]["mcgs_kind"], 3)
                self.assertEqual(tags[key]["support_status"], "eligible")
                self.assertEqual(tags[key]["support_reasons"], [])
        for key in ("超长", "宽超长", "零长度"):
            self.assertEqual(tags[key]["support_status"], "pending_validation")
            self.assertIn("invalid_string_length", tags[key]["support_reasons"])
        self.assertIsNone(tags["指针"]["mcgs_kind"])
        self.assertEqual(tags["指针"]["support_status"], "pending_validation")
        self.assertEqual(result, tia.normalize_manifest(result))

    def test_extended_scalar_types_and_six_dimensional_array_keep_source_evidence(self):
        types = ("DT", "LTOD", "LINT", "ULINT", "LWORD", "LTIME", "LDT")
        indexes = [-1, 0, 1, 2, 3, 4]
        dimensions = [{"part_index": 1, "bounds": [[i, i + 1] for i in indexes]}]
        array = row("Values[-1,0,1,2,3,4]", datatype="LINT", symbol_parts=["Values", indexes],
                    array_dimensions=dimensions, mcgs_kind=None, mcgs_kind_verified=False)
        result = tia.normalize_manifest(fixture(array, *(row(t, datatype=t, mcgs_kind=None) for t in types)))
        self.assertEqual(result["unsupported"], [])
        tags = {item["plc_tag"]: item for item in result["tags"]}
        self.assertEqual(set(tags), {*types, array["plc_tag"]})
        for item in tags.values():
            self.assertEqual(item["mcgs_kind"], 2)
            self.assertIsNone(item["source_mcgs_kind"])
        self.assertEqual(tags[array["plc_tag"]]["array_dimensions"], dimensions)
        self.assertIs(tags[array["plc_tag"]]["mcgs_kind_verified"], False)
        self.assertEqual(tia.normalize_manifest(result), result)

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

    def test_ap_snapshot_rejects_extra_storage_only_under_selected_archive_marker(self):
        with TemporaryDirectory() as temp:
            archive = Path(temp) / "backup.zap21"
            hashes = {"Unit.ap21": tia.sha_bytes(b"meta"), "System/PEData.plf": tia.sha_bytes(b"data")}
            with zipfile.ZipFile(archive, "w") as package:
                package.writestr("Project/Unit.ap21", b"meta")
                package.writestr("Project/System/PEData.plf", b"data")
                package.writestr("Other/System/PEData.idx", b"unrelated")
            tia.check_snapshot(archive, hashes)
            with zipfile.ZipFile(archive, "a") as package:
                package.writestr("Project/System/PEData-2.idx", b"unexpected")
            with self.assertRaisesRegex(ValueError, "PEData"):
                tia.check_snapshot(archive, hashes)

    def test_session_snapshot_without_pedata_and_nested_archive_keep_identity_checks(self):
        with TemporaryDirectory() as temp:
            session = Path(temp) / "会话.ALS28_2"
            session.write_bytes(b"session metadata")
            source = str(Path(temp) / "source" / session.name)
            digest = tia.sha_bytes(session.read_bytes())
            project = dict(path=source, saved_last_modified_utc=REVISION)
            capture = {"snapshot": dict(project_path=str(session), saved_native_revision=REVISION)}
            evidence = {
                "source_project": source, "snapshot_project_path": str(session),
                "source_before_snapshot_destination_and_source_after_hashes_identical": True,
                "files": {session.name: dict(sha256_before=digest.upper(), sha256_copy=digest, sha256_after=digest)},
            }
            hashes = tia.snapshot_fingerprints(evidence, project, capture)
            self.assertEqual(hashes, {session.name: digest})
            tia.check_snapshot(session, hashes)
            legacy = dict(evidence)
            legacy["source_als28_2"] = legacy.pop("source_project")
            legacy["snapshot_als28_2"] = legacy.pop("snapshot_project_path")
            self.assertEqual(tia.snapshot_fingerprints(legacy, project, capture), hashes)
            with self.assertRaisesRegex(ValueError, "不一致"):
                tia.snapshot_fingerprints(dict(legacy, source_path=str(session)), project, capture)

            archive = Path(temp) / "存档.zap28_2"
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.write(session, "subfolder/" + session.name)
            tia.check_snapshot(archive, hashes)
            archived = {archive.name: tia.sha_bytes(archive.read_bytes())}
            tia.check_snapshot(archive, archived)
            with zipfile.ZipFile(archive, "a") as zipped:
                zipped.writestr("../escape", b"invalid")
            with self.assertRaisesRegex(ValueError, "归档路径"):
                tia.check_snapshot(archive, hashes)
            with self.assertRaises(ValueError) as mismatch:
                tia.check_snapshot(archive, archived)
            self.assertIn(archive.name, str(mismatch.exception))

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
    def test_array_db_resolves_constant_bounds_and_retains_unresolved_siblings(self):
        with TemporaryDirectory() as temp:
            xml = Path(temp) / "Grid.xml"
            xml.write_text("""<Document>
                <SW.Blocks.ArrayDB Name="Grid"><AttributeList><Interface><Sections><Section Name="Static">
                  <Member Name="Value" Datatype="Array[0..&quot;Count&quot;-1,1..1,2..2,3..3,4..4,5..5] of LInt"/>
                  <Member Name="Unknown" Datatype="Array[0..Missing] of Int"/>
                  <Member Name="Opaque" Datatype="&quot;Vendor.Record&quot;"/>
                  <Member Name="Empty" Datatype="Struct"/>
                </Section></Sections></Interface></AttributeList></SW.Blocks.ArrayDB>
                <SW.Tags.PlcTagTable Name="Sizes">
                  <SW.Tags.PlcUserConstant Name="Count" DataTypeName="Int" Value="INT#2"/>
                </SW.Tags.PlcTagTable></Document>""", encoding="utf-8")
            result = tia.build_native_manifest(xml)
            self.assertEqual(result, tia.normalize_manifest(result))
            self.assertEqual(result["summary"]["support_counts"], {"eligible": 2, "pending_validation": 3})
            values = [t for t in result["tags"] if t["support_status"] == "eligible"]
            self.assertEqual([t["symbol_parts"] for t in values],
                             [["Grid", "Value", [i, 1, 2, 3, 4, 5]] for i in (0, 1)])
            for tag in values:
                self.assertEqual((tag["container_kind"], tag["iec_type"], tag["mcgs_kind"]), ("array_db", "LINT", 2))
                self.assertEqual(tag["array_dimensions"], [
                    {"part_index": 2, "bounds": [[0, 1], [1, 1], [2, 2], [3, 3], [4, 4], [5, 5]]}])
            self.assertEqual({t["plc_tag"] for t in result["unsupported"]},
                             {"Grid.Unknown", "Grid.Opaque", "Grid.Empty"})
            warnings = {w["code"] for w in result["warnings"]}
            self.assertTrue({"array_bounds_unresolved", "unsupported_or_unresolved_datatype",
                             "structure_members_unresolved"} <= warnings)

    def test_detached_single_file_and_nested_directory_do_not_claim_live_capture(self):
        with TemporaryDirectory() as temp:
            raw = Path(temp) / "detached"
            table = raw / "Unit-A" / "自定义分组" / "Signals.XML"
            table.parent.mkdir(parents=True)
            body = b"""<Document xmlns="urn:sample">
                <SW.Tags.PlcTagTable Name="Signals">
                  <SW.Tags.PlcTag Name="Ready" DataTypeName="Bool" LogicalAddress="%IX0.0"/>
                </SW.Tags.PlcTagTable></Document>"""
            table.write_bytes(body)
            for src in (table, raw):
                with self.subTest(source=src.name), redirect_stdout(StringIO()) as stdout:
                    out = Path(temp) / (src.name + ".json")
                    self.assertEqual(tia.main(["--tia-raw", str(src), "--tia-plc", CPU,
                                               "--manifest-out", str(out)]), 0)
                    result = tia.load_manifest(out, tia_plc=CPU)
                    self.assertEqual(json.loads(stdout.getvalue())["manifest_sha256"], result["manifest_sha256"])
                    self.assertIn({"code": "detached_xml"}, result["warnings"])
                    self.assertEqual(result["capture"], {})
                    self.assertNotIn("tia_openness", result["provenance"])
                    self.assertFalse(result["coverage"]["driver_binding_verified"])
                    tag, = result["tags"]
                    self.assertEqual(tag["source"], table.name if src == table else table.relative_to(raw).as_posix())
                    self.assertEqual((tag["plc_tag"], tag["logical_address"], tag["recommended_access"]),
                                     ("Ready", "%IX0.0", "read"))
            self.assertEqual({p: p.read_bytes() for p in raw.rglob("*") if p.is_file()}, {table: body})

    def test_collector_preview_preserves_units_permissions_and_partial_coverage(self):
        with TemporaryDirectory() as temp:
            raw = Path(temp)
            (raw / "tag_tables").mkdir()
            table = (b'<SW.Tags.PlcTagTable Name="Signals"><SW.Tags.PlcTag Name="Ready" '
                     b'DataTypeName="Bool"/></SW.Tags.PlcTagTable>')
            index, attrs = {}, {}
            for i, unit in enumerate(("Line-A", "Line-B")):
                key = f"tag_tables/{i}.xml"
                (raw / key).write_bytes(table)
                name = unit + "/Signals"
                index[key] = dict(collection="tag_tables", name=name, source_name="Signals",
                                  unit_name=unit, sha256=tia.sha_bytes(table))
                attrs[name] = {"Ready": {"ExternalAccessible": True, "ExternalWritable": i == 1}}
            (raw / "tag_attributes.json").write_bytes(tia.canonical_payload(attrs))
            project = dict(path=str(raw / "Station.ams26"), saved_last_modified_utc=REVISION,
                           is_modified=True, process_id=17)
            skipped = dict(collection="db", name="Protected", unit_name="Line-A", kind="GlobalDB", reason="encrypted")
            receipt = dict(
                schema="tia-openness-collector/v1", command="export", ok=True, raw_root=str(raw),
                cpu_name="Station/" + CPU, device_name="Station", plc_name=CPU, cache_index=index,
                project=project, project_before=project, project_after=project,
                capture=dict(saved_revision_stable=True, preview_only=True, complete=False,
                             tag_table_inventory=["Signals", "Signals"]),
                skipped_blocks=[skipped], warnings=["unsaved changes"],
            )
            path = raw / "collector_receipt.json"
            path.write_bytes(tia.canonical_payload(receipt))
            result = tia.build_native_manifest(raw, tia_plc="station")
            self.assertEqual(result["plc"]["selector"], "Station/" + CPU)
            self.assertEqual(tia.normalize_manifest(result, tia_plc=CPU), result)
            self.assertTrue(result["capture"]["preview_only"])
            self.assertFalse(result["capture"]["complete"])
            self.assertEqual(result["capture"]["skipped_blocks"], [skipped])
            self.assertIn("unsaved changes", result["warnings"])
            self.assertIn({"code": "skipped_block", "detail": skipped}, result["warnings"])
            self.assertEqual(result["coverage"]["plc_tags_with_native_flag_readback"], 2)
            self.assertNotIn("capture_inventory_disagrees", result["coverage"]["unresolved_counts"])
            tags = {tag["plc_tag"]: tag for tag in result["tags"]}
            self.assertEqual(set(tags), {"Line-A/Ready", "Line-B/Ready"})
            for unit, access in (("Line-A", "read"), ("Line-B", "readwrite")):
                tag = tags[unit + "/Ready"]
                self.assertEqual((tag["unit_name"], tag["gvl"], tag["symbol_parts"]), (unit, "Signals", ["Ready"]))
                self.assertEqual(tag["recommended_access"], access)
                self.assertFalse(tag["write_intent_verified"])
            with self.assertRaisesRegex(ValueError, "不符"):
                tia.build_native_manifest(raw, tia_plc="Other/" + CPU)
            changed = dict(receipt, project_after=dict(project, is_modified=False))
            path.write_bytes(tia.canonical_payload(changed))
            with self.assertRaisesRegex(ValueError, "project_after"):
                tia.build_native_manifest(raw)
            path.write_bytes(tia.canonical_payload(receipt))
            (raw / "tag_tables/0.xml").write_bytes(table + b" ")
            with self.assertRaisesRegex(ValueError, "指纹"):
                tia.build_native_manifest(raw)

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

    def test_default_driver_preserves_ifa_metadata_and_explicit_overrides(self):
        # Simulate the compiler graph only. Exercise the real source dispatcher,
        # metadata lookup and both serializers without contacting an editor.
        graph = {
            "ProjectName": "生产线-A", "DeviceName": "主站-02", "ApplicationName": "任务_A",
            "GlobalSignaturesArray": [{
                "Operator": "VarGlobal", "NameExp": {"Name": "Signals"},
                "VariableArray": [{"Name": "旧输入", "Type": {"IecName": "BOOL"},
                                   "Attributes": {"NetAccess": "readwrite"}}],
            }],
        }
        for project, device, app, extra in (
            ("生产线-A", "主站-02", "任务_A", []),
            ("Cell-3", "CPU-B", "Run-2", ["--project-name", "Cell-3", "--device-name", "CPU-B",
                                         "--app-name", "Run-2"]),
        ):
            with self.subTest(app=app), TemporaryDirectory() as temp:
                source = Path(temp) / "build.inoapp"
                source.write_bytes(gzip.compress(b"graph"))
                with (mock.patch.object(plc_export_tags, "InoAppReader") as reader,
                      mock.patch.object(plc_export_tags, "load_model_from_inoapp",
                                        wraps=plc_export_tags.load_model_from_inoapp) as load,
                      mock.patch.object(plc_export_tags, "load_model_from_live_ifa") as live,
                      mock.patch.object(tia, "run_export") as new_export, redirect_stdout(StringIO())):
                    reader.return_value.parse.return_value = graph
                    code = plc_export_tags.main(["--inoapp", str(source), "--out-dir", temp, *extra])
                self.assertEqual(code, 0)
                load.assert_called_once_with(str(source))
                reader.assert_called_once_with(b"graph")
                live.assert_not_called()
                new_export.assert_not_called()
                xml = ET.parse(Path(temp) / f"generated_plc.{device}.{app}.xml")
                manifest = json.loads((Path(temp) / "plc_tags_manifest.json").read_bytes())
                header = xml.find("Header/ProjectInfo")
                self.assertEqual([header.get(k) for k in ("name", "devicename", "appname")],
                                 [project, device, app])
                self.assertEqual([manifest["project"][k] for k in ("name", "device_name", "app_name")],
                                 [project, device, app])
                node = xml.find(f"NodeList/Node[@name='{app}']/Node[@name='Signals']/Node[@name='旧输入']")
                self.assertIsNotNone(node)
                self.assertEqual([node.get(k) for k in ("type", "access", "offset")], ["T_BOOL", "readwrite", "0"])
                self.assertEqual(manifest["tags"][0]["plc_tag"], f"{app}.Signals.旧输入")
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
