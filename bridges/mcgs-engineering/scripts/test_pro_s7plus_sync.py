"""End-to-end Pro sync tests against an in-memory peer and synthetic MCP bytes."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pro_s7plus_bridge as bridge
import sync_plc_to_hmi_online as online
import sync_plc_to_hmi_pro_s7plus as pro
from test_pro_s7plus_persistence import DOCUMENT, check_receipt, reopen_receipt, save_receipt


UID = r"Drivers\Siemens_S7plus_1200_1500_Tag.ui"
TAG = "PLC.Tags.试验"
NAME = "模拟值"
SYMBOLS = b"synthetic symbols"
CACHE_SHA = hashlib.sha256(SYMBOLS).hexdigest()


class FixtureQueue:
    """Exercise the actual specification files, request digests and stage checks."""

    def __init__(self, project, scope):
        self.project = project
        self.pin = bridge.digest(scope)
        self.RUNTIME = project.parent / "runtime"
        self._LAYOUT = SimpleNamespace(working_root=self.RUNTIME / "working", check=Mock())
        self.root = DOCUMENT
        self.calls = []
        self.existing = False
        self.cache_refresh = False
        self.config = b"\x00"
        self.typed = True
        self.plan = None
        self.change = lambda kind, receipt: None

    def write_new(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            json.dump(value, stream)
        return bridge.digest(path)

    def request_bytes(self, request, request_id):
        return json.dumps(dict(request, request_id=request_id, engineering_delivery_scope_sha256=self.pin)).encode()

    def variables(self):
        rows = [{"native_id": 7, "name": "状态", "native_type": 1}]
        if self.existing:
            rows.append({"native_id": 11, "name": NAME, "native_type": 2})
        return rows

    def typed_rows(self):
        if not self.existing:
            return []
        return [dict(tag_name=TAG, var_name=NAME, var_id=11, var_type=2, data_type=7, rw_dir=2,
                     vector_index=0, ch_index=0, scalar_index=5)]

    def devices(self):
        rows = self.typed_rows()
        records = [dict(strings=[TAG, NAME, "", ""], extension_null=True,
                        scalar_uint32_bytes=struct.pack("<4I", 11, 2, 0, 1).hex()) for _ in rows]
        fields = dict(uid=UID, name="设备0", records=records, driver_configuration_blob_hex=self.config.hex())
        row = dict(path=["设备0"], name="设备0", native_fields=fields)
        if getattr(self, "include_status", False):
            row.update(status_variable_id=7, status_variable_name="状态")
        if self.typed:
            row.update(channels=rows, channel_count=len(rows))
        return dict(module_id=1, ok=True, native_device_document_dirty_int32=0, write_attempted=False,
                    devices=[row])

    def before(self, action):
        kind = action["kind"]
        if kind == "device-catalog":
            return self.devices()
        if kind == "data-catalog":
            return dict(module_id=2, native_write_attempted=False, records=self.variables())
        if kind == "data-flush":
            return dict(module_dirty=0, records=self.variables())
        if kind == pro.ROOT85:
            return dict(ready_if_finally_saved=True, original_worker_ready_with_existing_window=True,
                        calls_full_project_check_in_read=False)
        if kind != pro.PLAN:
            raise AssertionError(action)
        target = action["target"]
        if not {"cache_file", "project_file"} & target.keys():
            rows = self.typed_rows()
            return dict(status="driver_probed", device="设备0", uid=UID, read_only=True, write_attempted=False,
                        saved=False, operation_phase="complete", native_result_may_be_partial=False,
                        storage_sha256=bridge.digest(self.project),
                        channels=rows, channel_count=len(rows))
        count = int(self.existing)
        channel = dict(tag=TAG, var_name=NAME, native_type=2, data_type=7, rw_dir=2,
                       existing_channel=self.existing, create_variable=not self.existing)
        self.plan = dict(ok=True, device="设备0", uid=UID, status="planned", operation_phase="complete",
                         storage_sha256=bridge.digest(self.project), saved=False, planned_rebindings=0,
                         configuration_sha256=hashlib.sha256(self.config).hexdigest(),
                         channels_sha256="d"*64, variables_before_count=len(self.variables()),
                         next_variable_id=11+count, changed=not self.existing or self.cache_refresh,
                         apply_available=True, aglink_loaded=True, read_only=True, write_attempted=False,
                         native_result_may_be_partial=False, requested_count=1, selected_count=1, channels=[channel],
                         channels_before_count=count, existing_channels_preserved=count,
                         selected_existing_bindings_preserved=count, planned_channels_added=1-count,
                         planned_variables_created=1-count, naming_conflicts=[], unsupported_types=[],
                         cache_sha256=CACHE_SHA, tia_project_alias_used=False)
        if "cache_out" in target:
            Path(target["cache_out"]).write_bytes(SYMBOLS)
            self.plan.update(cache_out=target["cache_out"], cache_out_sha256=CACHE_SHA)
        if "project_file" in target:
            self.plan.update(live_project_key="CPU", root_aliases={"CPU": "PLC"},
                             tia_project_alias_used=True, native_parser_records=1)
        return self.plan

    def import_receipt(self, action):
        assert set(action["after"]) == {"batch_size", "save"}
        assert action["target"]["module_id"] == 1 and action["target"]["import_all"] is True
        assert "save" not in action["target"] and "batch_size" not in action["target"]
        options = {**action["target"], **action["after"]}
        assert not options["save"] and bridge.digest(Path(options["cache_file"])) == CACHE_SHA
        added = int(not self.existing)
        self.existing = True
        self.config = b"updated"
        applied = dict(self.plan, saved=False, read_only=False, status="imported_unsaved", write_attempted=True,
                       configuration_after_sha256=hashlib.sha256(self.config).hexdigest(), tree_published=True,
                       verified_scalar_indices=1, variables_after_count=2,
                       channels_added=added, variables_created=added, channels_after_count=1, bound_channels_after_count=1,
                       batch_size=options["batch_size"], bindings_verified=True)
        result = dict(ok=True, explicit_child_flushes_requested=False,
                      actions=[dict(unit=pro.IMPORT, apply=applied)])
        return dict(ok=True, execution_mode="direct", native_result_may_be_partial=False,
                    root_save_requested=False, requested_action_count=1, completed_action_count=1,
                    direct_action_results=[dict(action_id=pro.IMPORT, result=result)])

    def submit(self, request, request_id, timeout):
        spec = {}
        for key in ("specification", "inspection"):
            if key + "_file" in request:
                path = Path(request[key + "_file"])
                assert bridge.digest(path) == request[key + "_sha256"]
                spec = json.loads(path.read_bytes())
        actions = spec.get("actions", [])
        op = request["op"]
        kind = actions[0]["kind"] if actions else op
        self.calls.append(kind)
        picker = op == bridge.INSPECT and len(actions) == 1 and actions[0].get("catalog_only") is True
        identity = dict(actual_project=str(self.project), project_sha256=None if picker else bridge.digest(self.project),
                        root=self.root, process_id=45, native_thread_id=46, creation_filetime=100,
                        editor_image_sha256="a"*64)
        if request.get("capability_only"):
            result = dict(identity, inspection_completed=True, capability_only=True, write_attempted=False,
                          compiled_kinds=[pro.PLAN, pro.IMPORT, "device-tree-flush", "data-flush",
                                          "root-flush", pro.ROOT85])
        elif op == bridge.INSPECT:
            if picker:
                identity.update(catalog_only=True, features=["device-catalog"])
            rows = [dict(action, before=self.before(action)) for action in actions]
            result = dict(identity, inspection_completed=True, write_attempted=False,
                          all_requested_features_available=True, unsupported_actions=[], partial_inspection=False,
                          native_summary={"root_modified": 0}, action_preimages=rows)
        elif op == bridge.EDIT:
            assert spec["design_preflight"]["project_sha256"] == identity["project_sha256"]
            assert spec["commit"] is False and spec["save_scope"]["root_save"] is False
            if kind == pro.IMPORT:
                result = self.import_receipt(actions[0])
                original = dict(self.plan, status="device_preimage", operation_phase="preimage")
                identity["action_preimages"] = [dict(kind=kind, action_id=kind, target=actions[0]["target"],
                                                     before=original)]
            elif kind == "device-tree-flush":
                result = save_receipt(self.project, output=b"saved")
            elif kind == pro.ROOT85:
                result = check_receipt(self.project, warnings=1, output=b"after check")
            else:
                raise AssertionError(kind)
            result["direct_inspection"] = identity
        else:
            assert op == bridge.REOPEN
            result = dict(identity, **reopen_receipt(self.project, Path(request["closed_copy_file"])))
            self.root = result["state_after"]["root"]
        result.update(ok=True, op=op, actual_project=str(self.project), request_id=request_id,
                      queue_request_sha256=hashlib.sha256(self.request_bytes(request, request_id)).hexdigest(),
                      engineering_delivery_scope_sha256=self.pin, engine_sha256="b"*64,
                      bridge_bootstrap_scope_sha256="c"*64)
        self.change(kind, result)
        return result


class SyncTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.project = self.root / "隔离.MCP"
        self.project.write_bytes(b"fixture project")
        self.cache = self.root / "symbols.aglink"
        self.cache.write_bytes(SYMBOLS)
        self.scope = self.root / "fixture.scope.json"
        self.scope.write_bytes(b"{}")
        self.queue = FixtureQueue(self.project, self.scope)
        self.output = self.root / "report"
        self.args = ["sync", "--driver", "siemens-s7plus", "--project", str(self.project),
                     "--out-dir", str(self.output), "--scope-config", str(self.scope),
                     "--aglink-cache", str(self.cache), "--import-all"]

    def invoke(self, *extra, success=True):
        stream = io.StringIO()
        self.queue.include_status = True
        with patch.object(bridge, "configure", return_value=self.queue), contextlib.redirect_stdout(stream), \
                patch.object(pro, "_disk_status", return_value=({7: ("状态", b"status")}, {"1": ()}),
                             side_effect=getattr(self, "disk_reads", None)):
            code = online.main(self.args + list(extra))
        report = json.loads(stream.getvalue())
        self.assertEqual((code, report["ok"]), (0, True) if success else (1, False), report)
        return report

    def test_device_picker_never_hashes_a_locked_source_or_grants_an_edit(self):
        self.output.mkdir()
        args = SimpleNamespace(connection=None, scope_config=str(self.scope), scope_sha256=None, timeout=60,
                               catalog_only=True)
        real_digest = bridge.digest
        def locked(path):
            if Path(path) == self.project:
                raise PermissionError("sharing violation")
            return real_digest(path)
        with patch.object(bridge, "configure", return_value=self.queue), patch.object(bridge, "digest", locked):
            report = {}
            client = bridge.ProBridge(args, self.project, self.output, report)
            row, = client.inspect("picker", [pro.selector("device-catalog", module_id=1)], clean=False)
            self.assertFalse(row["write_attempted"])
            self.assertIsNone(client.expected_sha)
            self.assertEqual(report["editor"]["process_id"], 45)
            self.assertEqual(report["editor"]["creation_filetime"], 100)
            for op, spec in ((bridge.EDIT, None), (bridge.REOPEN, None),
                             (bridge.INSPECT, {"actions": [pro.selector("data-catalog", module_id=2)]})):
                with self.assertRaisesRegex(ValueError, "fingerprintless"):
                    client.submit("forbidden", op, specification=spec)
            self.assertEqual(self.queue.calls, ["device-catalog"])
            args.catalog_only = False
            with self.assertRaises(PermissionError):
                bridge.ProBridge(args, self.project, self.output, {})

    def test_locked_hardlink_picker_requires_correlated_native_file_identity(self):
        alias = self.root / "alternate.MCP"
        alias.hardlink_to(self.project)
        self.output.mkdir()
        args = SimpleNamespace(connection=None, scope_config=str(self.scope), scope_sha256=None,
                               timeout=60, catalog_only=True)
        def deny_source(method):
            def guarded(path, *args, **kwargs):
                if path in (alias, self.project):
                    raise AssertionError("Source opened during locked directory lookup")
                return method(path, *args, **kwargs)
            return guarded
        proof = dict(catalog_same_file=True, catalog_requested_project=str(self.project))
        with patch.object(bridge, "configure", return_value=self.queue), \
                patch.object(Path, "open", deny_source(Path.open)), \
                patch.object(Path, "resolve", deny_source(Path.resolve)):
            for n, evidence in enumerate((proof, {}, dict(proof, other_project=True),
                                          dict(proof, catalog_requested_project=str(alias)),
                                          dict(proof, write_attempted=True), dict(proof, catalog_same_file=1))):
                self.queue.change = lambda kind, reply: reply.update(actual_project=str(alias), **evidence)
                client = bridge.ProBridge(args, self.project, self.output, {})
                action = pro.selector("device-catalog", module_id=1)
                if not n:
                    result, = client.inspect("locked", [action], clean=False)
                    self.assertEqual(result["devices"][0]["name"], "设备0")
                    self.assertIsNone(client.expected_sha)
                    with self.assertRaisesRegex(ValueError, "fingerprintless"):
                        client.submit("invalid", bridge.EDIT)
                else:
                    with self.subTest(n=n), self.assertRaises(ValueError):
                        client.inspect("invalid" + str(n), [action], clean=False)
        self.assertEqual(self.queue.calls, ["device-catalog"] * 6)

    def test_pro_both_explicit_inputs_block_preview_and_cache_mismatch_before_bridge(self):
        path = self.root / "selected.json"
        self.args.remove("--import-all")
        row = dict(container_kind="plc_tag_table", gvl="Table", symbol_parts=["X"])
        for option in ("--tags-file", "--tags-manifest"):
            for fields in (dict(capture=dict(preview_only=True)), dict(complete=False),
                           dict(provenance=dict(aglink_cache_sha256="0"*64))):
                with self.subTest(option=option, fields=fields):
                    path.write_text(json.dumps(dict(tags=[row], **fields)), "utf-8")
                    report = self.invoke(option, str(path), success=False)
                    self.assertTrue(report["errors"])
                    self.assertFalse(self.queue.calls)
                    self.assertEqual(self.project.read_bytes(), b"fixture project")

    def test_pro_symbol_selection_never_publishes_native_rw_for_read_only_manifest(self):
        self._reject_published_rw("Table")

    def test_localized_table_selection_preserves_writable_denial_on_second_plan(self):
        self._reject_published_rw("历史表")

    def _reject_published_rw(self, table):
        self.args.remove("--import-all")
        path = self.root / "selected.json"
        row = dict(container_kind="plc_tag_table", gvl="Table", symbol_parts=["X"], mcgs_kind=2,
                   external_flags=dict(ExternalAccessible=True, ExternalVisible=True, ExternalWritable=False))
        path.write_text(json.dumps(dict(tags=[row], plc=dict(name="CPU", device_name="Line-A"))), "utf-8")

        def reply(kind, data):
            if kind == pro.PLAN:
                plan = data["action_preimages"][0]["before"]
                plan.update(root_aliases={"CPU": "PLC"}, live_project_key="CPU", selected_project_keys=["CPU"])
                plan["channels"][0].update(tag=f"PLC.Tags.{table}.X", rw_dir=2)

        self.queue.change = reply
        report = self.invoke("--tags-file", str(path), "--tia-plc", "Line-A",
                             "--s7plus-direction-policy", "native", success=False)
        self.assertEqual(self.queue.calls.count(pro.PLAN), 2, report)
        self.assertIn("direction", report["errors"][0])
        self.assertNotIn(pro.IMPORT, self.queue.calls)
        self.assertEqual(self.project.read_bytes(), b"fixture project")

    def test_auto_family_dry_run_and_cache_out(self):
        output = self.root / "out.aglink"
        report = self.invoke("--dry-run", "--cache-out", str(output))
        self.assertEqual(report["status"], "planned")
        self.assertEqual(output.read_bytes(), SYMBOLS)
        self.assertEqual(self.queue.calls, [bridge.INSPECT, "device-catalog", pro.PLAN])
        self.assertEqual(self.project.read_bytes(), b"fixture project")

    def test_reserialized_store_requires_independent_selected_cache_evidence(self):
        from pro_s7plus_catalog import Catalog
        from test_offline_pro_s7plus_sync import payload, CPU
        def catalog(cache, index=1):
            fields = dict(driver_configuration_blob_hex=payload([index], cache=cache).hex(), records=[1])
            return Catalog({}, [], fields, {"tag": {"var_name": "v", "scalar_index": 1}}, {})
        old, new = b"AGLINK\0\0original", b"AGLINK\0\0native"
        before, after = catalog(old), catalog(new)
        proof = dict(native_cache_verified=True, cpu=CPU, checked_channels=1,
                     configuration_before=pro.configuration_hash(before),
                     configuration_after=pro.configuration_hash(after),
                     cache_before=hashlib.sha256(old).hexdigest(), cache_after=hashlib.sha256(new).hexdigest())
        def check(snapshot, **fields):
            return pro.check_saved(before, snapshot, dict(s7plus_store_projection={**proof, **fields}))
        self.assertTrue(check(after)["tlv5_changed"])
        for key, value in (("checked_channels", True), ("cpu", "foreign"), ("cache_after", "a"*64),
                           ("configuration_before", "0"*64), ("native_cache_verified", False)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                check(after, **{key: value})
        with self.assertRaises(ValueError):
            pro.check_saved(before, after, {})
        moved = catalog(new, 2)
        with self.assertRaisesRegex(ValueError, "outside TLV"):
            check(moved, configuration_after=pro.configuration_hash(moved))

    def test_warm_frontend_needs_two_stores_reload_and_correlated_hashes(self):
        host = dict(frontend_present=True, frontend_snapshot_verified=True, frontend_fingerprint="owner")
        plan = dict(host_location=host, frontend_fingerprint="owner")
        verified = dict(host, frontend_repeat_store_verified=True, frontend_reloaded=True,
                        frontend_store_verified=True, frontend_original_store_sha256="1"*64,
                        frontend_source_blob_sha256="2"*64, frontend_staged_store_sha256="3"*64,
                        frontend_cache_reencoded=True)
        applied = dict(plan, host_location=verified, configuration_after_sha256="3"*64)
        self.assertTrue(pro.check_frontend(plan, plan, applied)["frontend_cache_reencoded"])
        for key in verified:
            bad = {**applied, "host_location": {k:v for k,v in verified.items() if k != key}}
            with self.subTest(key=key), self.assertRaises(ValueError):
                pro.check_frontend(plan, plan, bad)
        with self.assertRaises(ValueError):
            pro.check_frontend(plan, plan, dict(applied, configuration_after_sha256="4"*64))
        with self.assertRaises(ValueError):
            pro.check_frontend(plan, dict(plan, frontend_fingerprint="different"), applied)

    def test_full_run_on_pro_with_cold_readback(self):
        report = self.invoke("--family", "pro", "--close-reopen", "--batch-size", "25")
        self.assertEqual(report["stages"]["import"]["batch_size"], 25)
        self.assertEqual(report["stages"]["root85"]["warning_count"], 1)
        self.assertEqual(report["stages"]["cold"]["bound_channels"], 1)
        self.assertEqual(self.queue.calls, [bridge.INSPECT, "device-catalog", pro.PLAN, pro.IMPORT,
                                          "device-catalog", "device-tree-flush", pro.ROOT85,
                                          "device-catalog", bridge.REOPEN, "device-catalog"])
        self.assertEqual(len({row["request_id"] for row in report["requests"]}), len(self.queue.calls))
        self.assertEqual(report, json.loads((self.output / "online_sync_report.json").read_bytes()))

    def test_unsaved_import_has_only_memory_proof(self):
        report = self.invoke("--no-save", "--no-compile")
        self.assertEqual(report["status"], "imported_unsaved")
        self.assertFalse(report["saved"])
        self.assertFalse(report["native_compile_verified"])
        self.assertIn("memory", report["stages"])
        self.assertNotIn("device-tree-flush", self.queue.calls)
        self.assertNotIn(pro.ROOT85, self.queue.calls)
        self.assertEqual(self.project.read_bytes(), b"fixture project")

    def test_without_compile_still_checks_saved_catalog(self):
        report = self.invoke("--no-compile")
        self.assertFalse(report["native_compile_verified"])
        self.assertNotIn(pro.ROOT85, self.queue.calls)
        self.assertIn("saved", report["stages"])

    def test_ap21_reuses_staged_cache(self):
        tia = self.root / "sample.ap21"
        tia.write_bytes(b"marker")
        system = self.root / "System"
        system.mkdir()
        for name in ("PEData.idx", "PEData.plf"):
            (system / name).write_bytes(b"fixture")
        self.args[-3:-1] = ["--tia-project", str(tia)]
        report = self.invoke()
        self.assertIs(report["stages"]["plan"]["ap21_alias_staged"], True)
        self.assertEqual(self.queue.calls.count(pro.IMPORT), 1)

    def test_no_delta_does_not_save_or_reopen(self):
        self.queue.existing = True
        report = self.invoke("--close-reopen")
        self.assertEqual(report["status"], "no_changes")
        self.assertNotIn(pro.IMPORT, self.queue.calls)
        self.assertNotIn(bridge.REOPEN, self.queue.calls)

    def test_cache_only_refresh_is_persisted(self):
        self.queue.existing = self.queue.cache_refresh = True
        report = self.invoke("--close-reopen")
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["stages"]["import"]["channels_added"], 0)
        self.assertEqual(report["stages"]["cold"]["bound_channels"], 1)
        self.assertIn(pro.ROOT85, self.queue.calls)

    def test_unplanned_rebinding_is_rejected(self):
        def change(kind, reply):
            if kind == pro.PLAN:
                reply["action_preimages"][0]["before"]["planned_rebindings"] = 1
        self.queue.change = change
        self.invoke(success=False)
        self.assertNotIn(pro.IMPORT, self.queue.calls)

    def blocked_frontend(self, kind, reply):
        if kind == pro.PLAN:
            reply["action_preimages"][0]["before"].update(
                host_location={"frontend_present": True}, apply_available=False,
                apply_unavailable_reason="An active S7Plus frontend may own unsaved settings. Reopen a clean copy before import.")

    def test_readonly_cold_frontend_plan_reports_block(self):
        self.queue.change = self.blocked_frontend
        report = self.invoke("--dry-run")
        self.assertIs(report["stages"]["plan"]["apply_available"], False)
        self.assertIs(report["stages"]["plan"]["requires_empty_g2_preparation"], True)
        self.assertEqual(self.queue.calls, [bridge.INSPECT, "device-catalog", pro.PLAN])

    def test_cold_frontend_never_auto_prepares_or_imports(self):
        self.queue.change = self.blocked_frontend
        self.invoke(success=False)
        self.assertEqual(self.queue.calls, [bridge.INSPECT, "device-catalog", pro.PLAN])

    def test_unrelated_block_cannot_be_reclassified_as_frontend(self):
        def change(kind, reply):
            self.blocked_frontend(kind, reply)
            if kind == pro.PLAN:
                reply["action_preimages"][0]["before"]["apply_unavailable_reason"] = "PLC identity changed."
        self.queue.change = change
        self.invoke("--dry-run", success=False)
        self.assertNotIn(pro.IMPORT, self.queue.calls)

    def test_contradictory_plan_delta_is_rejected(self):
        def change(kind, reply):
            if kind == pro.PLAN:
                reply["action_preimages"][0]["before"]["changed"] = False
        self.queue.change = change
        self.invoke(success=False)
        self.assertNotIn(pro.IMPORT, self.queue.calls)

    def test_wrong_import_preimage_is_not_persisted(self):
        def change(kind, reply):
            if kind == pro.IMPORT:
                reply["direct_inspection"]["action_preimages"][0]["before"]["channels_sha256"] = "e"*64
        self.queue.change = change
        self.invoke(success=False)
        self.assertNotIn("device-tree-flush", self.queue.calls)

    def test_changed_configuration_result_is_not_persisted(self):
        def change(kind, reply):
            if kind == pro.IMPORT:
                self.queue.config = b"drift"
        self.queue.change = change
        self.invoke(success=False)
        self.assertNotIn("device-tree-flush", self.queue.calls)

    def test_readonly_dirty_catalog_marks_actual_status_slot(self):
        self.queue.typed = False
        calls = []
        def inspect(phase, actions, clean):
            calls.append((phase, clean, [action["kind"] for action in actions]))
            result = [self.queue.before(action) for action in actions]
            if phase == "catalog":
                result[0]["native_device_document_dirty_int32"] = 1
                result[1]["records"] = [dict(native_id=0, name="State-A", native_type=2),
                                        dict(native_id=1, name="Pump_通信状态", native_type=1)]
            else:
                result[0].update(status_variable_name="state-a", status_variable_id=0)
            return result
        session = SimpleNamespace(inspect=inspect, expected_sha=bridge.digest(self.project))
        result = pro.catalog(session, "catalog", "", None)
        self.assertEqual(calls, [("catalog", False, ["device-catalog", "data-catalog"]),
                                 ("catalog_probe", False, [pro.PLAN])])
        self.assertTrue(result.variables["state-a"]["is_system"])
        self.assertFalse(result.variables["pump_通信状态"].get("is_system", False))

    def test_status_slot_unbound_or_inconsistent_identity(self):
        for name, ident in (("", 0xffffffff), ("状态", 8), ("", 7)):
            with self.subTest(name=name, ident=ident):
                devices = self.queue.devices()
                devices["devices"][0].update(status_variable_name=name, status_variable_id=ident)
                session = SimpleNamespace(inspect=Mock(return_value=[
                    devices, self.queue.before({"kind": "data-catalog"})]))
                if name:
                    with self.assertRaisesRegex(ValueError, "status binding"):
                        pro.catalog(session, "catalog", "", None)
                else:
                    result = pro.catalog(session, "catalog", "", None)
                    self.assertEqual(result.variables["状态"].get("is_system", False), ident == 7)

    def test_probe_when_typed_records_are_separate(self):
        self.queue.typed = False
        self.invoke()
        self.assertEqual(self.queue.calls.count(pro.PLAN), 4)

    def test_scalar_index_drift_after_reopen_is_rejected(self):
        self.queue.typed = False
        def change(kind, reply):
            if kind == pro.PLAN and bridge.REOPEN in self.queue.calls:
                reply["action_preimages"][0]["before"]["channels"][0]["scalar_index"] += 1
        self.queue.change = change
        report = self.invoke("--close-reopen", success=False)
        self.assertIn("Existing channel metadata", report["errors"][0])
        self.assertIn("saved", report["stages"])
        self.assertNotIn("cold", report["stages"])

    def test_disallowed_family_and_driver(self):
        for option in [["--family", "stu"], ["--driver", "inovance-freetag"],
                       ["--family", "pro", "--project", "sample.mcs"]]:
            with self.subTest(option=option), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                online.main(self.args + option)

    def test_stu_and_inovance_dispatch_are_preserved(self):
        for driver, entry in (("inovance-freetag", "cmd_sync"), ("siemens-s7plus", "cmd_s7plus_sync")):
            with patch.object(online, entry, return_value=13) as callback:
                result = online.main(["sync", "--project", "example.MCS", "--connection", "fixture.json",
                                      "--driver", driver, "--out-dir", str(self.output)])
                self.assertEqual(result, 13)
                callback.assert_called_once()

    def test_wrong_scope_fails_before_queue(self):
        self.invoke("--scope-sha256", "0"*64, success=False)
        self.assertFalse(self.queue.calls)

    def test_mismatched_device_identity(self):
        identity = self.root / "device.json"
        identity.write_text(json.dumps({"path": ["设备0"], "uid": "other.ui"}))
        self.invoke("--device-path-file", str(identity), success=False)
        self.assertNotIn(pro.PLAN, self.queue.calls)

    def test_stale_connection_receipt(self):
        conn = self.root / "connection.json"
        conn.write_text(json.dumps(dict(scope_config=str(self.scope), scope_sha256=self.queue.pin,
                                        family="pro", target={"pid": 99, "creation_filetime": 100, "ui_thread": 46})))
        self.args[7:9] = ["--connection", str(conn)]
        self.invoke(success=False)
        self.assertEqual(self.queue.calls, [bridge.INSPECT])

    def test_capability_and_identity_rejection(self):
        for key, value in (("compiled_kinds", []), ("engineering_delivery_scope_sha256", "0"*64),
                           ("actual_project", "other.MCP"), ("queue_request_sha256", "0"*64)):
            with self.subTest(key=key):
                self.args[6] = str(self.root / key)
                self.queue.change = lambda kind, reply: reply.update({key: value})
                self.invoke(success=False)
        self.assertNotIn("device-catalog", self.queue.calls)

    def test_engine_drift_detected_before_writes(self):
        def change(kind, reply):
            if kind == pro.PLAN:
                reply["engine_sha256"] = "d"*64
        self.queue.change = change
        self.invoke(success=False)
        self.assertNotIn(pro.IMPORT, self.queue.calls)

    def test_source_drift(self):
        def change(kind, reply):
            if kind == pro.PLAN:
                self.cache.write_bytes(b"drift")
        self.queue.change = change
        self.invoke(success=False)
        self.assertNotIn(pro.IMPORT, self.queue.calls)

    def test_first_import_all_alias_collision_cannot_disappear_in_second_plan(self):
        def change(kind, reply):
            if kind == pro.PLAN and self.queue.calls.count(kind) == 1:
                plan = reply["action_preimages"][0]["before"]
                plan.update(root_aliases={"CPU": "PLC"}, requested_count=2,
                            naming_conflicts=[dict(tag="PLC.Blocks.DB.A_B", alias="A_B")])
                plan["channels"][0].update(tag="PLC.Blocks.DB.A-B", var_name="A_B", project_key="CPU")
        self.queue.change = change
        report = self.invoke("--tia-plc", "CPU", success=False)
        evidence = report["stages"]["initial_selection"]
        self.assertIs(evidence["request"]["import_all"], True)
        self.assertEqual(evidence["cpu"], "CPU")
        self.assertEqual(evidence["naming_conflicts"][0]["tag"], "PLC.Blocks.DB.A_B")
        self.assertEqual((evidence["requested_count"], evidence["selected_count"]), (2, 1))
        self.assertEqual(self.queue.calls.count(pro.PLAN), 1)
        self.assertNotIn(pro.IMPORT, self.queue.calls)

    def test_omitted_first_plan_row_rejected_even_without_conflict_list(self):
        def change(kind, reply):
            if kind == pro.PLAN:
                reply["action_preimages"][0]["before"]["requested_count"] = 2
        self.queue.change = change
        report = self.invoke(success=False)
        self.assertIn("requested_count", report["errors"][0])
        self.assertNotIn(pro.IMPORT, self.queue.calls)

    def test_missing_original_count_cannot_authorize_full_import(self):
        def change(kind, reply):
            if kind == pro.PLAN:
                reply["action_preimages"][0]["before"].pop("requested_count")
        self.queue.change = change
        report = self.invoke(success=False)
        self.assertIn("requested_count", report["errors"][0])
        self.assertNotIn(pro.IMPORT, self.queue.calls)

    def test_second_plan_cannot_omit_a_requested_leaf_after_clean_first_plan(self):
        def change(kind, reply):
            if kind == pro.PLAN:
                plan = reply["action_preimages"][0]["before"]
                plan.update(root_aliases={"CPU": "PLC"}, selected_project_keys=["CPU"], live_project_key="CPU")
                row = plan["channels"][0]
                row.update(project_key="CPU")
                if self.queue.calls.count(kind) == 1:
                    plan["channels"].append(dict(row, tag="PLC.Tags.B", var_name="B"))
                    plan.update(selected_count=2, requested_count=2, planned_channels_added=2, planned_variables_created=2)
        self.queue.change = change
        report = self.invoke("--tia-plc", "CPU", success=False)
        self.assertEqual(report["stages"]["initial_selection"]["requested_count"], 2)
        self.assertEqual(self.queue.calls.count(pro.PLAN), 2)
        self.assertIn("omitted explicitly selected tags", report["errors"][0])
        self.assertNotIn(pro.IMPORT, self.queue.calls)

    def test_disk_live_status_mismatch_blocks_even_empty_device_preparation(self):
        self.disk_reads = [({8: ("状态", b"status")}, {"1": (), "2": ()})]
        result = self.invoke("--prepare-empty-g2", str(self.project), success=False)
        self.assertIn("Saved and live Pro status bindings differ", result["errors"][0])
        self.assertNotIn("device-tree-flush", self.queue.calls)
        self.assertNotIn(pro.IMPORT, self.queue.calls)

    def test_saved_window_status_drift_stops_before_root85(self):
        self.disk_reads = [({7: ("状态", b"before")}, {"1": (), "2": ()}),
                           ({7: ("状态", b"after")}, {"1": (), "2": ()})]
        report = self.invoke(success=False)
        self.assertIn("protected objects changed", report["errors"][0])
        self.assertEqual(self.queue.calls.count("device-tree-flush"), 1)
        self.assertNotIn(pro.ROOT85, self.queue.calls)

    def test_standalone_without_bundled_reader_preserves_preview_only(self):
        self.disk_reads = ImportError("no reader")
        report = self.invoke("--dry-run")
        self.assertFalse(report["stages"]["plan"]["apply_available"])
        self.output = self.root / "write"
        self.args[self.args.index("--out-dir") + 1] = str(self.output)
        report = self.invoke(success=False)
        self.assertIn("all windows", report["errors"][0])
        self.assertNotIn(pro.IMPORT, self.queue.calls)

    def test_conflicting_plan(self):
        def change(kind, reply):
            if kind == pro.PLAN:
                reply["action_preimages"][0]["before"]["naming_conflicts"] = [TAG]
        self.queue.change = change
        self.invoke(success=False)
        self.assertNotIn(pro.IMPORT, self.queue.calls)

    def test_wrong_binding_stops_before_save(self):
        def change(kind, reply):
            if kind == "device-catalog" and self.queue.existing:
                reply["action_preimages"][0]["before"]["devices"][0]["channels"][0]["var_id"] = 42
        self.queue.change = change
        self.invoke(success=False)
        self.assertNotIn("device-tree-flush", self.queue.calls)

    def test_root85_incomplete_report_retains_saved_evidence(self):
        def change(kind, reply):
            if kind == pro.ROOT85:
                reply["error_warning_counts_known"] = False
        self.queue.change = change
        report = self.invoke("--close-reopen", success=False)
        self.assertTrue(report["persistence_attempted"])
        self.assertTrue(report["stages"]["save"]["root_save_verified"])
        self.assertNotIn(bridge.REOPEN, self.queue.calls)

    def test_timeout_records_original_request_without_replay(self):
        def change(kind, reply):
            if kind == pro.IMPORT:
                raise TimeoutError("unknown writer outcome")
        self.queue.change = change
        report = self.invoke(success=False)
        self.assertEqual(self.queue.calls.count(pro.IMPORT), 1)
        record = json.loads((self.output / "import.request.json").read_bytes())
        self.assertEqual(record["queue_request_sha256"], report["last_request"]["queue_request_sha256"])
        self.assertFalse(report["automatic_retry"])

    def test_cold_drift_rejected(self):
        def change(kind, reply):
            if kind == "device-catalog" and self.queue.root != DOCUMENT:
                reply["action_preimages"][0]["before"]["devices"][0]["channels"][0]["rw_dir"] = 0
        self.queue.change = change
        report = self.invoke("--close-reopen", success=False)
        self.assertIn("reopen", report["stages"])
        self.assertNotIn("cold", report["stages"])


if __name__ == "__main__":
    unittest.main()
