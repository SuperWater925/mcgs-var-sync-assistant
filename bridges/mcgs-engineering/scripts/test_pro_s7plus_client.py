"""Pro S7Plus input and real file-queue tests with an isolated, simulated peer."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
BRIDGE = SCRIPTS.parent / "assets/pro-native-bridge"
with patch.object(sys, "path", [str(BRIDGE / "client"), *sys.path]):
    from s7plus_engineering_client import IMPORT, PLAN, s7plus_action


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ProS7PlusClientTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.mcp = self.root / "副本.MCP"
        self.cache = self.root / "input.aglink"
        self.mcp.write_bytes(b"fixture")
        self.cache.write_bytes(b"symbols")
        self.source = {"cache_file": str(self.cache), "device": "Line-A"}

    def test_defaults_and_probe(self):
        defaults = dict(module_id=1, include_udts=False, import_all=True, skip_existing_channels=True,
                        auto_create_variables=True, bind_variables=True)
        self.assertEqual(s7plus_action(PLAN, {}), {"action_id": PLAN, "kind": PLAN, "target": defaults})
        self.assertEqual(s7plus_action(PLAN, {"device": ""})["target"], defaults)
        action = s7plus_action(IMPORT, self.source)
        self.assertEqual(action["after"], {"batch_size": 2000, "save": False})
        self.assertEqual(action["target"], {**defaults, **self.source})

    def test_selection_and_native_identity_are_preserved(self):
        tia = self.root / "fixture.ap21"
        tia.touch()
        options = dict(project_file=str(tia), cache_out=str(self.root / "new.aglink"),
                       device="G2", import_all=False, include_udts=True,
                       path_prefixes=["PLC.Blocks"], tags=[{"tag": "PLC.Tags.T", "var_name": "温度", "rw_dir": 0}])
        identity = {"module_id": 1, "path": ["父设备", "G2"], "uid": "Siemens_S7plus_1200_1500_Tag.ui"}
        plan = s7plus_action(PLAN, options, target=identity)
        action = s7plus_action(IMPORT, dict(options, batch_size=12000, save=False), target=identity)
        self.assertEqual(action["target"], plan["target"])
        self.assertNotIn("after", plan)
        self.assertEqual(action["after"], {"batch_size": 12000, "save": False})
        for key, value in options.items():
            self.assertEqual(plan["target"][key], value)
        for key, value in identity.items():
            self.assertEqual(action["target"][key], value)
        with self.assertRaises(ValueError):
            s7plus_action(PLAN, options, target={"device": "other"})
        with self.assertRaises(ValueError):
            s7plus_action(PLAN, options, target={"save": True})

    def test_explicit_shared_variable_and_custom_device_are_preserved(self):
        tags = [{"tag": "A", "var_name": "a"}, {"tag": "B", "var_name": "A"}]
        for kind in (PLAN, IMPORT):
            target = s7plus_action(kind, dict(self.source, tags=tags, device="-Cell"))["target"]
            self.assertEqual(target["tags"], tags)
            self.assertEqual(target["device"], "-Cell")

    def test_rejects_bad_source_selection_or_write_options(self):
        for kind, options in [
            (IMPORT, {}), (IMPORT, {"cache_file": "relative.aglink"}),
            (IMPORT, dict(self.source, cache_out=str(self.cache))),
            (PLAN, dict(self.source, project_file=str(self.root / "a.ap20"))),
            (PLAN, dict(self.source, save=False)), (PLAN, dict(self.source, batch_size=1)),
            (PLAN, dict(self.source, unexpected=True)), (PLAN, dict(self.source, import_all=False)),
            (PLAN, dict(self.source, path_prefixes=["PLC.", "PLC"])),
            (IMPORT, dict(self.source, tags=[{"tag": "A", "rw_dir": True}])),
            (IMPORT, dict(self.source, tags=[{"tag": "A", "var_name": "a"}, {"tag": "A", "var_name": "b"}])),
            (IMPORT, dict(self.source, tags=[{"tag": "A", "var_name": "$Internal"}])),
            (IMPORT, dict(self.source, bind_variables=False, tags=[{"tag": "A", "var_name": "Alias"}])),
            (IMPORT, dict(self.source, save=1)), (IMPORT, dict(self.source, include_udts="false")),
            *[(IMPORT, dict(self.source, batch_size=n)) for n in (0, True, 1 << 31, 1.5)],
        ]:
            with self.subTest(kind=kind, options=options), self.assertRaises(ValueError):
                s7plus_action(kind, options)

    def test_rejects_mismatched_native_identity(self):
        uid = "Siemens_S7plus_1200_1500_Tag.ui"
        for target in ({"module_id": True}, {"module_id": 2}, {"name": "Line-A"}, {"path": ["Line-A"]},
                       {"path": ["其他"], "uid": uid}, {"path": ["Line-A"], "uid": "Inovance.ui"},
                       {"path": ["上级\n", "Line-A"], "uid": uid}, {"path": ["长" * 257, "Line-A"], "uid": uid},
                       {"path": ["", "Line-A"], "uid": uid}):
            with self.subTest(target=target), self.assertRaises(ValueError):
                s7plus_action(IMPORT, self.source, target=target)

    def test_pro_rejects_save_true_before_queueing(self):
        self.configure()
        self.spec.write_text(json.dumps(dict(self.source, save=True)), encoding="utf-8")
        run = self.cli(IMPORT, "--project", self.mcp, "--spec", self.spec, "--id", "request", "--timeout", "0")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("save=false", run.stderr)
        self.assertFalse((self.runtime / "persistent-input").exists())
        self.assertFalse((self.runtime / "client-submissions").exists())

    def configure(self):
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        frozen = self.root / "frozen"
        (frozen / "task-evidence").mkdir(parents=True)
        install = self.root / "fixture"
        (install / "Program").mkdir(parents=True)
        # DeliveryLayout checks existence only. No executable is ever run.
        (install / "Program/McgsSetPro.exe").touch()
        transport = self.runtime / "bridge_client.py"
        shutil.copyfile(BRIDGE / "transport/bridge_client.py", transport)
        self.scope = self.root / "test.scope.json"
        self.scope.write_text(json.dumps(dict(
            schema=1, task_root=str(self.root), engineering_root=str(frozen), runtime_root=str(self.runtime),
            install_root=str(install), transport_client_file=str(transport), transport_client_sha256=digest(transport)
        )), encoding="utf-8")
        self.scope_sha = digest(self.scope)
        self.spec = self.root / "input.json"
        self.spec.write_text(json.dumps(self.source), encoding="utf-8-sig")
        self.inbox = self.runtime / "inbox/request.json"

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "pro_native_engineering.py"),
             "--scope-config", str(self.scope), "--scope-sha256", self.scope_sha, *map(str, args)],
            cwd=self.root, capture_output=True, text=True, encoding="utf-8", timeout=90, check=False,
        )

    def request(self, command, target=None):
        request = json.loads(self.inbox.read_bytes())
        self.assertEqual(request["expected_project"], str(self.mcp))
        self.assertEqual(request["engineering_delivery_scope_sha256"], self.scope_sha)
        self.assertEqual(request["request_id"], "request")
        self.assertEqual(request["op"], "engineering-edit-inspect" if command == PLAN else "engineering-edit-batch")
        prefix = "inspection" if command == PLAN else "specification"
        path = Path(request[prefix + "_file"])
        self.assertTrue(path.is_relative_to(self.runtime))
        self.assertEqual(request[prefix + "_sha256"], digest(path))
        spec = json.loads(path.read_bytes())
        self.assertEqual(spec["actions"], [s7plus_action(command, self.source, target=target)])
        if command == IMPORT:
            self.assertIs(spec["commit"], False)
            self.assertEqual(spec["save_scope"], {"root_save": False})
        return spec["actions"][0]

    def reply(self, command, **overrides):
        action = self.request(command)
        preimage = {key: action[key] for key in ("action_id", "kind", "target")}
        before = dict(ok=True, device="Line-A", status="planned", read_only=True, write_attempted=False, saved=False,
                      native_result_may_be_partial=False, operation_phase="complete", apply_available=True,
                      aglink_loaded=True, channels_before_count=0, selected_count=1, planned_channels_added=1,
                      planned_variables_created=1, existing_channels_preserved=0, selected_existing_bindings_preserved=0,
                      channels=[dict(tag="PLC.T", var_name="温度", existing_channel=False, create_variable=True)],
                      naming_conflicts=[], unsupported_types=[], cache_sha256=digest(self.cache))
        if not {"project_file", "cache_file"}.intersection(self.source):
            before.update(status="driver_probed", channel_count=0, channels=[], apply_available=False)
        before.update(overrides.pop("before", {}))
        preimage["before"] = before
        inspect = dict(process_id=10, creation_filetime=11, native_thread_id=12, actual_project=str(self.mcp),
                       editor_image_sha256="a" * 64, action_preimages=[preimage])
        receipt = dict(ok=True, request_id="request", queue_request_sha256=digest(self.inbox),
                       engineering_delivery_scope_sha256=self.scope_sha)
        if command == PLAN:
            receipt.update(inspect, op="engineering-edit-inspect", inspection_completed=True, write_attempted=False,
                           all_requested_features_available=True, partial_inspection=False, unsupported_actions=[])
        else:
            preimage["before"] = dict(ok=True, device="Line-A", status="device_preimage", read_only=True,
                                      storage_sha256=digest(self.mcp), write_attempted=False,
                                      channels_before_count=0, apply_available=False)
            applied = dict(before, status="imported_unsaved", batch_size=2000, saved=False, read_only=False,
                           storage_sha256=digest(self.mcp), verified_status_windows=2,
                           changed=True, write_attempted=True, tree_published=True, channels_after_count=1,
                           bound_channels_after_count=1, variables_created=1, channels_added=1, bindings_verified=True)
            applied.update(overrides.pop("applied", {}))
            result = dict(ok=True, explicit_child_flushes_requested=False, actions=[dict(unit=IMPORT, apply=applied)])
            receipt.update(op="engineering-edit-batch", execution_mode="direct", direct_inspection=inspect,
                           root_save_requested=False,
                           requested_action_count=1, completed_action_count=1, native_result_may_be_partial=False,
                           direct_action_results=[dict(action_id=IMPORT, result=result)])
        receipt.update(overrides)
        staging = self.runtime / "reply.tmp"
        staging.write_text(json.dumps(receipt), encoding="utf-8")
        staging.rename(self.runtime / "outbox/request.json")

    def round_trip(self, command, **overrides):
        self.configure()
        output = self.runtime / "result.json"
        with ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(self.cli, command, "--project", self.mcp, "--spec", self.spec,
                              "--id", "request", "--out", output, "--timeout", "60")
            deadline = time.monotonic() + 60
            while not self.inbox.is_file() and not run.done() and time.monotonic() < deadline:
                time.sleep(0.02)
            if self.inbox.is_file():
                self.reply(command, **overrides)
            result = run.result()
        self.assertTrue(output.is_file(), result.stderr)
        self.assertEqual(json.loads(output.read_bytes()), json.loads(result.stdout))
        return result.returncode, json.loads(result.stdout)

    def test_qualified_identity_supplies_missing_device(self):
        target = {"path": ["Bus", "Cell-A"], "uid": "Family_S7-Plus.v2.ui"}
        for options in ({}, {"device": "BUS/CELL-A"}, {"device": "cell-A"}):
            self.assertEqual(s7plus_action(PLAN, options, target=target)["target"]["device"], "Cell-A")

    def test_import_pins_automatically_selected_device(self):
        self.source.pop("device")
        code, receipt = self.round_trip(IMPORT, applied={"device": "Cell-B"})
        self.assertEqual(code, 2)
        self.assertIn("target", receipt["error"])

    def test_empty_direct_import_rejected_before_queue_or_cache_export(self):
        self.configure()
        original = (self.mcp.read_bytes(), self.cache.read_bytes())
        output = self.root / "not-created.aglink"
        for extra in ({}, {"import_all": True}, {"import_all": False}, {"path_prefixes": ["PLC"]},
                      {"cache_out": str(output)}):
            spec = dict(self.source, tags=[], **extra)
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, "empty tags"):
                s7plus_action(IMPORT, spec)
        self.spec.write_text(json.dumps(dict(self.source, tags=[])), encoding="utf-8")
        result = self.cli(IMPORT, "--project", self.mcp, "--spec", self.spec, "--id", "empty", "--timeout", "0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("empty tags", result.stderr)
        for path in (self.inbox, self.runtime / "persistent-input", self.runtime / "client-submissions", output):
            self.assertFalse(path.exists(), path)
        self.assertEqual((self.mcp.read_bytes(), self.cache.read_bytes()), original)

    def test_empty_preview_accepts_read_only_native_block_but_never_a_changed_cache(self):
        self.source.update(tags=[])
        before = dict(selected_count=0, channels=[], planned_channels_added=0,
                      planned_variables_created=0, apply_available=False, changed=False)
        code, receipt = self.round_trip(PLAN, before=before)
        self.assertEqual(code, 0, receipt)
        from s7plus_engineering_client import verify_plan
        action = s7plus_action(PLAN, self.source)
        evidence = receipt["action_preimages"][0]["before"]
        with self.assertRaises(ValueError):
            verify_plan(dict(evidence, changed=True), action["target"])

    def test_caller_cannot_assert_a_disk_status_inventory(self):
        for evidence in ({"verified_status_windows": 1}, {"status_complete": True}, {"status_slots": []}):
            with self.subTest(evidence=evidence), self.assertRaises(ValueError):
                s7plus_action(IMPORT, dict(self.source, **evidence))

    def test_plan_explicit_empty_selection_cannot_import_everything(self):
        self.source.update(tags=[])
        self.assertIs(s7plus_action(PLAN, self.source)["target"]["import_all"], False)
        code, receipt = self.round_trip(PLAN, before={"selected_count": 0, "planned_channels_added": 0,
                                                     "planned_variables_created": 0, "channels": []})
        self.assertEqual(code, 0, receipt)

    def test_plan_uses_strict_inspection(self):
        code, receipt = self.round_trip(PLAN)
        self.assertEqual(code, 0)
        self.assertTrue(receipt["ok"])

    def test_plan_rejects_wrong_device_or_unconfirmed_selection(self):
        code, receipt = self.round_trip(PLAN, before={"device": "其他"})
        self.assertEqual(code, 2)
        self.assertIn("device", receipt["error"])

    def test_plan_rejects_inconsistent_counts(self):
        code, receipt = self.round_trip(PLAN, before={"selected_count": 2})
        self.assertEqual(code, 2)
        self.assertFalse(receipt["ok"])

    def test_plan_rejects_wrong_source_digest(self):
        code, receipt = self.round_trip(PLAN, before={"cache_sha256": "a" * 64})
        self.assertEqual(code, 2)
        self.assertIn("cache digest", receipt["error"])

    def test_import_rejects_changed_binding_or_direction(self):
        self.source.update(import_all=False, tags=[{"tag": "PLC.T", "var_name": "温度", "rw_dir": 2}])
        code, receipt = self.round_trip(
            IMPORT, applied={"channels": [{"tag": "PLC.T", "var_name": "温度", "rw_dir": 0,
                                           "existing_channel": False, "create_variable": True}]})
        self.assertEqual(code, 2)
        self.assertIn("direction", receipt["error"])

    def test_plan_rejects_unselected_symbol(self):
        self.source.update(import_all=False, path_prefixes=["PLC.Other"])
        code, receipt = self.round_trip(PLAN)
        self.assertEqual(code, 2)
        self.assertIn("Unexpected S7Plus tag", receipt["error"])

    def test_rejects_invalid_editor_identity(self):
        code, receipt = self.round_trip(PLAN, native_thread_id=False)
        self.assertEqual(code, 2)
        self.assertIn("editor identity", receipt["error"])

    def test_explicit_device_identity_propagates_to_action(self):
        self.configure()
        identity = dict(path=["父设备", "Line-A"], uid="Siemens_S7plus_1200_1500_Tag.ui")
        selector = self.root / "selector.json"
        selector.write_text(json.dumps(identity), encoding="utf-8")
        run = self.cli(IMPORT, "--project", self.mcp, "--spec", self.spec, "--device-path-file", selector,
                       "--id", "request", "--timeout", "0")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertEqual(json.loads(run.stdout)["error_type"], "QueueTimeout")
        self.request(IMPORT, target=dict(module_id=1, **identity))

    def test_probe_without_spec_submits_read_only_selector(self):
        self.configure()
        run = self.cli(PLAN, "--project", self.mcp, "--id", "request", "--timeout", "0")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertEqual(json.loads(run.stdout)["error_type"], "QueueTimeout")
        self.source = {}
        self.assertNotIn("after", self.request(PLAN))

    def test_probe_returns_complete_empty_catalog(self):
        self.source = {}
        code, receipt = self.round_trip(PLAN)
        self.assertEqual(code, 0)
        self.assertEqual(receipt["action_preimages"][0]["before"]["status"], "driver_probed")

    def test_rejects_different_project_in_receipt(self):
        code, receipt = self.round_trip(PLAN, actual_project=str(self.root / "another.mcp"))
        self.assertEqual(code, 2)
        self.assertFalse(receipt["ok"])
        self.assertIn("project differs", receipt["error"])

    def test_import_uses_direct_edit_without_implicit_save(self):
        code, receipt = self.round_trip(IMPORT)
        self.assertEqual(code, 0)
        self.assertTrue(receipt["ok"])

    def test_import_no_op_preserves_preexisting_channel(self):
        row = dict(tag="PLC.T", var_name="温度", existing_channel=True, create_variable=False)
        code, receipt = self.round_trip(
            IMPORT, applied=dict(changed=False, write_attempted=False, tree_published=False, channels=[row],
                                 channels_before_count=1, existing_channels_preserved=1, selected_existing_bindings_preserved=1,
                                 planned_channels_added=0, channels_added=0, planned_variables_created=0, variables_created=0))
        self.assertEqual(code, 0)
        self.assertTrue(receipt["ok"])

    def test_old_engine_partial_inspection_is_not_success(self):
        code, receipt = self.round_trip(PLAN, all_requested_features_available=False, partial_inspection=True,
                                        action_preimages=[], unsupported_actions=[{"kind": PLAN}])
        self.assertEqual(code, 2)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["native_receipt"]["unsupported_actions"], [{"kind": PLAN}])

    def test_import_requires_native_window_proof_bound_to_the_same_mcp(self):
        code, receipt = self.round_trip(IMPORT, applied={"storage_sha256": "0" * 64})
        self.assertEqual(code, 2)
        self.assertIn("status window evidence", receipt["error"])
        self.assertFalse(receipt["automatic_retry"])

    def test_direct_import_never_accepts_boolean_as_disk_window_count(self):
        code, receipt = self.round_trip(IMPORT, applied={"verified_status_windows": True})
        self.assertEqual(code, 2)
        self.assertIn("status window evidence", receipt["error"])
        self.assertFalse(receipt["automatic_retry"])

    def test_import_requires_complete_direct_result(self):
        code, receipt = self.round_trip(IMPORT, completed_action_count=0)
        self.assertEqual(code, 2)
        self.assertFalse(receipt["ok"])
        self.assertFalse(receipt["automatic_retry"])

    def test_import_rejects_success_envelope_without_apply(self):
        code, receipt = self.round_trip(IMPORT, direct_action_results=[{"action_id": IMPORT, "result": {"ok": True}}])
        self.assertEqual(code, 2)
        self.assertFalse(receipt["ok"])

    def test_import_rejects_unexpected_save(self):
        code, receipt = self.round_trip(IMPORT, applied={"saved": True, "status": "imported_and_saved"})
        self.assertEqual(code, 2)
        self.assertFalse(receipt["ok"])

    def test_import_rejects_inconsistent_delta(self):
        code, receipt = self.round_trip(IMPORT, applied={"channels_after_count": 2})
        self.assertEqual(code, 2)
        self.assertIn("counts", receipt["error"])

    def test_wrong_scope_receipt_rejected(self):
        code, receipt = self.round_trip(IMPORT, engineering_delivery_scope_sha256="0" * 64)
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt["error_type"], "ReceiptError", receipt)
        self.assertEqual(receipt["transport_state"]["request_id"], "request")
        self.assertEqual(receipt["transport_state"]["queue_request_sha256"], digest(self.inbox))
        self.assertFalse(receipt["automatic_retry"])
        self.assertEqual(json.loads((self.runtime / "outbox/request.json").read_bytes())[
            "engineering_delivery_scope_sha256"], "0" * 64)

    def test_timeout_then_read_original_result_without_replay(self):
        self.configure()
        run = self.cli(IMPORT, "--project", self.mcp, "--spec", self.spec, "--id", "request", "--timeout", "0")
        self.assertEqual(run.returncode, 1, run.stderr)
        receipt = json.loads(run.stdout)
        self.assertEqual(receipt["error_type"], "QueueTimeout")
        self.assertFalse(receipt["automatic_retry"])
        state = receipt["transport_state"]
        self.assertEqual(state["queue_request_sha256"], digest(self.inbox))
        self.reply(IMPORT)
        query = self.cli("request-result", "--id", state["request_id"], "--request-sha256", state["queue_request_sha256"])
        self.assertEqual(query.returncode, 0, query.stderr)
        self.assertEqual(json.loads(query.stdout)["status"], "correlated_response_observed")
        duplicate = self.cli(IMPORT, "--project", self.mcp, "--spec", self.spec, "--id", "request", "--timeout", "0")
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertEqual(list(self.inbox.parent.iterdir()), [self.inbox])
        self.assertEqual(digest(self.inbox), state["queue_request_sha256"])

    def test_bad_inputs_rejected_before_queueing(self):
        self.configure()
        occupied = self.runtime / "occupied.json"
        occupied.write_bytes(b"untouched")
        for args in [
            [PLAN, "--project", self.mcp, "--out", occupied],
            [PLAN, "--project", self.mcp, "--out", self.root / "outside.json"],
            [IMPORT, "--project", self.cache, "--spec", self.spec],
            [IMPORT, "--project", self.mcp],
        ]:
            with self.subTest(args=args):
                self.assertNotEqual(self.cli(*args).returncode, 0)
        self.assertEqual(occupied.read_bytes(), b"untouched")
        self.spec.write_text('{"tags":[{"tag":"a","tag":"b"}]}', encoding="utf-8")
        run = self.cli(PLAN, "--project", self.mcp, "--spec", self.spec)
        self.assertIn("Duplicate S7Plus JSON field", run.stderr)
        self.scope_sha = "0" * 64
        self.assertIn("SHA differs", self.cli(PLAN, "--project", self.mcp).stderr)
        self.assertFalse((self.runtime / "client-submissions").exists())


if __name__ == "__main__":
    unittest.main()
