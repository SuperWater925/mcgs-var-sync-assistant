from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engine.adapters.plc.inovance_ifa import InovanceIfaAdapter
from engine.adapters.plc.tia_portal import TiaPortalAdapter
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
        self.binding = self.db.save_binding(BindingConfig(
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
        self.assertEqual(tags["缺少权限"].eligibility, "pending_validation")
        batch = tags["DB_工艺.批次号"]
        self.assertEqual((batch.canonical_type, batch.string_length, batch.eligibility),
                         ("String", 20, "pending_validation"))
        self.assertEqual(self.adapter.last_receipt["support_counts"],
                         {"eligible": 10, "excluded": 4, "pending_validation": 2})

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
        shutil.copyfile(self.raw / "changed_DB.xml", self.raw / "db/DB_工艺.xml")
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
        self.assertNotIn("示例.参数", tags)
        self.assertIn("array_bounds_unresolved", [issue["code"] for issue in self.adapter.last_receipt["warnings"]])

    def test_missing_udt_does_not_look_like_deleted_members(self):
        self.scan()
        previous = self.db.list_blocks(self.binding.binding_id)
        (self.raw / "types/UDT_温区.xml").unlink()
        with self.assertRaisesRegex(ValueError, "UDT_温区"):
            self.scan()
        self.assertEqual(previous, self.db.list_blocks(self.binding.binding_id))

    def test_ifa_capability_has_no_empty_fallback(self):
        other = InovanceIfaAdapter()
        self.assertFalse(other.capabilities.implemented)
        self.assertIn("9000", other.capabilities.live_source)
        with self.assertRaises(NotImplementedError):
            other.collect(replace(self.binding, plc_platform="inovance_ifa"))

    def _receipt(self, root):
        stamp = "2026-12-11T08:50:00Z"
        return {
            "ok": True, "schema": "tia-openness-collector/v1", "command": "export",
            "access_mode": "attach", "cpu_name": "PLC_1", "raw_root": str(root),
            "exported_count": 4, "reused_count": 0, "removed_count": 0, "elapsed_ms": 1400,
            "project": {"path": self.binding.plc_project_path, "tia_major_version": 21,
                        "process_id": 12345, "saved_last_modified_utc": stamp},
            "capture": {"saved_revision_stable": True, "db_inventory": ["DB_工艺"],
                        "tag_table_inventory": ["默认变量表"], "udt_inventory": ["UDT_温区"]},
            "cache_index": {
                path.relative_to(root).as_posix(): {"collection": path.parent.name, "name": path.stem,
                                                  "modified_utc": stamp, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                for path in root.glob("*/*.xml")
            },
        }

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
        shutil.copyfile(self.raw / "changed_DB.xml", self.raw / "db/DB_工艺.xml")
        with self.assertRaisesRegex(ValueError, "XML"):
            self.scan()
        self.assertEqual(self.db.list_blocks(self.binding.binding_id), previous)

    def test_collector_contract_and_cache_handoff(self):
        calls = []

        def collector(args, **options):
            self.assertFalse(options.get("shell"))
            self.assertEqual(options["encoding"], "utf-8-sig")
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
            with self.assertRaisesRegex(RuntimeError, "PROJECT_NOT_OPEN.*请打开工程"):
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
