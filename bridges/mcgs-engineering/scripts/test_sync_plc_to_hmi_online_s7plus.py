"""Contract tests for online Siemens planning, checked persistence and readback."""
from contextlib import redirect_stdout
import copy
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import sync_plc_to_hmi_online as online


DEVICE = "设备0"
OLD = "PLC.Tags.Old"
NEW = "PLC.Tags.HeaterReady"
SECOND = "PLC.Blocks.Preheat.Temperature"
SOURCE_BYTES = b"AGLINK\x00\x00" + bytes(range(24))
CACHE_SHA = online.sha256_bytes(SOURCE_BYTES)


def channel(index, tag, variable, kind=1):
    return {"vector_index": index, "ch_index": index, "tag_name": tag, "var_name": variable,
            "extra_name": "", "var_type": kind, "data_type": kind + 5, "rw_dir": 1, "comment": ""}


def variable(index, name, kind=1):
    return {"index": index, "native_id": index + 20, "name": name, "native_type": kind,
            "comment": "", "unit": "", "initial_text": ""}


def plan_row(tag, var, *, existing=False, kind=1, create=True):
    return {"tag": tag, "var_name": var, "native_type": kind, "data_type": kind + 5, "rw_dir": 1,
            "existing_channel": existing, "create_variable": create}


class FakeStu:
    def __init__(self):
        self.calls = []
        self.rows = [plan_row(NEW, "炉准备"), plan_row(SECOND, "预热温度", kind=2)]
        self.before = [channel(0, OLD, "炉旧值")]
        self.after = self.before + [channel(1, NEW, "炉准备"), channel(2, SECOND, "预热温度", kind=2)]
        self.before_data = [variable(0, "炉旧值")]
        self.after_data = self.before_data + [variable(1, "炉准备"), variable(2, "预热温度", kind=2)]
        self.sibling_channels = [channel(0, "Tag.Other", "其它对象")]
        self.plan_changes = {}
        self.catalog_changes = {}
        self.target_changes = {}
        self.applied_changes = {}
        self.compile_changes = {}
        self.before_compile_changes = {}
        self.save_changes = {}
        self.f4_direction_changes = {}
        self.post_save_channels = None
        self.apply_seen = False
        self.save_seen = False
        self.sibling_changed = False
        self.wrong_driver = False
        self.ambiguous_device = False
        self.bad_page = False
        self.missing_feature = None
        self.data_dirty = 0

    def call(self, op, project, options=None, timeout=0, request_id=None, *, attest_engine=False):
        self.calls.append((op, options, attest_engine))
        if op == "capabilities":
            features = dict.fromkeys(
                ("device-catalog", "data-catalog", "data-create-batch", "device-freetag-import",
                 online.DEVICE_S7PLUS_PLAN_COMMAND, online.DEVICE_S7PLUS_IMPORT_COMMAND, "compile", "project-save"),
                {"state": "located"},
            )
            features.pop(self.missing_feature, None)
            return {"ok": True, "features": features}
        if op == "device-catalog":
            rows = self.after if self.apply_seen else self.before
            if self.save_seen and self.post_save_channels is not None:
                rows = self.post_save_channels
            target = dict(name=DEVICE, is_tag_device=True, channels=rows, channel_count=len(rows),
                          bound_channel_count=sum(bool(row["var_name"]) for row in rows),
                          ui_path="C:/Vendor/" + ("inovance.ui" if self.wrong_driver else "Siemens_S7Plus.Tag.9.ui"))
            target.update(self.target_changes)
            sibling = dict(name=DEVICE if self.ambiguous_device else "设备1", is_tag_device=True,
                           channels=[] if self.sibling_changed and self.save_seen else self.sibling_channels)
            sibling["channel_count"] = len(sibling["channels"])
            devices = [target] if "device" in options else [target, sibling]
            return {"ok": True, "device_count": len(devices), "total_device_count": 2,
                    "device_doc_dirty": 0, "devices": copy.deepcopy(devices)} | self.catalog_changes
        if op == "data-catalog":
            records = self.after_data if self.apply_seen else self.before_data
            offset = options["offset"]
            end = min(offset + 1, len(records))
            return {"ok": True, "records": copy.deepcopy(records[offset:end]), "offset": offset,
                    "data_count": len(records), "data_module_dirty": 0 if self.save_seen else self.data_dirty,
                    "next_offset": 0 if self.bad_page else end if end < len(records) else None}
        if op in (online.DEVICE_S7PLUS_PLAN_COMMAND, online.DEVICE_S7PLUS_IMPORT_COMMAND):
            changes = self.plan_changes if op == online.DEVICE_S7PLUS_PLAN_COMMAND else self.applied_changes
            count = sum(not item["existing_channel"] for item in self.rows)
            creates = sum(item["create_variable"] for item in self.rows)
            receipt = {"ok": True, "apply_available": True, "aglink_loaded": True,
                       "cache_sha256": CACHE_SHA, "tia_project_alias_used": False,
                       "channels": copy.deepcopy(self.rows), "selected_count": len(self.rows),
                       "planned_channels_added": count, "planned_variables_created": creates,
                       "existing_channels_preserved": len(self.before), "naming_conflicts": [],
                       "channels_before_count": len(self.before),
                       "selected_existing_bindings_preserved": sum(
                           options["skip_existing_channels"] and row["existing_channel"] and bool(row["var_name"])
                           for row in self.rows),
                       "root_aliases": {"G2_PLC_1": "PLC"}, "live_project_key": "G2_PLC_1",
                       "native_parser_records": 32, "operation_phase": "complete",
                       "read_only": True, "write_attempted": False, "native_result_may_be_partial": False,
                       "unsupported_types": [], "status": "planned"}
            if "cache_out" in options:
                Path(options["cache_out"]).write_bytes(SOURCE_BYTES)
                receipt.update(cache_out=options["cache_out"], cache_out_sha256=CACHE_SHA)
            if op == online.DEVICE_S7PLUS_IMPORT_COMMAND:
                self.apply_seen = True
                receipt.update(status="imported_unsaved", saved=False, read_only=False, write_attempted=True,
                               tree_published=True, bindings_verified=True, channels_added=count,
                               channels_after_count=len(self.before) + count, variables_created=creates,
                               batch_size=options["batch_size"],
                               bound_channels_after_count=(sum(bool(row["var_name"]) for row in self.rows)
                                   + sum(bool(row["var_name"]) for row in self.before
                                         if not any(plan["tag"] == row["tag_name"] for plan in self.rows))))
            return receipt | changes
        if op == "device-freetag-import":
            self.apply_seen = True
            return {"ok": True}
        if op == "compile":
            if not self.apply_seen:
                return {"ok": True, "native_compile_verified": True, "errors": 0, "diagnostics": []} | self.before_compile_changes
            for row in self.after:
                if row["tag_name"] in self.f4_direction_changes:
                    row["rw_dir"] = self.f4_direction_changes[row["tag_name"]]
            return {"ok": True, "native_compile_verified": True, "errors": 0, "diagnostics": []} | self.compile_changes
        if op == "project-save":
            self.save_seen = True
            return {"ok": True, "status": "project_saved", "project_saved": True,
                    "device_module_saved": True, "data_module_saved": True,
                    "device_dirty_after": False, "data_dirty_after": False, "root_dirty_after": False} | self.save_changes
        raise AssertionError(op)


class RecoveryStu(FakeStu):
    def __init__(self, engine_sha):
        super().__init__()
        self.engine_sha = engine_sha
        self.before = []
        self.after = [channel(0, NEW, "炉准备"), channel(1, SECOND, "预热温度", kind=2)]

    def call(self, op, project, *args, **kwargs):
        receipt = super().call(op, project, *args, **kwargs)
        return receipt | {"op": op, "engine_family": "McgsStu", "process_id": 2556, "creation_filetime": 273215,
                          "thread_id": 42, "editor_image_sha256": "1" * 64,
                          "bridge_bootstrap_scope_sha256": "2" * 64, "engine_sha256": self.engine_sha,
                          "engineering_delivery_scope_sha256": self.engine_sha, "project_path": str(project),
                          "application_project_path": str(project), "queue_automatic_retry": False,
                          "request_id": f"{self.engine_sha[0]}-{len(self.calls)}",
                          "queue_request_sha256": online.sha256_bytes(str(len(self.calls)).encode()),
                          "device": DEVICE}


class S7PlusOnlineTests(unittest.TestCase):
    def test_sparse_vectors_status_and_selective_direction_readback(self):
        tag = "Cell.Tags.T.Flow"
        status = dict(channel(0, "", ""), ch_index=-2)
        row = channel(8, tag, "Flow")
        before = {"channels": [status, row]}
        after = {"channels": [status, dict(row, rw_dir=0)]}
        plan = {tag: dict(plan_row(tag, "Flow", existing=True, create=False), rw_dir=0)}
        check = online.s7plus_channel_readback
        self.assertTrue(check(before, after, plan, [], [])["readback_ok"])
        self.assertFalse(check(before, after, {}, [], [])["readback_ok"])
        after["channels"][0] = dict(status, var_name="Unexpected")
        self.assertFalse(check(before, after, plan, [], [])["readback_ok"])
        with self.assertRaises(RuntimeError):
            online.s7plus_channels({"channels": [status, dict(row, vector_index=0)]})

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project, self.cache = self.root / "fixture.MCS", self.root / "source.aglink"
        self.project.write_bytes(b"isolated target")
        self.cache.write_bytes(SOURCE_BYTES)
        self.out = self.root / "run"
        self.bridge = FakeStu()

    def invoke(self, *flags, source=None, legacy=False):
        if source is None:
            source = ("--aglink-cache", str(self.cache))
        driver = () if legacy else ("--driver", online.S7PLUS_DRIVER)
        argv = ["sync", *driver, "--connection", str(self.root / "connection.json"),
                "--project", str(self.project), "--out-dir", str(self.out), *source, *flags]
        output = io.StringIO()
        with patch.object(online, "OnlineStuBridge", return_value=self.bridge), redirect_stdout(output):
            code = online.main(argv)
        printed = json.loads(output.getvalue())
        self.assertEqual(printed, online.read_json(self.out / "online_sync_report.json"))
        return code, printed

    @property
    def operations(self):
        return [op for op, _, _ in self.bridge.calls]

    def configure_g2_direction(self):
        driver = self.root / "Siemens_S7Plus.Tag.9.ui"
        driver.write_bytes(b"exact witnessed driver fixture")
        self.bridge.catalog_changes["editor_image_sha256"] = "ab" * 32
        self.bridge.target_changes.update(ui_path=str(driver), ui_module_loaded=True)
        self.bridge.plan_changes["driver_location"] = {"image_path": str(driver), "loaded_bytes_verified": True}
        for row in self.bridge.rows + self.bridge.after:
            row["rw_dir"] = 2

    def test_g2_defaults_to_vendor_direction_with_exact_f4_readback(self):
        self.configure_g2_direction()
        status, report = self.invoke("--import-all")
        self.assertEqual(status, 0, report)
        self.assertEqual(report["stages"]["direction_policy"]["driver_path"], self.bridge.target_changes["ui_path"])
        self.assertTrue(report["stages"]["before_save_readback_verify"]["readback_ok"])
        self.assertTrue(report["stages"]["readback_verify"]["readback_ok"])

    def test_native_direction_must_preserve_explicit_read_only_selection(self):
        self.configure_g2_direction()
        self.bridge.rows = self.bridge.rows[:1]
        self.bridge.after = self.bridge.after[:2]
        self.bridge.after_data = self.bridge.after_data[:2]
        tags = self.root / "select.json"
        tags.write_text(json.dumps([{"tag": NEW, "var_name": "炉准备", "rw_dir": 0}]), encoding="utf-8")
        status, report = self.invoke("--tags-file", str(tags))
        self.assertEqual(status, 1, report)
        self.assertIn("changed the requested read/write direction", report["errors"][0])
        self.assertNotIn(online.DEVICE_S7PLUS_IMPORT_COMMAND, self.operations)

        self.bridge.calls.clear()
        status, report = self.invoke("--tags-file", str(tags), "--s7plus-direction-policy", "native")
        self.assertEqual(status, 1, report)
        self.assertIn("changed the requested read/write direction", report["errors"][0])
        self.assertNotIn(online.DEVICE_S7PLUS_IMPORT_COMMAND, self.operations)
        for op, payload, _ in self.bridge.calls:
            if op in online.S7PLUS_OPS:
                self.assertEqual(payload["tags"], [{"tag": NEW, "var_name": "炉准备", "rw_dir": 0}])

    def test_g2_gate_requires_a_verified_native_plan_and_rejects_direction_drift(self):
        self.configure_g2_direction()
        self.bridge.plan_changes["driver_location"]["loaded_bytes_verified"] = False
        status, report = self.invoke("--import-all", "--s7plus-direction-policy", "native")
        self.assertEqual(status, 1, report)
        self.assertIn("did not attest the loaded driver", report["errors"][0])
        self.assertNotIn(online.DEVICE_S7PLUS_IMPORT_COMMAND, self.operations)

        self.bridge.plan_changes["driver_location"]["loaded_bytes_verified"] = True
        self.bridge.rows[0]["rw_dir"] = 0
        status, report = self.invoke("--import-all")
        self.assertEqual(status, 1, report)
        self.assertFalse(report["stages"]["before_save_readback_verify"]["readback_ok"])
        self.assertNotIn("project-save", self.operations)

    def test_evidence_for_g2_direction_does_not_extend_to_another_build(self):
        self.configure_g2_direction()
        Path(self.bridge.target_changes["ui_path"]).write_bytes(b"another driver build")
        self.bridge.rows[0]["rw_dir"] = self.bridge.after[1]["rw_dir"] = 0
        status, report = self.invoke("--import-all", "--s7plus-direction-policy", "native")
        self.assertEqual(status, 0, report)
        self.assertNotIn("expected_cold_open_rw_dir", report["stages"]["direction_policy"])
        self.assertTrue(report["stages"]["readback_verify"]["readback_ok"])

    def test_full_pipeline_binds_engine_and_verifies_all_paginated_rows(self):
        cache_out = self.root / "output.aglink"
        status, report = self.invoke("--import-all", "--include-udts", "--batch-size", "3500", "--cache-out", str(cache_out))
        self.assertEqual(status, 0, report)
        self.assertEqual(self.operations, [
            "capabilities", "device-catalog", "data-catalog", online.DEVICE_S7PLUS_PLAN_COMMAND,
            "compile", online.DEVICE_S7PLUS_IMPORT_COMMAND, "compile", "device-catalog", "project-save", "device-catalog",
            "data-catalog", "data-catalog", "data-catalog",
        ])
        wire_plan, wire_apply = self.bridge.calls[3][1], self.bridge.calls[5][1]
        self.assertEqual(set(wire_apply) - set(wire_plan), {"batch_size", "save", "cache_out"})
        self.assertIs(wire_apply["save"], False)
        self.assertEqual(wire_apply["batch_size"], 3500)
        self.assertEqual(self.bridge.calls[7][1], {"include_channels": True})
        self.assertEqual(self.bridge.calls[8][1], {"save_device": True, "save_data": True})
        self.assertTrue(report["stages"]["before_save_readback_verify"]["readback_ok"])
        self.assertTrue(all(attestation for _, _, attestation in self.bridge.calls))
        self.assertEqual(cache_out.read_bytes(), SOURCE_BYTES)
        self.assertEqual(report["stages"]["readback_verify"]["planned_channels"], 2)
        self.assertEqual(report["stages"]["readback_verify"]["variables_after"], 3)

    def test_dry_run_applies_union_selection_without_mutation(self):
        tags = self.root / "select.json"
        online.write_json(tags, {"tags": [{"tag": NEW, "var_name": "炉准备"}]})
        self.bridge.missing_feature = online.DEVICE_S7PLUS_IMPORT_COMMAND
        status, report = self.invoke("--path-prefix", "PLC.Blocks.Preheat.", "--tags-file", str(tags), "--dry-run")
        self.assertEqual(status, 0, report)
        self.assertEqual(self.operations, ["capabilities", "device-catalog", "data-catalog", online.DEVICE_S7PLUS_PLAN_COMMAND])
        self.assertEqual(self.bridge.calls[-1][1]["path_prefixes"], ["PLC.Blocks.Preheat."])
        self.assertIs(self.bridge.calls[-1][1]["import_all"], False)

    def test_compile_gate_keeps_diagnostics_and_never_saves(self):
        for fields in (
            {"native_compile_verified": False, "errors": 3},
            {"native_compile_verified": False, "errors": 0},
            {"native_compile_verified": True, "errors": False},
            {"native_compile_verified": True, "errors": 1},
            {"native_compile_verified": True, "errors": "0"},
            {"native_compile_verified": True, "errors": 0, "ok": False},
        ):
            with self.subTest(fields=fields):
                self.bridge = FakeStu()
                diagnostics = [{"object": "Device", "message": "原厂错误"}]
                self.bridge.compile_changes = fields | {"diagnostics": diagnostics}
                status, report = self.invoke("--import-all")
                self.assertEqual(status, 1, report)
                self.assertNotIn("project-save", self.operations)
                self.assertEqual(self.operations[-1], "compile")
                self.assertEqual(online.read_json(self.out / "06_compile.json")["diagnostics"], diagnostics)
                stage = report["stages"]["06_compile"]
                self.assertEqual((stage["failure"] if "failure" in stage else stage)["diagnostics"], diagnostics)

    def test_partial_timeout_report_prevents_replay_and_saving(self):
        self.bridge.applied_changes = {"ok": False, "status": "timeout", "transport_state": {
            "request_id": "original", "queue_request_sha256": "a" * 64, "automatic_retry": False,
        }}
        status, report = self.invoke("--import-all")
        self.assertEqual(status, 1, report)
        self.assertEqual(self.operations.count(online.DEVICE_S7PLUS_IMPORT_COMMAND), 1)
        self.assertEqual(self.operations.count("compile"), 1)
        self.assertNotIn("compile", self.operations[self.operations.index(online.DEVICE_S7PLUS_IMPORT_COMMAND):])
        self.assertNotIn("project-save", self.operations)
        self.assertEqual(report["stages"]["05_device_s7plus_import"]["failure"]["transport_state"]["request_id"], "original")

    def test_invalid_source_selection_supported_limits_or_bypasses_fail_before_bridge(self):
        for flags in ((), ("--import-all", "--batch-size", "2147483648"),
                      ("--import-all", "--tia-project"), ("--import-all", "--path-prefix", "PLC."),
                      ("--import-all", "--batch-size", "0")):
            with self.subTest(flags=flags):
                status, report = self.invoke(*flags)
                self.assertEqual(status, 1, report)
                self.assertFalse(self.operations)

    def test_missing_or_incomplete_catalog_stops_before_import(self):
        for property_name, last in (("wrong_driver", "device-catalog"), ("ambiguous_device", "device-catalog"),
                                    ("bad_page", "data-catalog")):
            with self.subTest(property_name=property_name):
                self.bridge = FakeStu()
                setattr(self.bridge, property_name, True)
                status, report = self.invoke("--import-all")
                self.assertEqual(status, 1, report)
                self.assertEqual(self.operations[-1], last)

    def test_native_conflict_or_incomplete_selection_never_imports(self):
        for updates in ({"status": "plan_conflicts", "naming_conflicts": [{"reason": "tag_not_found"}]},
                        {"selected_count": 3}, {"apply_available": False}, {"cache_sha256": "f" * 64}):
            with self.subTest(updates=updates):
                self.bridge = FakeStu()
                self.bridge.plan_changes = updates
                status, report = self.invoke("--import-all")
                self.assertEqual(status, 1, report)
                self.assertEqual(self.operations[-1], online.DEVICE_S7PLUS_PLAN_COMMAND)

    def test_unsaved_import_must_match_plan_before_compile(self):
        for updates in ({"cache_sha256": "f" * 64}, {"channels": []}, {"saved": True},
                        {"bindings_verified": False}, {"native_result_may_be_partial": True},
                        {"bound_channels_after_count": 0}, {"batch_size": 1}):
            with self.subTest(updates=updates):
                self.bridge = FakeStu()
                self.bridge.applied_changes = updates
                status, report = self.invoke("--import-all")
                self.assertEqual(status, 1, report)
                self.assertEqual(self.operations[-1], online.DEVICE_S7PLUS_IMPORT_COMMAND)

    def recovery_setup(self):
        tags = self.root / "resume-tags.json"
        online.write_json(tags, {"tags": [
            {"tag": NEW, "var_name": "炉准备", "rw_dir": 2},
            {"tag": SECOND, "var_name": "预热温度", "rw_dir": 0},
        ]})
        self.bridge = RecoveryStu("a" * 64)
        self.bridge.rows[0]["rw_dir"], self.bridge.rows[1]["rw_dir"] = 2, 0
        self.bridge.applied_changes = {
            "ok": False, "status": "native_write_indeterminate", "operation_phase": "create_channels", "batch_index": 0,
            "publish_disposition": "committed", "publish_raw_cache_verified": True, "variables_created": 1,
            "error": "S7Plus native channel creation readback differs: " + NEW,
            "channels_added": 0, "bindings_verified": False, "native_result_may_be_partial": True,
            "automatic_retry": False,
        }
        status, report = self.invoke("--tags-file", str(tags), "--batch-size", "1")
        self.assertEqual(status, 1, report)
        previous = self.out / "online_sync_report.json"
        self.out = self.root / "resumed"
        self.bridge = RecoveryStu("b" * 64)
        self.bridge.data_dirty = 1
        self.bridge.before = [channel(0, NEW, "") | {"data_type": 0, "rw_dir": 1, "comment": NEW}]
        self.bridge.after_data[1]["initial_text"] = "0"
        self.bridge.before_data = self.bridge.after_data[:2]
        self.bridge.rows[0].update(existing_channel=True, create_variable=False, rw_dir=2)
        self.bridge.rows[1]["rw_dir"] = 0
        self.bridge.after[0]["rw_dir"], self.bridge.after[1]["rw_dir"] = 2, 0
        return tags, previous

    def test_final_l_resume_refuses_failed_publication_release_in_original_plan(self):
        tags, previous = self.recovery_setup()
        path = previous.parent / "04_device_s7plus_plan.json"
        plan = json.loads(path.read_text(encoding="utf-8"))
        online.write_json(path, dict(plan, publish_cache_release_error="busy"))
        status, report = self.invoke("--tags-file", str(tags), "--resume-report", str(previous))
        self.assertEqual(status, 1, report)
        self.assertIn("release publication resources", report["errors"][0])
        self.assertNotIn(online.DEVICE_S7PLUS_IMPORT_COMMAND, self.operations)
        self.assertFalse(self.bridge.save_seen)

    def test_resumes_only_proven_first_batch_and_preserves_partial_variable_ids(self):
        tags, previous = self.recovery_setup()
        status, report = self.invoke("--tags-file", str(tags), "--resume-report", str(previous))
        self.assertEqual(status, 0, report)
        recover = report["stages"]["recovery_preimage"]
        self.assertEqual(recover["verified_placeholder_channels"], 1)
        self.assertFalse(recover["automatic_replay"])
        self.assertTrue(recover["data_module_dirty_before"])
        self.assertEqual(recover["failed_request_id"], "a-6")
        self.assertEqual(self.operations.count(online.DEVICE_S7PLUS_IMPORT_COMMAND), 1)
        native_plan_and_apply = [options for op, options, _ in self.bridge.calls if op in online.S7PLUS_OPS]
        self.assertTrue(all(options["skip_existing_channels"] is False for options in native_plan_and_apply))
        self.assertEqual(report["stages"]["before_save_readback_verify"]["channels_before"], 0)
        self.assertEqual(report["stages"]["readback_verify"]["variables_before"], 2)
        self.assertTrue(report["stages"]["readback_verify"]["readback_ok"])

    def test_resume_accepts_exact_partial_batch_with_clean_data_after_vendor_autosave(self):
        tags, previous = self.recovery_setup()
        self.bridge.data_dirty = 0
        status, report = self.invoke("--tags-file", str(tags), "--resume-report", str(previous))
        self.assertEqual(status, 0, report)
        self.assertFalse(report["stages"]["recovery_preimage"]["data_module_dirty_before"])
        self.assertEqual(report["stages"]["recovery_preimage"]["verified_partial_variables"], 1)
        self.assertEqual(self.operations.count(online.DEVICE_S7PLUS_IMPORT_COMMAND), 1)

    def test_dirty_partial_batch_requires_receipt_and_exact_placeholder_metadata(self):
        tags, previous = self.recovery_setup()
        status, report = self.invoke("--tags-file", str(tags))
        self.assertEqual(status, 1, report)
        self.assertNotIn(online.DEVICE_S7PLUS_IMPORT_COMMAND, self.operations)
        self.bridge.calls.clear()
        self.bridge.before[0]["rw_dir"] = 2
        status, report = self.invoke("--tags-file", str(tags), "--resume-report", str(previous))
        self.assertEqual(status, 1, report)
        self.assertIn("not the verified recovery placeholder", report["errors"][0])
        self.assertNotIn(online.DEVICE_S7PLUS_PLAN_COMMAND, self.operations)
        self.assertNotIn("project-save", self.operations)

    def test_f4_direction_drift_blocks_save_and_preserves_catalog_receipt(self):
        self.bridge.f4_direction_changes = {OLD: 0, NEW: 2}
        status, report = self.invoke("--import-all")
        self.assertEqual(status, 1, report)
        self.assertEqual(self.operations[-2:], ["compile", "device-catalog"])
        self.assertNotIn("project-save", self.operations)
        self.assertEqual(report["stages"]["06_compile"]["errors"], 0)
        before_save = report["stages"]["before_save_readback_verify"]
        self.assertFalse(before_save["readback_ok"])
        self.assertIn("Existing channel metadata or index changed: " + OLD, before_save["issues"])
        self.assertIn("Channel type, direction or binding does not match plan: " + NEW, before_save["issues"])
        evidence = online.read_json(self.out / "06b_device_catalog_before_save.json")
        self.assertEqual([row["rw_dir"] for row in evidence["devices"][0]["channels"]], [0, 2, 1])

    def test_post_save_readback_checks_whole_set_and_other_devices(self):
        self.bridge.post_save_channels = [self.bridge.after[0] | {"var_name": "损坏"}, self.bridge.after[1]]
        self.bridge.after_data[-1] = self.bridge.after_data[-1] | {"native_type": 3}
        self.bridge.sibling_changed = True
        status, report = self.invoke("--import-all")
        self.assertEqual(status, 1, report)
        issues = report["stages"]["readback_verify"]["issues"]
        self.assertIn("Missing channel: " + SECOND, issues)
        self.assertIn("Existing channel binding changed: " + OLD, issues)
        self.assertIn("Unrelated device identity or channels changed", issues)
        self.assertIn("project-save", self.operations)

    def test_full_import_preserves_existing_unbound_channel_and_binds_new_one(self):
        self.bridge.before += [channel(1, NEW, "")]
        self.bridge.after = self.bridge.before + [channel(2, SECOND, "预热温度", kind=2)]
        self.bridge.rows[0] = plan_row(NEW, "", existing=True, create=False)
        self.bridge.after_data = self.bridge.before_data + [variable(1, "预热温度", kind=2)]
        status, report = self.invoke("--import-all")
        self.assertEqual(status, 0, report)
        self.assertTrue(report["stages"]["readback_verify"]["readback_ok"])

    def test_plan_rebinding_an_existing_unbound_channel_never_imports(self):
        self.bridge.before += [channel(1, NEW, "")]
        self.bridge.rows[0] = plan_row(NEW, "意外绑定", existing=True)
        status, report = self.invoke("--import-all")
        self.assertEqual(status, 1, report)
        self.assertIn("would alter the existing binding", report["errors"][0])
        self.assertEqual(self.operations[-1], online.DEVICE_S7PLUS_PLAN_COMMAND)

    def test_readback_checks_bound_variable_type_and_identity(self):
        self.bridge.after_data[1] = self.bridge.after_data[1] | {"native_type": 3, "native_id": 20}
        status, report = self.invoke("--import-all")
        self.assertEqual(status, 1, report)
        issues = report["stages"]["readback_verify"]["issues"]
        self.assertIn(f"Missing bound variable or wrong variable type for {NEW}: 炉准备", issues)
        self.assertIn("Bound variable has an ambiguous ID: 炉准备", issues)

    def fixture_ap(self, name, version="20"):
        location = self.root / name
        (location / "System").mkdir(parents=True)
        ap = location / ("sample.ap" + version)
        ap.write_bytes(b"project copy")
        for file in ("PEData.idx", "PEData.plf", "PEData-1.plf"):
            (location / "System" / file).write_bytes(file.encode())
        return ap

    def test_ap_import_consumes_the_exact_detached_cache(self):
        ap = self.fixture_ap("ap")
        status, report = self.invoke("--import-all", source=("--tia-project", str(ap)))
        self.assertEqual(status, 0, report)
        plan, apply = self.bridge.calls[3][1], self.bridge.calls[5][1]
        self.assertEqual(plan["project_file"], str(ap))
        self.assertEqual(plan["cache_out"], apply["cache_file"])
        self.assertNotIn("project_file", apply)
        self.assertIn("System/PEData-1.plf", report["stages"]["source"]["sha256"])

    def test_dry_run_reports_verified_cache_output_for_both_sources(self):
        ap = self.fixture_ap("ap")
        for index, source in enumerate((("--tia-project", str(ap)), ("--aglink-cache", str(self.cache)))):
            with self.subTest(source=source):
                self.bridge = FakeStu()
                output = self.root / f"verified-{index}.aglink"
                status, report = self.invoke("--import-all", "--dry-run", "--cache-out", str(output), source=source)
                self.assertEqual(status, 0, report)
                self.assertEqual(report["stages"]["cache_out"], {"path": str(output), "sha256": CACHE_SHA})
                self.assertEqual(output.read_bytes(), SOURCE_BYTES)
                self.assertEqual(self.operations[-1], online.DEVICE_S7PLUS_PLAN_COMMAND)

    def test_ap21_alias_uses_verified_detached_cache_and_audits_follow_on(self):
        ap = self.fixture_ap("ap", "21")
        self.bridge.plan_changes = {"tia_project_alias_used": True}
        status, report = self.invoke("--import-all", source=("--tia-project", str(ap)))
        self.assertEqual(status, 0, report)
        self.assertTrue(report["ap21_alias_staged"])
        self.assertTrue(report["stages"]["04_device_s7plus_plan"]["ap21_alias_staged"])
        self.assertTrue(report["stages"]["05_device_s7plus_import"]["ap21_alias_staged"])
        self.assertEqual(report["stages"]["05_device_s7plus_import"]["source_cache_sha256"], CACHE_SHA)
        self.assertEqual(self.bridge.calls[3][1]["cache_out"], self.bridge.calls[5][1]["cache_file"])

    def test_ap21_alias_requires_exact_project_root_and_positive_parser_count(self):
        ap = self.fixture_ap("ap", "21")
        for changes in (
            {"live_project_key": "wrong"},
            {"root_aliases": {"G2_PLC_1": "Different", "Other": "PLC2"}},
            {"root_aliases": {"Wrong": "PLC"}},
            {"native_parser_records": 0},
        ):
            with self.subTest(changes=changes):
                self.bridge = FakeStu()
                self.bridge.plan_changes = {"tia_project_alias_used": True, **changes}
                status, report = self.invoke("--import-all", source=("--tia-project", str(ap)))
                self.assertEqual(status, 1, report)
                self.assertIn("verified G2 PLC root", report["errors"][0])
                self.assertFalse(report["ap21_alias_staged"])
                self.assertEqual(self.operations[-1], online.DEVICE_S7PLUS_PLAN_COMMAND)

    def test_explicit_read_only_direction_is_verified_before_import(self):
        tags = self.root / "read-only.json"
        online.write_json(tags, {"tags": [{"tag": NEW, "rw_dir": 0}, {"tag": SECOND, "rw_dir": 2}]})
        status, report = self.invoke("--tags-file", str(tags))
        self.assertEqual(status, 1, report)
        self.assertIn("changed the requested read/write direction", report["errors"][0])
        self.assertEqual(self.operations[-1], online.DEVICE_S7PLUS_PLAN_COMMAND)
        self.bridge = FakeStu()
        for index, direction in enumerate((0, 2)):
            self.bridge.rows[index]["rw_dir"] = direction
            self.bridge.after[index + 1]["rw_dir"] = direction
        status, report = self.invoke("--tags-file", str(tags))
        self.assertEqual(status, 0, report)
        self.assertEqual([row["rw_dir"] for row in self.bridge.calls[5][1]["tags"]], [0, 2])

    def test_latest_snapshot_discovery_reads_markers_and_skips_tampered_copy(self):
        sources = [self.fixture_ap(name, "21") for name in ("older", "newer", "tampered")]
        for i, project in enumerate(sources, start=1):
            proof = {
                "snapshot_ap21": str(project),
                "source_ap21": str(self.root / "original.ap21"),
                "read_finished": f"2026-12-0{i}T06:00:00+08:00",
                "source_tree_file_identity_length_and_last_write_unchanged": True,
                "source_before_snapshot_destination_and_source_after_hashes_identical": True,
                "engineering_save_markers": {key: {"sha256_copy": val}
                                             for key, val in online.tia_source_hashes(project).items()},
            }
            online.write_json(project.parent / "snapshot_evidence.json", proof)
        sources[2].write_bytes(b"changed after snapshot")
        with patch.dict(online.os.environ, {"MCGS_TIA_SNAPSHOT_ROOT": str(self.root)}):
            status, report = self.invoke("--import-all", "--dry-run", source=("--tia-project",))
        self.assertEqual(status, 0, report)
        self.assertEqual(report["stages"]["source"]["path"], str(sources[1]))

    def test_unsaved_memory_import_honors_skipped_operations(self):
        self.bridge.catalog_changes["device_doc_dirty"] = 1
        code, report = self.invoke("--import-all", "--allow-dirty", "--no-save", "--no-compile")
        self.assertEqual(code, 0, report)
        self.assertEqual(report["status"], "imported_unsaved")
        self.assertFalse(report["saved"])
        self.assertFalse(report["native_compile_verified"])
        self.assertTrue(report["stages"]["readback_verify"]["readback_ok"])
        self.assertNotIn("compile", self.operations)
        self.assertNotIn("project-save", self.operations)

    def test_compile_compares_error_identity_and_count(self):
        failure = {"object": "Old page", "message": "old"}
        for message, status in (("old", 0), ("new", 1)):
            with self.subTest(message=message):
                self.bridge = FakeStu()
                common = dict(errors=1, native_compile_executed=True, native_compile_verified=False)
                self.bridge.before_compile_changes = dict(common, diagnostics=[failure])
                self.bridge.compile_changes = dict(common, diagnostics=[dict(failure, message=message),
                                                                          {"severity": "警告", "message": "提示"}])
                code, report = self.invoke("--import-all")
                self.assertEqual(code, status, report)
                self.assertEqual(self.operations.count("compile"), 2)
                if not status:
                    self.assertEqual(report["stages"]["compile_delta"]["new_errors"], 0)
                    self.assertFalse(report["native_compile_verified"])
                    self.assertIn("project-save", self.operations)
                else:
                    self.assertIn("F4", report["errors"][0])
                    self.assertNotIn("project-save", self.operations)

    def test_final_l_failed_plan_release_stops_before_import_compile_or_save(self):
        for change in (dict(publish_cache_release_error="busy"), dict(publish_detached_release_error="busy"),
                       dict(publish_disposition="prepared", publish_detached_released=False)):
            with self.subTest(change=change):
                self.bridge = FakeStu()
                self.out = self.root / next(iter(change))
                self.bridge.plan_changes.update(change)
                status, report = self.invoke("--import-all")
                self.assertNotEqual(status, 0)
                self.assertIn("release publication resources", str(report))
                self.assertEqual(self.operations[-1], online.DEVICE_S7PLUS_PLAN_COMMAND)
                self.assertFalse(self.bridge.apply_seen or self.bridge.save_seen)

    def test_f3_m_root_pinned_through_plan_import_before_save_and_saved_catalog(self):
        self.bridge.ambiguous_device = True
        self.bridge.target_changes.update(full_path=[DEVICE])
        self.bridge.plan_changes.update(device=DEVICE, full_path=[DEVICE])
        self.bridge.applied_changes.update(device=DEVICE, full_path=[DEVICE])
        call = self.bridge.call

        def wire(op, *args, **kwargs):
            receipt = call(op, *args, **kwargs)
            if op == "device-catalog":
                receipt["devices"][1].update(full_path=["COM2", DEVICE],
                                              ui_path=receipt["devices"][0]["ui_path"])
            return receipt

        self.bridge.call = wire
        status, report = self.invoke("--import-all", "--device", DEVICE, "--stu-device-path", json.dumps([DEVICE]))
        self.assertEqual(status, 0, report)
        self.assertEqual(self.operations.count("device-catalog"), 3)
        self.assertEqual([opts["full_path"] for op, opts, _ in self.bridge.calls
                          if op in (online.DEVICE_S7PLUS_PLAN_COMMAND, online.DEVICE_S7PLUS_IMPORT_COMMAND)],
                         [[DEVICE], [DEVICE]])
        self.assertTrue(report["stages"]["before_save_readback_verify"]["readback_ok"])
        self.assertTrue(report["stages"]["readback_verify"]["readback_ok"])

    def test_f3_m_mismatched_plan_stops_before_import(self):
        self.bridge.target_changes.update(full_path=[DEVICE])
        self.bridge.plan_changes.update(device=DEVICE, full_path=["COM2", DEVICE])
        status, report = self.invoke("--import-all", "--device", DEVICE, "--stu-device-path", json.dumps([DEVICE]))
        self.assertNotEqual(status, 0)
        self.assertIn("different Stu device path", str(report))
        self.assertFalse(self.bridge.apply_seen or self.bridge.save_seen)

    def test_f3_m_root_and_nested_names_need_distinct_segmented_paths(self):
        def device(path):
            return dict(name=path[-1], full_path=path, ui_path="Family_S7+.V2.ui",
                        is_tag_device=True, channels=[], channel_count=0, bound_channel_count=0)
        root, child, literal = map(device, (["PLC"], ["COM2", "PLC"], ["COM2/PLC"]))
        catalog = dict(devices=[child, root, literal], device_count=3, total_device_count=3)
        for target in catalog["devices"]:
            path = target["full_path"]
            with self.subTest(path=path):
                self.assertEqual(online.s7plus_device_catalog(catalog, "/".join(path), path),
                                 (target, [r for r in catalog["devices"] if r != target]))
        with self.assertRaises(RuntimeError):
            online.s7plus_device_catalog(catalog, "PLC", ["COM1", "PLC"])

    def test_full_path_disambiguates_native_leaf_and_preserves_sibling(self):
        def row(bus):
            return dict(name="-Unit", full_path=[bus, "-Unit"], ui_path="Family_S7+.V2.ui",
                        is_tag_device=True, channels=[], channel_count=0)
        a, b = row("A"), row("B")
        catalog = dict(devices=[a, b], total_device_count=2, device_count=2)
        self.assertEqual(online.s7plus_device_catalog(catalog, "b/-unit"), (b, [a]))
        with self.assertRaises(RuntimeError):
            online.s7plus_device_catalog(catalog, "-Unit")

    def test_multi_root_project_alias_can_have_multiple_selected_cpus(self):
        source = self.fixture_ap("new", "24")
        aliases = {"CPU-02": "Cell", "站-3": "Cell.2"}
        self.bridge.plan_changes = {"tia_project_alias_used": True, "root_aliases": aliases,
                                    "live_project_key": None, "selected_project_keys": list(aliases)}
        for row, alias in zip(self.bridge.rows, aliases.values(), strict=True):
            row["tag"] = row["tag"].replace("PLC.", alias + ".", 1)
        code, report = self.invoke("--dry-run", "--import-all", source=("--tia-project", str(source)))
        self.assertEqual(code, 0, report)
        self.assertTrue(report["ap21_alias_staged"])

    def test_future_version_multi_root_cpu_alias_and_staged_cache(self):
        source = self.fixture_ap("new", "23_2")
        aliases = {"Plant-02": "Cell", "站-3": "Cell.2"}
        self.bridge.plan_changes = {"tia_project_alias_used": True,
                                    "root_aliases": aliases, "live_project_key": "站-3"}
        for row in self.bridge.rows:
            row["tag"] = row["tag"].replace("PLC.", "Cell.2.", 1)
        code, report = self.invoke("--dry-run", "--import-all", "--tia-plc", "站-3",
                                   source=("--tia-project", str(source)))
        self.assertEqual(code, 0, report)
        plans = [opts for op, opts, _ in self.bridge.calls if op == online.DEVICE_S7PLUS_PLAN_COMMAND]
        self.assertEqual(len(plans), 2)
        self.assertEqual([r["tag"] for r in plans[-1]["tags"]], [r["tag"] for r in self.bridge.rows])
        self.assertTrue(report["ap21_alias_staged"])
        self.assertNotIn(online.DEVICE_S7PLUS_IMPORT_COMMAND, self.operations)

    def test_both_explicit_inputs_reject_preview_wrong_cache_and_mixed_rows_before_stu(self):
        path = self.root / "selection.json"
        row = dict(container_kind="plc_tag_table", gvl="T", symbol_parts=["X"], plc_tag=NEW)
        for option in ("--tags-file", "--tags-manifest"):
            for document in (dict(tags=[row], capture=dict(preview_only=True)),
                             dict(tags=[row], capture=dict(complete=False)),
                             dict(tags=[row], plc=dict(name="CPU", capture=dict(preview_only=True))),
                             dict(tags=[], provenance=dict(aglink_cache_sha256="0"*64)),
                             dict(tags=[row], provenance=dict(aglink_cache_sha256="0"*64)),
                             dict(tags=[row, SECOND]), [dict(tag=NEW, external_flags=dict(ExternalWritable=False))]):
                with self.subTest(option=option, document=document):
                    path.write_text(json.dumps(document), "utf-8")
                    code, report = self.invoke(option, str(path))
                    self.assertEqual(code, 1, report)
                    self.assertFalse(self.operations)
        path.write_text(json.dumps([NEW]), "utf-8")
        code, report = self.invoke("--tags-file", str(path), "--tags-manifest", str(path))
        self.assertEqual(code, 1, report)
        self.assertFalse(self.operations)
        self.assertEqual(self.project.read_bytes(), b"isolated target")

    def test_denied_duplicate_cannot_be_filtered_out_to_grant_an_explicit_symbol(self):
        path = self.root / "conflict.json"
        self.bridge.rows = [dict(plan_row("PLC.Tags.Table.X", "X"), rw_dir=2)]
        self.bridge.plan_changes = dict(root_aliases={"CPU": "PLC"}, live_project_key="CPU")
        rows = [dict(container_kind="plc_tag_table", gvl="Table", symbol_parts=["X"],
                     external_flags=dict(ExternalAccessible=grant, ExternalWritable=True)) for grant in (False, True)]
        path.write_text(json.dumps(dict(tags=rows)), "utf-8")
        code, report = self.invoke("--tags-file", str(path), "--dry-run")
        self.assertEqual(code, 1, report)
        self.assertIn("ambiguous", report["errors"][0])
        self.assertEqual(self.operations.count(online.DEVICE_S7PLUS_PLAN_COMMAND), 1)
        self.assertNotIn(online.DEVICE_S7PLUS_IMPORT_COMMAND, self.operations)

    def test_station_selection_keeps_manifest_denial_through_second_stu_plan(self):
        path = self.root / "symbols.json"
        tag = "PLC.Tags.Table.X"
        self.bridge.rows = [dict(plan_row(tag, "X"), rw_dir=2)]
        self.bridge.plan_changes = dict(root_aliases={"Line-A/CPU_1": "PLC"}, live_project_key="Line-A/CPU_1")
        row = dict(container_kind="plc_tag_table", gvl="Table", symbol_parts=["X"], mcgs_kind=1,
                   external_flags=dict(ExternalAccessible=True, ExternalVisible=True, ExternalWritable=True),
                   external_flag_evidence={"ExternalWritable": [["Table", False], ["X", True]]})
        path.write_text(json.dumps(dict(plc=dict(name="CPU_1", device_name="Line-A"), tags=[row],
                                        provenance=dict(aglink_cache_sha256=CACHE_SHA))), "utf-8")
        code, report = self.invoke("--tags-manifest", str(path), "--tia-plc", "Line-A")
        self.assertEqual(code, 1, report)
        self.assertIn("changed the requested read/write direction", report["errors"][0])
        plans = [opts for op, opts, _ in self.bridge.calls if op == online.DEVICE_S7PLUS_PLAN_COMMAND]
        self.assertEqual(len(plans), 2)
        self.assertEqual(plans[-1]["tags"][0]["rw_dir"], 0)
        self.assertNotIn(online.DEVICE_S7PLUS_IMPORT_COMMAND, self.operations)
        self.assertEqual(self.project.read_bytes(), b"isolated target")
        self.bridge.rows[0]["rw_dir"] = 0
        code, report = self.invoke("--tags-file", str(path), "--tia-plc", "CPU_1", "--dry-run")
        self.assertEqual(code, 0, report)

    def test_manifest_cpu_mismatch_precedes_tag_filter_and_never_rewrites_selection(self):
        row = dict(plan_row("PLC.Tags.Table.X", "X"), project_key="CPU-A", rw_dir=2)
        plan = dict(root_aliases={"CPU-A": "PLC", "CPU-B": "Peer"}, channels=[row])
        args = SimpleNamespace(tia_plc="CPU-B", var_prefix="", reuse_existing_obj=False,
                               _symbol_selection=[dict(container_kind="plc_tag_table", gvl="Table", symbol_parts=["X"])])
        for options in (dict(import_all=True, bind_variables=True),
                        dict(import_all=False, bind_variables=True, tags=[dict(tag="Peer.Tags.Table.X")])):
            source, importing = dict(manifest_cpu="CPU-A"), {}
            before = copy.deepcopy(options)
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "Manifest CPU"):
                online.narrow_plan(plan, args, source, options, importing, {})
            self.assertEqual((source, options, importing), (dict(manifest_cpu="CPU-A"), before, {}))
        with self.assertRaisesRegex(ValueError, "Manifest CPU"):
            online.requested_root({"CPU": "PLC"}, "Line-B/CPU", "Line-A/CPU")
        self.assertEqual(online.requested_root({"CPU": "PLC"}, "line-a", "Line-A/CPU"), "CPU")

    def test_online_short_cpu_requires_unique_real_root_and_never_uses_alias(self):
        self.assertEqual(online.requested_root({"Line-A/CPU": "PLC"}, "cpu"), "Line-A/CPU")
        self.assertEqual(online.requested_root({"CPU": "PLC"}, "Line-A/CPU"), "CPU")
        for roots, cpu in (({"Line-A/CPU": "PLC", "Line-B/CPU": "Peer"}, "CPU"),
                           ({"B": "A"}, "A"), ({"Line-B/CPU": "A"}, "Line-A/CPU")):
            with self.subTest(roots=roots), self.assertRaises(ValueError):
                online.requested_root(roots, cpu)

    def test_standard_metadata_selection_uses_actual_group_alias_and_indices(self):
        manifest = self.root / "plc_tags_manifest.json"
        symbol = "Cell.二.blocks.Folder.Tank.Level[-1]"
        manifest.write_text(json.dumps({
            "schema": "mcgs-plc-tags/v1", "plc": {"name": "cell-2"}, "generated": True,
            "provenance": {"aglink_cache_sha256": CACHE_SHA},
            "tags": [{"container_kind": "array_db", "symbol_parts": ["Tank", "Level", [-1]],
                      "folder_path": ["Folder"], "gvl": "Tank", "db_number": 17,
                      "plc_tag": "Tank.Level[-1]", "hmi_name": "温度", "mcgs_kind": 2}],
        }), encoding="utf-8")
        self.bridge.rows = [plan_row(symbol, "温度", kind=2)]
        self.bridge.plan_changes = {"root_aliases": {"Cell-2": "Cell.二"}, "live_project_key": "Cell-2"}
        code, report = self.invoke("--dry-run", "--tags-manifest", str(manifest))
        self.assertEqual(code, 1, report)
        self.assertIn("Write-only symbol lacks explicit TIA permission", report["errors"][0])
        self.assertNotIn(online.DEVICE_S7PLUS_IMPORT_COMMAND, self.operations)
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["tags"][0]["external_flags"] = {"ExternalAccessible": True, "ExternalWritable": True}
        manifest.write_text(json.dumps(dict(data, provenance={})), encoding="utf-8")
        code, report = self.invoke("--dry-run", "--tags-manifest", str(manifest))
        self.assertEqual(code, 1, report)
        self.assertIn("Write-only symbol lacks explicit TIA permission", report["errors"][0])
        self.assertNotIn(online.DEVICE_S7PLUS_IMPORT_COMMAND, self.operations)
        manifest.write_text(json.dumps(data), encoding="utf-8")
        code, report = self.invoke("--dry-run", "--tags-manifest", str(manifest))
        self.assertEqual(code, 0, report)
        self.assertEqual(self.bridge.calls[-1][1]["tags"], [{"tag": symbol, "var_name": "温度", "rw_dir": 1}])
        self.bridge.rows.append(plan_row(symbol.replace("Folder", "Alt"), "候选", kind=2))
        code, report = self.invoke("--dry-run", "--tags-manifest", str(manifest))
        # The mock deliberately echoes the entire catalog even on the second, filtered plan.
        self.assertEqual(code, 1, report)
        self.assertIn("unselected tag", report["errors"][0])
        self.assertEqual([item["tag"] for item in self.bridge.calls[-1][1]["tags"]], [symbol])
        self.bridge.rows.pop(0)
        code, report = self.invoke("--dry-run", "--tags-manifest", str(manifest))
        self.assertEqual(code, 1, report)
        self.assertIn("Missing or ambiguous native S7Plus symbol", report["errors"][0])
        self.assertNotIn(online.DEVICE_S7PLUS_IMPORT_COMMAND, self.operations)

    def test_empty_selection_has_no_native_side_effects(self):
        manifest = self.root / "empty.json"
        manifest.write_text('{"tags":[],"metadata":{}}', encoding="utf-8")
        code, report = self.invoke("--tags-manifest", str(manifest))
        self.assertEqual(code, 0, report)
        self.assertEqual(report["status"], "no_changes")
        self.assertFalse(report["write_attempted"])
        self.assertFalse(self.operations)

    def test_default_driver_preserves_existing_freetag_order_and_wire_save(self):
        xml = self.root / "tags.xml"
        xml.write_text("<existing/>", encoding="utf-8")
        status, report = self.invoke(source=("--xml", str(xml), "--device", DEVICE), legacy=True)
        self.assertEqual(status, 0, report)
        self.assertEqual(self.operations[:6],
                         ["capabilities", "device-catalog", "compile", "device-freetag-import", "compile", "project-save"])
        self.assertIs(self.bridge.calls[3][1]["save"], True)
        self.assertIs(self.bridge.calls[3][1]["skip_existing_channels"], False)
        self.assertTrue(all(not attestation for _, _, attestation in self.bridge.calls))


if __name__ == "__main__":
    unittest.main()
