from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import zipfile

from engine.adapters.plc.inovance_ifa import InovanceIfaAdapter
from engine.adapters.plc.simaticml import _skill
from engine.adapters.plc.tia_portal import (
    TIA_VERSIONS, TiaPortalAdapter, check_tia_version, inspect_tia_cpus, tia_version_key,
)
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig, CanonicalTagIR


FIXTURES = Path(__file__).resolve().parent / "fixtures"


class TiaSourceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=FIXTURES.parent)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.raw = self.work / "raw"
        shutil.copytree(FIXTURES, self.raw)
        self.db = RegistryDB(self.work / "test.sqlite")
        self.addCleanup(self.db.close)
        self.binding = self.db.save_binding(BindingConfig(hmi_device="设备0",
            name="测试", plc_project_path=str(self.work / "PLC" / "测试.ap21"), plc_cpu="PLC_1",
            hmi_project_path=str(self.work / "HMI" / "测试.MCS"),
        ))
        self.adapter = TiaPortalAdapter(self.db, self.work / "cache")

    def scan(self, *, full=False):
        tags = self.adapter.collect(self.binding, raw_root=self.raw, force_full=full)
        return {tag.symbolic_path: tag for tag in tags}

    def test_simaticml_offsets_nested_udt_arrays_comments_and_flags(self):
        with patch("subprocess.run", side_effect=AssertionError("offline export attempted")):
            tags = self.scan()
        self.assertFalse((self.work / "cache").exists())
        db = tags["DB_工艺.温度设定"]
        self.assertEqual((db.db_number, db.db_bit_offset, db.member_order), (10, 0, 1))
        self.assertEqual(db.canonical_key, "tia::DB_工艺.温度设定")
        self.assertEqual((db.canonical_type, db.mcgs_kind, db.access), ("Float32", 2, "RW"))
        self.assertEqual(db.comment, "一区设定温度")
        self.assertEqual(db.comments_by_locale["en-US"], "Zone 1 setpoint")
        self.assertEqual(tags["DB_工艺.旧名称"].db_bit_offset, 32)
        self.assertEqual(tags["DB_工艺.可见项"].bit_offset, 1)
        child = tags["DB_工艺.温区[2].温度"]
        self.assertEqual(child.symbol_parts, ["DB_工艺", "温区", [2], "温度"])
        self.assertEqual(child.array_dimensions, [{"part_index": 2, "bounds": [[1, 2]]}])
        self.assertEqual((child.byte_offset, child.db_bit_offset, child.access), (22, 176, "RO"))
        self.assertEqual(child.source_file, "db/DB_工艺.xml")
        self.assertEqual(CanonicalTagIR.from_json(child.to_json()), child)
        button = tags["启动"]
        self.assertEqual((button.comment, button.container_name), ("启动信号", "默认变量表"))
        self.assertEqual((button.logical_address, button.address_area, button.byte_offset, button.bit_offset),
                         ("%I0.3", "I", 0, 3))
        self.assertEqual((button.mcgs_kind, button.access), (1, "RO"))

    def test_exclusions_and_pending_driver_validation(self):
        tags = self.scan()
        for key, reason in (("DB_工艺.内部值", "external_access_denied"),
                            ("不可见", "external_visibility_denied"),
                            ("硬件标识", "system_or_technology_type"),
                            ("轴.位置", "system_or_technology_type")):
            self.assertEqual(tags[key].eligibility, "excluded")
            self.assertIn(reason, tags[key].exclusion_reasons)
        self.assertEqual(tags["缺少权限"].eligibility, "eligible")
        batch = tags["DB_工艺.批次号"]
        self.assertEqual((batch.canonical_type, batch.string_length, batch.eligibility),
                         ("String", 20, "eligible"))
        self.assertEqual(self.adapter.last_receipt["support_counts"],
                         {"eligible": len(tags) - 4, "excluded": 4})

    def test_filter_applies_to_cached_ir(self):
        self.scan()
        self.binding.plc_filter = {"include_containers": ["db_工艺"], "path_prefix": "DB_工艺.温区["}
        tags = self.scan()
        self.assertEqual([k for k, v in tags.items() if v.eligibility == "eligible"],
                         ["DB_工艺.温区[1].温度", "DB_工艺.温区[2].温度"])
        self.assertIn("binding_filter", tags["启动"].exclusion_reasons)

    def test_incremental_hash_cache_removed_and_force_full(self):
        original = self.scan()
        self.assertEqual(self.adapter.last_receipt["exported_count"], 4)
        self.assertEqual(len(self.db.list_blocks(self.binding.binding_id)), 4)
        self.assertEqual(original, self.scan())
        self.assertEqual(self.adapter.last_receipt["xml_cache_hits"], 4)
        self.assertEqual(self.adapter.last_receipt["reused_count"], 4)
        shutil.copyfile(self.raw / "changed_DB.xml.input", self.raw / "db/DB_工艺.xml")
        next_tags = self.scan()
        self.assertEqual(self.adapter.last_receipt["xml_cache_hits"], 3)
        self.assertEqual(self.adapter.last_receipt["exported_count"], 1)
        self.assertFalse(next_tags["DB_工艺.可见项"].external_visible)
        self.assertNotIn("DB_工艺.删除项", next_tags)
        self.assertIn("DB_工艺.新增项", next_tags)
        (self.raw / "technology/轴.xml").unlink()
        self.assertNotIn("轴.位置", self.scan())
        self.assertEqual(self.adapter.last_receipt["removed_count"], 1)
        self.assertEqual(len(self.db.list_blocks(self.binding.binding_id)), 3)
        self.scan(full=True)
        self.assertEqual(self.adapter.last_receipt["xml_cache_hits"], 0)
        self.assertEqual(self.adapter.last_receipt["exported_count"], 3)

    def test_cached_dbs_re_resolve_udt_and_sidecar(self):
        self.scan()
        udt = self.raw / "types/UDT_温区.xml"
        udt.write_text(udt.read_text("utf-8").replace("Real", "DInt"), "utf-8")
        tags = self.scan()
        self.assertEqual(self.adapter.last_receipt["xml_cache_hits"], 3)
        self.assertEqual(tags["DB_工艺.温区[1].温度"].canonical_type, "Int32")
        permissions = self.raw / "tag_attributes.json"
        data = json.loads(permissions.read_text("utf-8"))
        data["默认变量表"]["启动"]["ExternalAccessible"] = False
        permissions.write_text(json.dumps(data), "utf-8")
        self.assertEqual(self.scan()["启动"].eligibility, "excluded")
        self.assertEqual(self.adapter.last_receipt["xml_cache_hits"], 4)

    def test_resolved_ir_fast_path_preserves_private_state_and_revalidates_hashes(self):
        initial = self.scan()
        self.assertFalse(self.adapter.last_receipt["ir_cache_hit"])
        child = initial["DB_工艺.温区[2].温度"]
        child.symbol_parts[2][0] = 99
        child.array_dimensions[0]["bounds"][0][0] = 99
        initial["启动"].comments_by_locale.clear()
        initial["启动"].hmi_var_name = "外部别名"
        with patch("engine.adapters.plc.simaticml._ir", side_effect=AssertionError("IR recomputed")), \
                patch.object(self.db, "replace_blocks", side_effect=AssertionError("ledger rewritten")):
            again = self.scan()
        self.assertTrue(self.adapter.last_receipt["ir_cache_hit"])
        child = again["DB_工艺.温区[2].温度"]
        self.assertEqual(child.symbol_parts[2], [2])
        self.assertEqual(child.array_dimensions[0]["bounds"], [[1, 2]])
        self.assertTrue(again["启动"].comments_by_locale)
        self.assertEqual(again["启动"].hmi_var_name, "")
        self.scan(full=True)
        self.assertFalse(self.adapter.last_receipt["ir_cache_hit"])
        typed = self.raw / "technology/typed_inventory.json"
        typed.write_text("[]", "utf-8")
        self.scan()
        self.assertFalse(self.adapter.last_receipt["ir_cache_hit"])

    def test_failed_or_empty_capture_does_not_replace_cache(self):
        self.scan()
        previous = self.db.list_blocks(self.binding.binding_id)
        (self.raw / "db/DB_工艺.xml").write_text("<Document>", "utf-8")
        with self.assertRaisesRegex(ValueError, "SimaticML"):
            self.scan()
        with self.assertRaisesRegex(ValueError, "SimaticML"):
            self.adapter.collect(self.binding, raw_root=self.work)
        self.assertEqual(previous, self.db.list_blocks(self.binding.binding_id))

    def test_open_array_parameter_is_a_warning_not_a_cpu_failure(self):
        # Regression from a V21 export: an instance DB can include Array[*]
        # parameters. An unrelated, valid leaf still has independent storage.
        (self.raw / "db/示例.xml").write_text("""
            <Document><SW.Blocks.InstanceDB ID="0"><AttributeList>
              <Interface><Sections xmlns="http://www.siemens.com/automation/Openness/SW/Interface/v5">
                <Section Name="InOut"><Member Name="参数" Datatype="Array[*] of Int"/></Section>
                <Section Name="Static"><Member Name="标志" Datatype="Bool" ExternalVisible="true"
                  ExternalAccessible="true" ExternalWritable="false"/></Section>
              </Sections></Interface><Name>示例</Name><Number>11</Number>
            </AttributeList></SW.Blocks.InstanceDB></Document>
        """, "utf-8")
        tags = self.scan()
        self.assertEqual(tags["示例.标志"].eligibility, "eligible")
        self.assertNotEqual(tags["示例.参数"].eligibility, "eligible")
        self.assertIn("array_bounds_unresolved", [issue["code"] for issue in self.adapter.last_receipt["warnings"]])

    def test_missing_udt_does_not_look_like_deleted_members(self):
        self.scan()
        previous = self.db.list_blocks(self.binding.binding_id)
        (self.raw / "types/UDT_温区.xml").unlink()
        tags = self.scan()
        self.assertTrue(self.adapter.last_receipt["partial_export"])
        self.assertTrue(any(t.eligibility == "pending_validation" for t in tags.values()))
        self.assertTrue(any(t.eligibility == "eligible" for t in tags.values()))
        self.assertLess(len(self.db.list_blocks(self.binding.binding_id)), len(previous))

    def test_ifa_capability_has_no_empty_fallback(self):
        other = InovanceIfaAdapter()
        self.assertFalse(other.capabilities.implemented)
        self.assertIn("OpenApi", other.capabilities.live_source)
        with self.assertRaises(NotImplementedError):
            other.collect(replace(self.binding, plc_platform="inovance_ifa"))

    def _receipt(self, root):
        stamp = "2026-12-11T08:50:00Z"
        return {
            "ok": True, "schema": "tia-openness-collector/v1", "command": "export",
            "access_mode": "attach", "cpu_name": "PLC_1", "raw_root": str(root),
            "exported_count": 4, "reused_count": 0, "removed_count": 0, "elapsed_ms": 1400,
            "project": {"path": self.binding.plc_project_path, "tia_major_version": 21,
                        "process_id": 12345, "saved_last_modified_utc": stamp, "is_modified": False},
            "capture": {"saved_revision_stable": True, "save_state_known": True, "preview_only": False,
                        "complete": True, "db_inventory": ["DB_工艺"],
                        "tag_table_inventory": ["默认变量表"], "udt_inventory": ["UDT_温区"]},
            "cache_index": {
                path.relative_to(root).as_posix(): {"collection": path.parent.name, "name": path.stem,
                                                  "modified_utc": stamp, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                for path in root.glob("*/*.xml")
            },
        }

    def _write_receipt(self, receipt):
        (self.raw / "collector_receipt.json").write_text(json.dumps(receipt), encoding="utf-8-sig")

    def test_legacy_mode_and_warning_only_catalog_failures_are_preview_only(self):
        from engine.adapters.plc.tia_portal import _catalog_incomplete, _is_preview, _validate
        from engine.adapters.hmi import s7_cache
        self.scan()
        before = self.db.list_blocks(self.binding.binding_id)
        for defect in ("mode", "unknown", "warning", "capture_warning", "unnamed_warning", "save_state_known", "preview_only", "complete"):
            with self.subTest(defect=defect):
                data = self._receipt(self.raw)
                if defect in ("mode", "unknown"):
                    del data["access_mode"]
                    if defect == "unknown":
                        data["project"]["is_modified"] = None
                        data["capture"]["save_state_known"] = False
                elif "warning" in defect:
                    (data["capture"] if defect == "capture_warning" else data)["warnings"] = [
                        "Unnamed GlobalDB in CPU" if defect == "unnamed_warning" else "Software units: Access denied"]
                else:
                    del data["capture"][defect]
                _validate(data, "export")
                self.assertTrue(_is_preview(data))
                self.assertEqual(_catalog_incomplete(data), defect in ("warning", "capture_warning", "unnamed_warning", "complete"))
                self._write_receipt(data)
                with patch.object(self.db, "replace_blocks", side_effect=AssertionError("cache publication")):
                    self.assertTrue(self.scan(full=True))
                self.assertTrue(self.adapter.last_receipt["preview_only"])
                self.assertEqual(self.db.list_blocks(self.binding.binding_id), before)
                with self.assertRaisesRegex(ValueError, "预览"):
                    s7_cache.scan_manifest(self.raw, data)
                preview = s7_cache.scan_manifest(self.raw, data, allow_unsaved=True)
                self.assertTrue(preview["capture"]["preview_only"])

    def test_legacy_export_without_access_mode_remains_readable_in_cli_and_parallel_join(self):
        from engine.core import parallel_scan
        from engine.core.sync_trace import scan_trace
        root = self.adapter.cache_root / self.binding.cache_key / "raw"
        shutil.copytree(self.raw, root)
        project = Path(self.binding.plc_project_path)
        project.parent.mkdir(parents=True)
        project.write_bytes(b"synthetic")
        data = self._receipt(root)
        del data["access_mode"]
        (root / "collector_receipt.json").write_text(json.dumps(data), "utf-8")
        with patch("subprocess.run", return_value=CompletedProcess([], 0, json.dumps(data), "")), \
                patch.object(self.db, "replace_blocks", side_effect=AssertionError("cache publication")):
            self.assertTrue(self.adapter.collect(self.binding))
        self.assertTrue(self.adapter.last_receipt["preview_only"])
        for mode, modified, warnings in ((None, False, []), ("attach", False, ["Software units: Access denied"]),
                                         ("attach", False, []), ("headless", None, []), ("headless", False, [])):
            with self.subTest(mode=mode, modified=modified, warnings=warnings):
                receipt = dict(data, project=dict(data["project"], is_modified=modified), warnings=warnings)
                if mode:
                    receipt["access_mode"] = mode
                plc = Mock(last_receipt=receipt)
                plc.collect.return_value = ["Ready"]
                prefetch = Mock(fingerprints=parallel_scan.s7_cache._fingerprints(project), timings_ms={})
                with scan_trace(self.db), patch.object(parallel_scan, "wait_for_saved_project"), \
                        patch.object(parallel_scan, "_inventory", return_value=(None, self.binding, "", None, None)), \
                        patch.object(parallel_scan.s7_cache, "prefetch_s7", return_value=prefetch):
                    *_, tags, staged = parallel_scan.acquire(Mock(root=self.work), self.binding, plc, False)
                self.assertEqual(tags, ["Ready"])
                if mode and not warnings and modified is False:
                    self.assertIs(staged, prefetch)
                else:
                    self.assertIsNone(staged)
                    self.assertTrue(receipt["preview_only"])

    def test_unknown_mode_cannot_hide_unsaved_hint_or_promote_legacy_exports(self):
        from engine.adapters.plc.tia_portal import _is_preview, _validate
        receipt = self._receipt(self.raw)
        del receipt["access_mode"]
        receipt["project"]["is_modified"] = True
        with self.assertRaisesRegex(ValueError, r"Ctrl\+S"):
            _validate(receipt, "export")
        _validate(receipt, "export", allow_unsaved=True)
        self.assertTrue(_is_preview(receipt))
        receipt["project"]["is_modified"] = None
        _validate(receipt, "export")
        self.assertTrue(_is_preview(receipt))
        receipt["access_mode"] = "headless"
        self.assertTrue(_is_preview(receipt))
        receipt["project"]["is_modified"] = False
        self.assertFalse(_is_preview(receipt))
        receipt["capture"]["save_state_known"] = False
        self.assertTrue(_is_preview(receipt))
        receipt["access_mode"] = "invalid"
        with self.assertRaisesRegex(ValueError, "访问模式"):
            _validate(receipt, "export")

    def test_headless_unknown_modified_is_preview_even_with_positive_save_evidence(self):
        from engine.adapters.hmi import s7_cache
        from engine.adapters.plc.tia_portal import _is_preview
        self.assertTrue(_is_preview({"project": {"is_modified": None}}))
        self.assertFalse(_is_preview({"access_mode": "offline", "raw_root": str(self.raw)}))
        receipt = self._receipt(self.raw)
        receipt["access_mode"] = "headless"
        receipt["project"]["is_modified"] = None
        self._write_receipt(receipt)
        with patch.object(self.db, "replace_blocks", side_effect=AssertionError("cache publication")):
            self.assertTrue(self.scan())
        self.assertTrue(self.adapter.last_receipt["preview_only"])
        with self.assertRaisesRegex(ValueError, "预览"):
            s7_cache.scan_manifest(self.raw, receipt)
        rules = _skill()[1]
        manifest = rules.build_native_manifest(self.raw)
        self.assertTrue(manifest["capture"]["preview_only"])
        self.assertFalse(self.adapter.last_receipt["capture"]["save_state_known"])
        self.assertFalse(manifest["capture"]["save_state_known"])
        manifest["capture"]["preview_only"] = False
        with self.assertRaisesRegex(ValueError, "预览"):
            rules.require_writable_manifest(manifest)

    def test_legacy_evidence_does_not_authorize_an_isolated_preview_directory(self):
        root = self.adapter.cache_root / self.binding.cache_key / "raw"
        isolated = root / (".preview-" + "a"*32)
        shutil.copytree(self.raw, isolated)
        for defect in ("missing_mode", "denied", "unknown", "missing_complete", "headless_unknown"):
            with self.subTest(defect=defect):
                data = self._receipt(isolated)
                if defect == "missing_mode":
                    del data["access_mode"]
                elif defect == "denied":
                    data["warnings"] = ["Software units: Access denied"]
                elif defect == "missing_complete":
                    del data["capture"]["complete"]
                else:
                    data["project"]["is_modified"] = None
                    if defect == "headless_unknown":
                        data["access_mode"] = "headless"
                (isolated / "collector_receipt.json").write_text(json.dumps(data), "utf-8")
                with patch.object(self.adapter, "_invoke", return_value=data), self.assertRaisesRegex(ValueError, "缓存目录"):
                    self.adapter.export(self.binding, allow_headless_open=True)

    def test_stationless_collector_accepts_only_the_same_software_identity(self):
        from engine.adapters.hmi.s7_cache import scan_manifest
        from engine.adapters.plc.tia_portal import _check_cpu
        receipt = dict(self._receipt(self.raw), cpu_name="Solo", device_name=None,
                       plc_name="Solo", qualified_name="Solo")
        _check_cpu(receipt, "solo")
        manifest = scan_manifest(self.raw, receipt)
        self.assertEqual(manifest["plc"]["qualified_name"], "Solo")
        self.assertIsNone(manifest["project"].get("device_name"))
        for field in ("cpu_name", "plc_name", "qualified_name"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "身份"):
                _check_cpu(dict(receipt, **{field: "Line/Solo"}), "Solo")
        with self.assertRaisesRegex(ValueError, "绑定"):
            _check_cpu(receipt, "Line/Solo")

    def test_dynamic_version_key_and_receipt_agree_with_collector(self):
        for suffix, expected, major in (
            (".ap14_0", "14sp1", 14), (".ALS015_01", "15.1", 15), (".AmS38", "38", 38),
            (".ZAP40_12", "40.12", 40), (".ap109_1", "109.1", 109),
        ):
            with self.subTest(suffix=suffix):
                self.assertIn(suffix, TIA_VERSIONS)
                self.assertEqual(tia_version_key(suffix), expected)
                check_tia_version("site" + suffix, dict(tia_version_key=expected, tia_major_version=major))
                with self.assertRaisesRegex(ValueError, "版本"):
                    check_tia_version("site" + suffix, dict(tia_major_version=major + 1))
        for suffix in (".ap", ".ap15_", ".zap22_1.bak", ".als25a", ".ams23_1_4"):
            self.assertNotIn(suffix, TIA_VERSIONS)

    def test_station_qualified_inspection_export_and_manifest_selection(self):
        cpus = [dict(name=f"{device}/CPU-01", plc_name="CPU-01", device_name=device,
                     db_inventory=[], tag_table_inventory=[], udt_inventory=[])
                for device in ("Line-A", "Line-B")]
        daemon = Mock()
        daemon.request.return_value = dict(ok=True, command="inspect", schema="tia-openness-collector/v1",
                                           access_mode="attach", cpus=cpus)
        _, inventory, _ = inspect_tia_cpus(self.binding.plc_project_path, daemon=daemon)
        self.assertEqual([c["name"] for c in inventory], [c["name"] for c in cpus])
        self.assertEqual(inventory[1]["plc_name"], "CPU-01")
        self.assertEqual(inventory[1]["device_name"], "Line-B")
        receipt = self._receipt(self.raw)
        receipt.update(cpu_name=cpus[1]["name"], device_name="Line-B", plc_name="CPU-01")
        self._write_receipt(receipt)
        for selector in ("line-b", "LINE-B/cpu-01", "cpu-01"):
            self.assertTrue(self.adapter.collect(replace(self.binding, plc_cpu=selector), raw_root=self.raw))
            self.assertEqual(self.adapter.last_receipt["resolved_cpu"], cpus[1]["name"])
        with self.assertRaisesRegex(ValueError, "CPU"):
            self.adapter.collect(replace(self.binding, plc_cpu="Line-A/CPU-01"), raw_root=self.raw)
        rules = _skill()[1]
        data = {"plcs": [dict(name="CPU-01", device_name=c["device_name"], tags=[c["name"]]) for c in cpus]}
        for selector in ("LINE-B", "line-b/CPU-01"):
            cpu, tags = rules.choose_cpu(data, {}, selector)
            self.assertEqual((cpu["selector"], tags), ("Line-B/CPU-01", ["Line-B/CPU-01"]))
        with self.assertRaisesRegex(ValueError, "唯一"):
            rules.choose_cpu(data, {}, "CPU-01")
        receipt["cpu_name"] = "CPU-01"
        self._write_receipt(receipt)
        self.assertTrue(self.adapter.collect(replace(self.binding, plc_cpu="Line-B/CPU-01"), raw_root=self.raw))
        self.assertEqual(self.adapter.last_receipt["resolved_cpu"], "Line-B/CPU-01")
        self.assertEqual(rules.build_native_manifest(self.raw, tia_plc="line-B/cpu-01")["plc"]["name"], "CPU-01")

    def test_preview_cli_daemon_and_disk_do_not_seed_persistent_cache(self):
        self.scan()
        prior = self.db.list_blocks(self.binding.binding_id)
        binding = replace(self.binding, plc_cpu="--CPU-02", plc_filter={"allow_unsaved": True,
                                                                       "allow_headless_open": True})
        calls = []

        def reply(root):
            if not root.exists():
                shutil.copytree(self.raw, root)
            shutil.copyfile(root / "changed_DB.xml.input", root / "db/DB_工艺.xml")
            data = self._receipt(root)
            data.update(cpu_name=binding.plc_cpu)
            data["project"]["is_modified"] = True
            data["capture"]["preview_only"] = True
            data.update(project_before=dict(data["project"]), project_after=dict(data["project"]))
            (root / "collector_receipt.json").write_text(json.dumps(data), "utf-8")
            return data

        def command(args, **kwargs):
            calls.append(args)
            data = reply(Path(args[args.index("--out-dir") + 1]))
            return CompletedProcess(args, 0, json.dumps(data).encode("utf-8-sig"), "说明".encode("gb18030"))

        with patch("subprocess.run", side_effect=command):
            self.assertTrue(self.adapter.collect(binding))
        self.assertIn("--cpu=--CPU-02", calls[0])
        self.assertIn("--allow-headless-open", calls[0])
        self.assertIn("--allow-unsaved", calls[0])
        self.assertTrue(self.adapter.last_receipt["preview_only"])
        root = Path(self.adapter.last_receipt["raw_root"])
        daemon = self.adapter.daemon = Mock()
        daemon.request.return_value = dict(reply(root), id="a", reused_connection=True, connect_ms=3,
                                           collection_ms=4)
        self.assertTrue(self.adapter.collect(binding))
        self.assertEqual(daemon.request.call_args.kwargs["cpu"], "--CPU-02")
        self.assertIs(daemon.request.call_args.kwargs["allow_unsaved"], True)
        self.assertIs(daemon.request.call_args.kwargs["allow_headless_open"], True)
        receipt = reply(root)
        receipt["project"]["is_modified"] = None
        receipt["project_after"]["is_modified"] = receipt["project_before"]["is_modified"] = None
        (root / "collector_receipt.json").write_text(json.dumps(receipt), "utf-8")
        self.assertTrue(self.adapter.collect(binding, raw_root=root, allow_unsaved=False))
        self.assertTrue(self.adapter.last_receipt["preview_only"])
        self.assertTrue(self.adapter.collect(binding, raw_root=root))
        self.assertTrue(self.adapter.last_receipt["preview_only"])
        self.assertEqual(prior, self.db.list_blocks(self.binding.binding_id))
        receipt["project_after"]["saved_last_modified_utc"] = "new"
        (root / "collector_receipt.json").write_text(json.dumps(receipt), "utf-8")
        with self.assertRaisesRegex(ValueError, "project_after"):
            self.adapter.collect(binding, raw_root=root)
        with self.assertRaisesRegex(ValueError, "布尔"):
            self.adapter.export(binding, allow_unsaved="false")

    def test_isolated_preview_roots_do_not_override_formal_receipt_or_leak_into_export(self):
        root = self.adapter.cache_root / self.binding.cache_key / "raw"
        shutil.copytree(self.raw, root)
        formal = self._receipt(root)
        receipt = root / "collector_receipt.json"
        receipt.write_text(json.dumps(formal), "utf-8")
        before = receipt.read_bytes()
        self.adapter.collect(self.binding, raw_root=root)
        baseline = self.db.list_blocks(self.binding.binding_id)
        self.assertTrue(baseline)
        daemon = self.adapter.daemon = Mock()
        name = ".preview-" + "f1" * 16
        isolated = root / name
        shutil.copytree(self.raw, isolated)
        shutil.copyfile(isolated / "changed_DB.xml.input", isolated / "db/DB_工艺.xml")
        separate = isolated / receipt.name
        for key, value in (("preview_only", True), ("complete", False)):
            data = self._receipt(isolated)
            data["capture"].update(complete=True, preview_only=False, save_state_known=True)
            data["capture"].update({key: value})
            if key == "preview_only":
                data["project"]["is_modified"] = None
                data["capture"]["save_state_known"] = False
            separate.write_text(json.dumps(data), "utf-8")
            with patch.object(daemon, "request", return_value=dict(data, id="test", connect_ms=1)):
                paths = {tag.symbolic_path for tag in self.adapter.collect(self.binding)}
                self.assertIn("DB_工艺.新增项", paths)
                self.assertNotIn("DB_工艺.删除项", paths)
                self.assertTrue(self.adapter.last_receipt["preview_only"])
                self.assertEqual(self.adapter.last_receipt["raw_root"], str(isolated))
                self.assertEqual(self.db.list_blocks(self.binding.binding_id), baseline)
                numeric = dict(data, capture=dict(data["capture"], **{key: int(value)}))
                separate.write_text(json.dumps(numeric), "utf-8")
                with self.assertRaisesRegex(ValueError, "不一致"):
                    self.adapter.export(self.binding)
                separate.write_text(json.dumps(formal), "utf-8")
                with self.assertRaisesRegex(ValueError, "不一致"):
                    self.adapter.export(self.binding)
            self.assertEqual(receipt.read_bytes(), before)
        for path, flag in ((isolated, False), (root / "bad", True), (root / name.upper(), True),
                           (root / name / ".." / name, True), (root.parent / name, True),
                           (root / "sub" / name, True), (root / (name + "1"), True)):
            data = self._receipt(path)
            data["capture"].update(preview_only=flag, save_state_known=not flag)
            if flag:
                data["project"]["is_modified"] = None
            with self.subTest(path=path), patch.object(daemon, "request", return_value=dict(data, id="test", connect_ms=1)):
                with self.assertRaisesRegex(ValueError, "缓存目录"):
                    self.adapter.export(self.binding)
        with patch.object(daemon, "request", return_value=dict(formal, id="test", collection_ms=2)):
            paths = {tag.symbolic_path for tag in self.adapter.collect(self.binding)}
            self.assertIn("DB_工艺.删除项", paths)
            self.assertNotIn("DB_工艺.新增项", paths)
            self.assertFalse(self.adapter.last_receipt["preview_only"])
            self.assertEqual(self.db.list_blocks(self.binding.binding_id), baseline)
            self.assertEqual(receipt.read_bytes(), before)

    def test_incomplete_catalog_and_unknown_save_never_refresh_blocks_or_baselines(self):
        from engine.core.orchestrator import Orchestrator
        from tests.fake_hmi import install_fakes
        self.scan()
        bid = self.binding.binding_id
        before = self.db.list_blocks(bid)
        self.assertTrue(before)
        engine = install_fakes(Orchestrator(self.db))
        self.addCleanup(engine.close)
        engine.save_binding(self.binding)
        for capture, modified in (({"catalog_errors": ["unit blocked"]}, False),
                                  ({"incomplete_reasons": ["protected area"]}, False),
                                  ({"complete": False}, False), ({"save_state_known": False}, False), ({}, None)):
            with self.subTest(capture=capture, modified=modified):
                receipt = self._receipt(self.raw)
                receipt["project"]["is_modified"] = modified
                receipt["capture"].update(capture)
                self._write_receipt(receipt)
                with patch.object(self.db, "replace_blocks", side_effect=AssertionError("cache publication")), \
                        patch.object(engine, "_executor", side_effect=AssertionError("write")):
                    scan = engine.scan(bid, raw_root=self.raw, force_full=True, auto_execute_safe=True)
                    self.assertTrue(scan["collection"]["preview_only"])
                    self.assertEqual(scan["collection"]["partial_export"], bool(capture and "save_state_known" not in capture))
                    self.assertFalse(scan["real_write_supported"])
                    for method in (engine.adopt_baseline, engine.apply):
                        with self.assertRaisesRegex(ValueError, "预览"):
                            method(bid, run_id=scan["run_id"])
                self.assertEqual(self.db.list_blocks(bid), before)
                self.assertFalse(self.db.list_mappings(bid))

    def test_station_identity_survives_scan_apply_and_qualified_name_tamper(self):
        from engine.core.orchestrator import Orchestrator
        from tests.fake_hmi import install_fakes
        receipt = self._receipt(self.raw)
        receipt.update(device_name="Line-A", plc_name="CPU-2", qualified_name="Line-A/CPU-2", cpu_name="CPU-2")
        self._write_receipt(receipt)
        engine = install_fakes(Orchestrator(self.db))
        self.addCleanup(engine.close)
        b = engine.save_binding(replace(self.binding, plc_cpu="line-a"))
        scan = engine.scan(b.binding_id, raw_root=self.raw)
        row = self.db.get_run(b.binding_id, scan["run_id"])
        self.assertEqual(row["context"]["cpu_identity"], dict(device_name="Line-A", plc_name="CPU-2",
                                                               qualified_name="Line-A/CPU-2"))
        self.assertEqual(row["resolved_cpu"], "Line-A/CPU-2")
        with patch.object(engine, "_executor", wraps=engine._executor) as execute:
            engine.apply(b.binding_id, scan["run_id"], dry_run=True)
            self.assertEqual(execute.call_args.args[0].plc_cpu, "Line-A/CPU-2")
        self._write_receipt(dict(receipt, qualified_name="Line-B/CPU-2"))
        with self.assertRaisesRegex(ValueError, "身份"):
            engine.scan(b.binding_id, raw_root=self.raw)

    def test_unsaved_scan_never_prepares_saved_symbols_applies_or_adopts(self):
        from engine.core.orchestrator import Orchestrator
        from tests.fake_hmi import install_fakes

        receipt = self._receipt(self.raw)
        receipt["project"]["is_modified"] = True
        receipt["capture"]["preview_only"] = True
        self._write_receipt(receipt)
        engine = install_fakes(Orchestrator(self.db))
        self.addCleanup(engine.close)
        binding = engine.save_binding(replace(self.binding, plc_filter={"allow_unsaved": True}))
        bid = binding.binding_id
        with patch.object(engine, "_prepare_source", side_effect=AssertionError("saved snapshot used")), \
                patch.object(engine, "_executor", side_effect=AssertionError("attempted write")), \
                patch("subprocess.run", side_effect=AssertionError("unexpected collector")):
            result = engine.scan(bid, raw_root=self.raw, auto_execute_safe=True)
            self.assertTrue(result["collection"]["preview_only"])
            self.assertFalse(result["real_write_supported"])
            self.assertIsNone(result["auto_applied_result"])
            self.assertEqual(result["adoptable_count"], 0)
            with self.assertRaisesRegex(ValueError, "预览"):
                engine.apply(bid, result["run_id"])
            with self.assertRaisesRegex(ValueError, "预览"):
                engine.adopt_baseline(bid, run_id=result["run_id"])
        self.assertEqual(self.db.list_blocks(bid), [])
        self.assertFalse(self.db.list_mappings(bid))

    def test_skipped_blocks_warn_without_interpreting_missing_xml_as_removal(self):
        self.scan()
        before = self.db.list_blocks(self.binding.binding_id)
        (self.raw / "db/DB_工艺.xml").unlink()
        data = self._receipt(self.raw)
        data["capture"].update(complete=False, db_inventory=[])
        reason = "Inconsistent blocks and PLC data types (UDT) cannot be exported."
        data.update(skipped_blocks=[dict(collection="db", name="Cell/Batch", reason=reason)],
                    warnings=["Skipped db/Cell/Batch: " + reason, "other warning"])
        self._write_receipt(data)
        tags = self.scan()
        self.assertIn("启动", tags)
        self.assertTrue(self.adapter.last_receipt["partial_export"])
        self.assertEqual(self.adapter.last_receipt["removed_count"], 0)
        warnings = self.adapter.last_receipt["warnings"]
        self.assertIn("other warning", warnings)
        self.assertEqual(sum("Cell/Batch" in str(w) and "Ctrl+B" in str(w) for w in warnings), 1)
        self.assertEqual(self.db.list_blocks(self.binding.binding_id), before)
        exported = _skill()[1].build_native_manifest(self.raw)
        self.assertFalse(exported["capture"]["complete"])
        self.assertIn("other warning", exported["warnings"])
        self.assertTrue(any(isinstance(w, dict) and w["code"] == "skipped_block" for w in exported["warnings"]))

    def test_partial_export_recovery_journals_and_nested_foreign_xml(self):
        data = self._receipt(self.raw)
        for folder in (".recovered-old", ".stage-current"):
            file = self.raw / folder / "db" / "previous.xml"
            file.parent.mkdir(parents=True)
            file.write_text("<Document>", "utf-8")
        xml = self.raw / "extra" / "nested" / "side.XML"
        xml.parent.mkdir(parents=True)
        xml.write_text('<x:Project xmlns:x="urn:side"/>', "utf-8")
        data["cache_index"]["extra/nested/side.XML"] = dict(collection="extra", name="side",
                                                            sha256=hashlib.sha256(xml.read_bytes()).hexdigest())
        self._write_receipt(data)
        self.assertIn("启动", self.scan())
        self.assertIn("启动", {t["plc_tag"] for t in _skill()[1].build_native_manifest(self.raw)["tags"]})
        xml.write_text("<Project/>", "utf-8")
        with self.assertRaisesRegex(ValueError, "XML"):
            self.scan()

    def test_software_units_scope_identical_db_table_udt_constants_and_permissions(self):
        self.raw = self.work / "units"
        self.raw.mkdir()
        data = self._receipt(self.raw)
        data["capture"].update(db_inventory=["Batch"] * 2, udt_inventory=["Data"] * 2,
                               tag_table_inventory=["Signals"] * 2)
        permissions = {}
        for unit, datatype, upper, writable in (("Cell-A", "Int", 1, False), ("Cell-B", "Real", 2, True)):
            permissions[f"{unit}/Signals"] = {"Speed": {"ExternalWritable": writable, "ExternalAccessible": True, "ExternalVisible": True}}
            for collection, source, xml in (
                ("types", "Data", f"""<SW.Types.PlcStruct Name="Data">
                    <Member Name="Target" Datatype="{datatype}"/></SW.Types.PlcStruct>"""),
                ("tag_tables", "Signals", f"""<SW.Tags.PlcTagTable Name="Signals"><ObjectList>
                    <SW.Tags.PlcUserConstant Name="COUNT" DataTypeName="Int" Value="INT#{upper}"/>
                    <SW.Tags.PlcTag Name="Speed" DataTypeName="Int" LogicalAddress="%MW8"/>
                    </ObjectList></SW.Tags.PlcTagTable>"""),
                ("db", "Batch", """<SW.Blocks.GlobalDB Name="Batch" Number="5">
                    <AttributeList><Interface><Sections><Section Name="Static">
                    <Member Name="Run" Datatype="Array[0..&quot;count&quot; - 1] of &quot;Data&quot;"/>
                    </Section></Sections></Interface></AttributeList></SW.Blocks.GlobalDB>"""),
            ):
                path = self.raw / collection / f"{unit}-opaque.xml"
                path.parent.mkdir(exist_ok=True)
                path.write_text("<Document><DocumentInfo><ExportSetting>WithDefaults</ExportSetting>"
                                "</DocumentInfo>" + xml + "</Document>", "utf-8")
                data["cache_index"][path.relative_to(self.raw).as_posix()] = dict(
                    name=f"{unit}/{source}", collection=collection, source_name=source, unit_name=unit,
                    sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        (self.raw / "tag_attributes.json").write_text(json.dumps(permissions), "utf-8")
        self._write_receipt(data)
        tags = self.scan()
        self.assertEqual(len(tags), 5)
        self.assertEqual(tags["Cell-A/Speed"].access, "RO")
        self.assertEqual(tags["Cell-B/Speed"].access, "RW")
        self.assertEqual(tags["Cell-A/Batch.Run[0].Target"].canonical_type, "Int16")
        self.assertEqual(tags["Cell-B/Batch.Run[0].Target"].canonical_type, "Float32")
        self.assertEqual(tags["Cell-A/Batch.Run[0].Target"].symbol_parts, ["Batch", "Run", [0], "Target"])
        self.assertEqual(sum(t.canonical_type == "Float32" for t in tags.values()), 2)
        self.assertFalse(self.adapter.last_receipt["partial_export"])
        self.assertEqual({b["block_name"] for b in self.db.list_blocks(self.binding.binding_id)},
                         {r["name"] for r in data["cache_index"].values()})
        rules = _skill()[1]
        manifest = rules.build_native_manifest(self.raw)
        self.assertEqual({row["plc_tag"] for row in manifest["tags"]}, set(tags))
        self.assertEqual(manifest, rules.normalize_manifest(manifest))
        self.assertEqual({row["unit_name"] for row in manifest["types"]}, {"Cell-A", "Cell-B"})
        data["cache_index"]["db/Cell-A-opaque.xml"]["source_name"] = "Elsewhere"
        self._write_receipt(data)
        with self.assertRaisesRegex(ValueError, "块名称"):
            self.scan()

    def test_detached_single_and_nested_xml_types_addresses_and_readonly_inputs(self):
        xml = self.work / "free" / "nested" / "Native.XML"
        xml.parent.mkdir(parents=True)
        cases = [
            ("CHAR", "String", 3, "%IX0.0"), ("WCHAR", "WString", 3, "%EW12:P"),
            ("STRING", "String", 3, "%IW:P"), ("WSTRING[ 16382 ]", "WString", 3, "I1.0"),
            ("DT", "DateTime", 2, "%QB0"), ("LTIME_OF_DAY", "Time", 2, "%MD20"),
            ("LINT", "Int64", 2, "%ML32"), ("ULINT", "UInt64", 2, "%ML40"),
            ("LWORD", "UInt64", 2, "%ML48"), ("LTIME", "Time", 2, "%ML56"),
            ("LDATE_AND_TIME", "DateTime", 2, "%ML64"), ("S5TIME", "Time", 2, "%AW10"),
        ]
        members = "".join(f'<SW.Tags.PlcTag Name="TO_T{i}" DataTypeName="{typ}" LogicalAddress="{addr}"/>'
                          for i, (typ, _, _, addr) in enumerate(cases))
        xml.write_text('<SW.Tags.PlcTagTable Name="IO">' + members +
                       '<SW.Tags.PlcTag Name="Long" DataTypeName="WString[16383]"/></SW.Tags.PlcTagTable>', "utf-8")
        adapter = TiaPortalAdapter()
        tags = {t.symbolic_path: t for t in adapter.collect(self.binding, raw_root=xml)}
        rules = _skill()[1]
        manifest = rules.build_native_manifest(xml.parent.parent, tia_plc="CPU-02")
        normalized = {t["plc_tag"]: t for t in manifest["tags"]}
        self.assertEqual(set(normalized), set(tags))
        self.assertIn(dict(code="detached_xml"), manifest["warnings"])
        self.assertEqual(rules.build_native_manifest(xml)["summary"]["tag_count"], len(tags))
        for i, (_, canonical, kind, _) in enumerate(cases):
            key = f"TO_T{i}"
            tag, row = tags[key], normalized[key]
            self.assertEqual((tag.eligibility, tag.canonical_type, tag.mcgs_kind), ("eligible", canonical, kind))
            self.assertEqual(row["recommended_access"], "read")
            self.assertEqual(tag.access, "RO")
            self.assertIsNot(tag.external_writable, True)
            self.assertFalse(row["write_intent_verified"])
        self.assertEqual([tags[f"TO_T{i}"].string_length for i in range(4)], [1, 1, 254, 16382])
        self.assertEqual((tags["TO_T0"].address_area, tags["TO_T0"].bit_offset), ("I", 0))
        self.assertEqual((tags["TO_T1"].byte_offset, tags["TO_T2"].address_area), (12, "I"))
        self.assertEqual(tags["TO_T11"].address_area, "Q")
        self.assertEqual(tags["Long"].eligibility, "pending_validation")

    def test_ambiguous_duplicate_in_one_table_keeps_both_flags_and_unrelated_tags(self):
        self.raw = self.work / "tables"
        self.raw.mkdir()
        (self.raw / "signals.xml").write_text("""<SW.Tags.PlcTagTable Name="Signals">
            <SW.Tags.PlcTag Name="RPM" DataTypeName="Int" LogicalAddress="%MW10"/>
            <SW.Tags.PlcTag Name="RPM" DataTypeName="Int" LogicalAddress="%MW12"/>
            <SW.Tags.PlcTag Name="Ready" DataTypeName="Bool"/></SW.Tags.PlcTagTable>""", "utf-8")
        (self.raw / "tag_attributes.json").write_text(json.dumps(
            {"Signals": {"RPM": {"ExternalWritable": False}, "RPM#2": {"ExternalWritable": True}}}), "utf-8")
        tags = self.scan()
        self.assertEqual(tags["Ready"].eligibility, "eligible")
        self.assertEqual([tags[k].external_writable for k in ("RPM", "RPM#2")], [False, True])
        for name in ("RPM", "RPM#2"):
            self.assertEqual(tags[name].eligibility, "pending_validation")
            self.assertEqual(tags[name].symbol_parts, ["RPM"])
        self.assertTrue(self.adapter.last_receipt["partial_export"])
        manifest = _skill()[1].build_native_manifest(self.raw)
        self.assertEqual(manifest["summary"]["support_counts"], {"eligible": 1, "pending_validation": 2})

    def test_filter_runs_before_heavy_or_unresolved_branches(self):
        xml = self.work / "mixed.xml"
        xml.write_text("""<SW.Blocks.ArrayDB Name="Mixed"><AttributeList><Interface><Sections>
            <Section Name="Static"><Member Name="Good" Datatype="ARRAY[1..1,1..1,1..1,1..1,1..1,1..1] OF Int"/>
            <Member Name="Reserved" Datatype="&quot;OpaqueType&quot;"/>
            <Member Name="Big" Datatype="Array[0..1000000] of Bool"/>
            <Member Name="Empty" Datatype="Struct"/><Member Name="Unknown" Datatype="Array[0..BOUND] of Real"/>
            </Section></Sections></Interface></AttributeList></SW.Blocks.ArrayDB>""", "utf-8")
        adapter = TiaPortalAdapter()
        self.binding.plc_filter = {"path_prefix": ""}
        tags = adapter.collect(self.binding, raw_root=xml)
        self.assertEqual(len(tags), 5)
        self.assertEqual(sum(t.eligibility == "eligible" for t in tags), 1)
        self.assertEqual(sum(t.eligibility == "pending_validation" for t in tags), 4)
        issues = {i["code"] for i in adapter.last_receipt["warnings"]}
        self.assertTrue({"array_expansion_limit", "array_bounds_unresolved",
                         "structure_members_unresolved", "unsupported_or_unresolved_datatype"} <= issues)
        self.binding.plc_filter = {"include_prefixes": ["Mixed.Good["]}
        tags = adapter.collect(self.binding, raw_root=xml)
        self.assertEqual([t.symbolic_path for t in tags], ["Mixed.Good[1,1,1,1,1,1]"])
        self.assertEqual(tags[0].container_kind, "array_db")
        self.assertFalse(adapter.last_receipt["warnings"])

    def test_snapshot_keys_dynamic_versions_archive_and_portable_paths(self):
        rules = _skill()[1]
        marker = self.work / "Saved.ALS28_2"
        marker.write_bytes(b"synthetic marker")
        digest = hashlib.sha256(marker.read_bytes()).hexdigest()
        project = {"path": str(marker), "saved_last_modified_utc": "rev"}
        target = self.work / "copy" / marker.name
        capture = {"snapshot": {"project_path": str(target), "saved_native_revision": "rev"}}
        files = {marker.name: dict(sha256_copy=digest, sha256_before=digest.upper(), sha256_after=digest)}
        evidence = dict(files=files, source_before_snapshot_destination_and_source_after_hashes_identical=True)
        for key in ("project", "project_path", "als28_2"):
            data = dict(evidence, **{"source_" + key: str(self.work / "nested" / ".." / marker.name),
                                     "snapshot_" + key: str(target)})
            actual = rules.snapshot_fingerprints(data, project, capture)
            self.assertEqual(actual, {marker.name: digest})
            rules.check_snapshot(marker, actual)
        with self.assertRaisesRegex(ValueError, "不一致"):
            rules.snapshot_fingerprints(dict(data, source_project=str(target)), project, capture)
        archive = marker.with_suffix(".ZAP28_2")
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("path/to/" + marker.name, marker.read_bytes())
            zipped.writestr("path/to/system/pedata.PLF", b"store")
        actual["System/PEData.plf"] = hashlib.sha256(b"store").hexdigest()
        rules.check_snapshot(archive, actual)
        entire = {archive.name: hashlib.sha256(archive.read_bytes()).hexdigest()}
        rules.check_snapshot(archive, entire)
        with self.assertRaisesRegex(ValueError, "路径"):
            rules.check_snapshot(archive, dict(actual, **{"../x": digest}))
        with zipfile.ZipFile(archive, "a") as zipped:
            zipped.writestr("path/to/System/PEData.plf", b"changed")
        with self.assertRaisesRegex(ValueError, "重复"):
            rules.check_snapshot(archive, actual)
        with self.assertRaisesRegex(ValueError, "不匹配"):
            rules.check_snapshot(archive, entire)

    def test_reject_incomplete_wrong_cpu_changed_or_unstable_receipts(self):
        self.scan()
        previous = self.db.list_blocks(self.binding.binding_id)
        evidence = self.raw / "collector_receipt.json"
        for section, key, value in [
            ("capture", "saved_revision_stable", False), ("capture", "db_inventory", ["不同DB"]),
            ("project", "is_modified", True), (None, "cpu_name", "PLC_2"),
            (None, "schema", "unknown"),
        ]:
            with self.subTest(key=key):
                data = self._receipt(self.raw)
                (data[section] if section else data)[key] = value
                evidence.write_text(json.dumps(data), "utf-8")
                with self.assertRaises(ValueError):
                    self.scan()
        evidence.write_text(json.dumps(self._receipt(self.raw)), "utf-8")
        shutil.copyfile(self.raw / "changed_DB.xml.input", self.raw / "db/DB_工艺.xml")
        with self.assertRaisesRegex(ValueError, "XML"):
            self.scan()
        self.assertEqual(self.db.list_blocks(self.binding.binding_id), previous)

    def test_collector_contract_and_cache_handoff(self):
        calls = []

        def collector(args, **options):
            self.assertFalse(options.get("shell"))
            self.assertTrue(options["capture_output"])
            calls.append(args)
            data = {"ok": True, "schema": "tia-openness-collector/v1", "command": args[1]}
            if args[1] == "list-sessions":
                data.update(sessions=[])
            elif args[1] == "inspect":
                data.update(cpus=[{"name": "PLC_1"}])
            else:
                root = Path(args[args.index("--out-dir") + 1])
                if not root.exists():
                    shutil.copytree(self.raw, root)
                data = self._receipt(root)
                (root / "collector_receipt.json").write_text(json.dumps(data), "utf-8-sig")
            return CompletedProcess(args, 0, json.dumps(data), "")

        with patch("subprocess.run", side_effect=collector):
            self.assertEqual(self.adapter.list_sessions()["sessions"], [])
            self.assertEqual(self.adapter.inspect(self.binding.plc_project_path)["cpus"][0]["name"], "PLC_1")
            tags = self.adapter.collect(self.binding)
            self.assertEqual(tags[0].source_modified_utc, "2026-12-11T08:50:00Z")
            self.assertEqual(self.adapter.collect(self.binding), tags)
            self.adapter.collect(self.binding, force_full=True)
            self.adapter.inspect(self.binding.plc_project_path, allow_headless_open=True)
        self.assertEqual(calls[0][1:], ["list-sessions"])
        for args in calls[1:5]:
            self.assertIn("--attach", args)
            self.assertNotIn("--allow-headless-open", args)
        self.assertIn("--allow-headless-open", calls[-1])
        self.assertEqual(calls[2][calls[2].index("--cpu") + 1], "PLC_1")
        self.assertIn("--cache-index", calls[3])
        self.assertEqual(Path(calls[3][calls[3].index("--cache-index") + 1]),
                         Path(calls[2][calls[2].index("--out-dir") + 1]) / "collector_receipt.json")
        self.assertIn("--force-full", calls[4])

    def test_collector_failure_propagates_diagnostic_without_retry(self):
        failed = CompletedProcess([], 1, '{"ok":false,"error_code":"PROJECT_NOT_OPEN","error":"请打开工程"}', "")
        with patch("subprocess.run", return_value=failed) as execute:
            with self.assertRaisesRegex(RuntimeError, "未检测到博图已打开该工程.*后台只读打开"):
                self.adapter.collect(self.binding)
            execute.assert_called_once()
        self.assertEqual(self.db.list_blocks(self.binding.binding_id), [])

    def test_uncompiled_block_export_error_identifies_block_and_preserves_cache(self):
        self.scan()
        cache = self.db.list_blocks(self.binding.binding_id)
        message = "Inconsistent blocks and PLC data types (UDT) cannot be exported."
        for error, name in [
            ("DB_工艺: Error when calling method 'Export'.\r\n" + message, "DB_工艺"),
            ('"UDT_温区"：' + message.upper(), "UDT_温区"),
            (message, ""),
            ("DB_工艺: Access denied.", None),
        ]:
            with self.subTest(error=error):
                failed = json.dumps(dict(ok=False, error_code="EXPORT_FAILED", error=error))
                with patch("subprocess.run", return_value=CompletedProcess([], 1, failed, "")) as invoke:
                    with self.assertRaises(RuntimeError) as caught:
                        self.adapter.collect(self.binding)
                invoke.assert_called_once()
                if name is None:
                    self.assertIn("EXPORT_FAILED: DB_工艺: Access denied.", str(caught.exception))
                else:
                    subject = f"博图块 {name} " if name else "博图块或 PLC 数据类型（UDT）"
                    self.assertEqual(str(caught.exception),
                                     subject + "尚未编译（不一致状态），请先在博图按 Ctrl+B 编译并 Ctrl+S 保存后再扫描同步")
                self.assertEqual(self.db.list_blocks(self.binding.binding_id), cache)
