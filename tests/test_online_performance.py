"""Scan-scoped reuse and timing evidence. Never contact an editor or collector."""
from dataclasses import replace
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engine.adapters.hmi import driver_registry, mcgs_stu_bridge as stu
from engine.core.execution import public_evidence
from engine.core.orchestrator import Orchestrator
from engine.core.registry_db import RegistryDB
from engine.core.sync_trace import current_scan, scan_trace
from engine.ir.models import BindingConfig
from tests.fake_hmi import install_fakes


class ScanPerformanceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = RegistryDB(self.root / "registry.db")
        self.addCleanup(self.db.close)
        self.engine = install_fakes(Orchestrator(self.db))
        self.addCleanup(self.engine.close)
        self.project = self.root / "隔离.MCS"
        self.cfg = self.engine.save_binding(BindingConfig(hmi_device="设备0",
            name="仅回放", plc_cpu="PLC_1", plc_project_path=str(self.root / "PLC.ap21"),
            plc_filter={"raw_root": str(Path(__file__).parent / "fixtures")},
            hmi_project_path=str(self.project)))
        self.bid = self.cfg.binding_id

    def test_automatic_run_metrics_in_ledger_and_response_without_private_paths(self):
        plc = self.engine._plc(self.cfg)
        collect = plc.collect

        def replay(*args, **kwargs):
            tags = collect(*args, **kwargs)
            plc.last_receipt.update(reused_connection=True, connect_ms=1, collection_ms=120)
            return tags

        with patch.object(plc, "collect", side_effect=replay), patch(
                "engine.core.orchestrator.wait_for_saved_project", side_effect=AssertionError):
            result = self.engine.scan(self.bid, trigger="watch", auto_execute_safe=True)
        self.assertGreater(result["auto_applied_result"]["applied_count"], 0)
        self.assertIsNone(current_scan())
        receipt = self.db.list_runs(self.bid)[0]["receipt"]
        times = receipt["timings_ms"]
        for key in ("route", "verify", "tia", "s7_cache", "snapshot", "diff", "preflight", "backup",
                    "commit", "apply", "total"):
            self.assertGreaterEqual(times[key + "_ms"], 0)
        self.assertGreaterEqual(times["total_ms"], times["apply_ms"])
        self.assertEqual(receipt["collection"]["connect_ms"], 1)
        self.assertEqual(receipt["collection"]["collection_ms"], 120)
        self.assertIs(receipt["collection"]["reused_connection"], True)
        self.assertNotIn("raw_root", receipt["collection"])
        for evidence in (result, result["plan"], result["auto_applied_result"]):
            self.assertEqual(evidence["receipt"]["timings_ms"], times)
        self.assertEqual(public_evidence({"receipt": {"timings_ms": {"route_ms": "private",
                         "connection": 2}}})["receipt"]["timings_ms"], {})

    def test_failure_resets_scope_and_persists_elapsed_without_execution(self):
        with patch.object(self.engine, "_route", side_effect=ValueError("连接变化")):
            with self.assertRaisesRegex(ValueError, "连接变化"):
                self.engine.scan(self.bid)
        self.assertIsNone(current_scan())
        row = self.db.list_runs(self.bid)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["receipt"]["timings_ms"]["apply_ms"], 0)
        self.assertGreaterEqual(row["receipt"]["timings_ms"]["total_ms"], 0)

    def test_driver_decoded_once_but_each_check_rehashes_and_pins_device(self):
        self.project.write_bytes(b"first")
        sha = hashlib.sha256(b"first").hexdigest()
        binding = replace(self.cfg, hmi_mode="online_stu")
        device = dict(device_row="1", device_name=binding.hmi_device,
                      ui_path="Siemens_S7plus_1200_1500_Tag.ui")
        report = dict(project_sha256=sha, devices=[device])
        verify = driver_registry.verify_project_driver
        with patch.object(driver_registry, "_inspect", return_value=(report, {"1": "1"})) as read:
            with scan_trace(self.db):
                verify(binding)
                verify(binding, expected_sha256=sha)
                with self.assertRaisesRegex(ValueError, "设备名称"):
                    verify(replace(binding, hmi_device="设备1"))
                self.project.write_bytes(b"other")
                with self.assertRaisesRegex(ValueError, "工程已变化"):
                    verify(binding)
                self.assertEqual(read.call_count, 1)
            self.project.write_bytes(b"first")
            verify(binding)
            self.assertEqual(read.call_count, 2)

    def test_same_run_reuses_only_verified_catalogs_and_rechecks_identity(self):
        session = replace(self.cfg, hmi_mode="online_stu")
        bridge = stu.StuBridge(lambda *a: None)
        before = ({"devices": []}, {"records": []})
        with patch.object(stu, "_verify_stu_project", return_value=session), patch.object(
                stu.StuBridge, "from_binding", return_value=bridge), patch.object(
                bridge, "catalogs", return_value=before) as fetch, patch.object(
                stu, "_manifest", return_value={"tags": []}), patch.object(
                stu.McgsStuAdapter, "from_catalogs", return_value=[]) as validate, patch(
                "engine.adapters.hmi.s7_cache.match_catalog", return_value={}):
            with scan_trace(self.db) as trace:
                stu.read_online(session, raw_root=self.root)
                self.assertEqual(trace.preimage, (session, before))
                self.assertTrue(trace.hmi_preview)
                stu._online_catalog(session, bridge, {}, catalogs=trace.preimage[1])
                self.assertEqual(validate.call_count, 2)
                self.assertEqual(fetch.call_count, 1)
            self.assertIsNone(trace.preimage)
            stu.read_online(session, raw_root=self.root)
            self.assertEqual(fetch.call_count, 2)

    def test_offline_driver_reuse_ends_after_read_only_snapshot(self):
        binding = replace(self.cfg, hmi_mode="offline_mcs")
        self.project.write_bytes(b"offline")
        device = dict(device_row="1", device_name=binding.hmi_device,
                      ui_path="Siemens_S7plus_1200_1500_Tag.ui")
        report = dict(project_sha256=stu._sha(self.project), devices=[device])
        with patch.object(driver_registry, "_inspect", return_value=(report, {"1": "1"})) as read:
            with scan_trace(self.db) as trace:
                for _ in range(2):
                    driver_registry.verify_project_driver(binding)
                self.assertEqual(read.call_count, 1)
                trace.snapshot_complete = True
                driver_registry.verify_project_driver(binding)
                self.assertEqual(read.call_count, 2)

    def test_queue_dispatch_is_part_of_command_not_added_to_engine_total(self):
        with scan_trace(self.db) as trace:
            trace.native_dispatch("compile", {"queue_dispatch_elapsed_ms": 121.639})
            trace.native_dispatch("project-save", {"queue_dispatch_elapsed_ms": 103.002})
            for invalid in (float("nan"), None, -1, "wrong", True):
                trace.native_dispatch("compile", {"queue_dispatch_elapsed_ms": invalid})
            metrics = public_evidence({"receipt": trace.finish()})["receipt"]["timings_ms"]
            self.assertAlmostEqual(metrics["sync_queue_ms"], 224.641)
            self.assertAlmostEqual(metrics["native_compile_ms"], 121.639)
            self.assertAlmostEqual(metrics["native_save_ms"], 103.002)


if __name__ == "__main__":
    unittest.main()
