"""Detached replay of the final-channel removal with a stale ledger comment.

replay() accepts a private field.json (run, config and baselines), the
matching MCS/.bak and S7 cache, and four read-only queue receipts named by
operation. The verified empty manifest supplies the initial selection.
The optional second cache replays a subsequent scan with XML and receipts.
No editor discovery, process attachment, or in-place work on field files.
"""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import shutil
import unittest
from unittest.mock import patch

from engine.adapters.hmi import auto_route, mcgs_stu_bridge as s7, s7_cache
from engine.adapters.hmi import stu_delete_capability as caps
from engine.adapters.hmi.mcgs_stu import StuBridge
from engine.adapters.hmi.mcgs_stu_cleanup import McgsStuCleanupBridge
from engine.adapters.hmi.stu_lifecycle import _identities
from engine.core import orchestrator
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig, CanonicalTagIR, SyncPlan
from tests.stu_v2_image import make_reindexed_copy
from tests.test_stu_delete_proof import delete_receipt
from tests.external_samples import native_enabled, sample


def _json(path):
    return json.loads(path.read_bytes())


def _empty_selection(manifest, paths):
    db, = [c for c in manifest["containers"] if c["kind"] == "global_db" and c["number"] == 1]
    if (db["name"] != "数据块_1" or db["declarations"] != [] or db["member_count"] != 0
            or manifest["tags"] != [] or paths != {} or manifest["summary"]["tag_count"] != 0):
        raise ValueError("只能回放 DB1 已清空的现场清单")
    return manifest["tags"]


def replay(snapshot_dir, cache_dir, later_cache_dir=None):
    case = FinalChannel()
    try:
        return case.run_field(Path(snapshot_dir).resolve(strict=True), Path(cache_dir).resolve(strict=True),
                              Path(later_cache_dir).resolve(strict=True) if later_cache_dir else None)
    finally:
        case.doCleanups()


class FinalChannel(unittest.TestCase):
    @unittest.skipUnless(native_enabled() and sample("STU_FIELD_DIR").is_dir() and sample("STU_EMPTY_CACHE").is_dir(),
                         "需要隔离现场样本 STU_FIELD_DIR 和 STU_EMPTY_CACHE")
    def test_isolated_final_channel(self):
        later = sample("STU_LATER_CACHE")
        result = self.run_field(sample("STU_FIELD_DIR"), sample("STU_EMPTY_CACHE"),
                                later if later.is_dir() else None)
        self.assertEqual(result["source_sha"], result["rolled_back"])

    def test_last_channel_replay_requires_a_real_empty_db(self):
        block = dict(name="数据块_1", kind="global_db", number=1, declarations=[], member_count=0)
        doc = dict(tags=[], summary={"tag_count": 0}, containers=[block])
        self.assertEqual(_empty_selection(doc, {}), [])
        for changed, paths in ((dict(doc, containers=[]), {}), (dict(doc, tags=["测试变量"]), {}),
                               (doc, {"测试变量": "PLC.Blocks.DB1.测试变量"}),
                               (dict(doc, containers=[dict(block, declarations=["测试变量"])]), {})):
            with self.assertRaises(ValueError):
                _empty_selection(changed, paths)

    def later_plan(self, engine, db, binding, cache):
        raw = self.snapshot / "raw"
        capture = _json(raw / "collector_receipt.json")
        manifest_path, symbols = cache / "tia_tags_manifest.json", cache / "symbols.aglink"
        manifest = s7_cache._skill()[1].load_manifest(manifest_path, tia_plc=binding.plc_cpu)
        self.assertTrue(manifest["capture"]["saved_revision_stable"])
        self.assertNotEqual(manifest["project"]["saved_last_modified_utc"], self.initial_saved_utc)
        self.assertEqual(s7_cache._fingerprints(Path(binding.plc_project_path)),
                         manifest["provenance"]["snapshot_files_sha256"])
        self.assertEqual(s7_cache.scan_manifest(raw, capture)["manifest_sha256"],
                         manifest["provenance"]["scan_manifest_sha256"])
        paths, path_file = s7_cache._cached_paths("mcgs_stu", manifest, symbols, reuse_only=True)
        options = dict(binding.hmi_options, tia_tags_manifest=str(manifest_path), aglink_cache=str(symbols),
                       native_paths=paths, native_paths_file=str(path_file))
        # Separate binding keeps the original stale mapping for both scans.
        b = db.save_binding(replace(binding, binding_id="fixture_updated", hmi_options=options))
        db.save_mappings(b.binding_id, [self.old])
        self.receipt_prefix = "latest-"
        scan = engine.scan(b.binding_id, raw_root=raw)
        change, = db.get_run(b.binding_id, scan["run_id"])["plan"].items
        self.assertEqual((change.action, change.execution_tier), ("UPDATE_METADATA", "auto_apply"))
        self.assertEqual((change.hmi_var_id, change.old_comment, change.new_comment), (5, self.live_note, ""))
        self.assertEqual(change.new_tag.comment_available, True)
        self.assertFalse(db.list_backups(b.binding_id))
        return change.action.value

    def run_field(self, snapshot, cache, later_cache):
        root = Path(self.enterContext(TemporaryDirectory(prefix="stu-live-delete-"))).resolve()
        self.snapshot = snapshot
        fixture = _json(snapshot / "field.json")
        run, cfg = fixture["run"], fixture["config"]
        prior, = SyncPlan.from_json(run["plan_json"]).items
        self.assertEqual(prior.action, "CONFLICT_HMI_DRIFT")
        self.old, = [CanonicalTagIR.from_dict(t) for t in fixture["baselines"]]
        self.assertEqual(self.old, prior.old_tag)
        self.assertEqual((self.old.hmi_var_id, self.old.comment), (5, ""))
        self.assertTrue(self.old.symbolic_path and self.old.hmi_channel_path.endswith(self.old.symbolic_path))
        project = snapshot / Path(cfg["hmi_project_path"]).name
        bak = Path(str(project) + ".bak")
        sha, bak_sha = s7._sha(project), s7._sha(bak)
        self.assertEqual(sha, run["snapshot_sha256"])
        self.addCleanup(lambda: self.assertEqual((s7._sha(project), s7._sha(bak)), (sha, bak_sha)))
        self.project = Path(shutil.copyfile(project, root / "copy.MCS"))
        side = Path(shutil.copyfile(bak, root / "copy.MCS.bak"))
        manifest_path, symbols = cache / "tia_tags_manifest.json", cache / "symbols.aglink"
        manifest = s7_cache._skill()[1].load_manifest(manifest_path, tia_plc=run["resolved_cpu"])
        paths, path_file = s7_cache._cached_paths("mcgs_stu", manifest, symbols, reuse_only=True)
        tags = _empty_selection(manifest, paths)
        self.assertEqual(manifest["capture"]["saved_revision_stable"], True)
        self.initial_saved_utc = manifest["project"]["saved_last_modified_utc"]
        self.assertTrue(self.initial_saved_utc)
        connection = root / "connection.json"
        connection.write_text(json.dumps(dict(status="connected", family="stu", phase="ready",
            reused_connection=True, project_written=False, queue_liveness={"verified": True}, scope_sha256="e"*64,
            target=dict(editor=str(root / "McgsSetStu.exe"), pid=214, ui_thread=11, creation_filetime=172300000),
            active_engine=dict(bootstrap_scope_sha256="b"*64, engine_scope_sha256="e"*64,
                               sha256=caps.ENGINE_SHA256))), encoding="utf-8")
        db = RegistryDB(root / "fixture.sqlite3")
        self.addCleanup(db.close)
        engine = orchestrator.Orchestrator(db)
        self.addCleanup(engine.close)
        bid = run["binding_id"]
        b = db.save_binding(BindingConfig(binding_id=bid, plc_cpu=run["resolved_cpu"], hmi_mode="online_stu",
            plc_project_path=str(snapshot / Path(cfg["plc_project_path"]).name), hmi_device=cfg["hmi_device"],
            hmi_driver=cfg["hmi_driver"], hmi_project_path=str(self.project), s7plus_direction_policy="native",
            hmi_options=dict(device_row="1", connection=str(connection), tia_tags_manifest=str(manifest_path),
                             aglink_cache=str(symbols), native_paths_file=str(path_file), native_paths=paths)))
        db.save_mappings(bid, [self.old])
        reader = McgsStuCleanupBridge(work_root=root / "jet", warm_read=True)
        offline = replace(b, hmi_mode="offline_mcs")
        self.before = reader.read_offline(offline, require_compiled_ids=True)
        self.assertEqual((len(self.before.channels), len(self.before.variables)), (1, 6))
        self.live_note = self.before.variables[-1].comment
        self.assertTrue(self.live_note)
        self.assertEqual(_identities(self.before.channels), [
            (self.old.hmi_channel_path, self.old.hmi_var_name, 5, 1, 2)])
        self.saved = root / "after.MCS"
        self.after = make_reindexed_copy(self.project, self.saved, {5})
        self.assertEqual(self.after.variables, self.before.variables[:-1])
        self.assertEqual(self.after.channels, [])
        self.events, self.memory = [], self.before
        plc = SimpleNamespace(collect=lambda *a, **kw: list(tags),
                              last_receipt=dict(raw_root=str(cache), cpu_name=b.plc_cpu, tag_count=0))
        self.enterContext(patch.object(engine, "_route", side_effect=lambda binding: binding))
        self.enterContext(patch.object(auto_route, "_stu_processes", return_value={214: 172300000}))
        self.enterContext(patch.object(auto_route, "verify_stu_reuse", side_effect=lambda binding, *_: binding))
        self.enterContext(patch.object(orchestrator, "_stu_processes", return_value={}))
        self.enterContext(patch.dict(caps._CAPS, clear=True))
        self.enterContext(patch.object(caps, "_release", return_value=(root / "fixture.py", root)))
        self.enterContext(patch.object(caps, "_prepare", side_effect=AssertionError("禁止连接编辑器")))
        self.enterContext(patch.object(StuBridge, "_run", lambda bridge, op, **kw: self.rpc(bridge, op, **kw)))
        comment_plan = self.later_plan(engine, db, b, later_cache) if later_cache else None
        self.receipt_prefix = ""
        self.enterContext(patch.object(engine, "_plc", return_value=plc))
        self.enterContext(patch.object(s7, "_manifest", return_value=manifest))
        scan = engine.scan(bid, trigger="watch", raw_root=cache, auto_execute_safe=True)
        self.assertEqual(scan["plan"]["summary"]["by_action"], {"DELETE": 1})
        result = scan["auto_applied_result"]
        self.assertEqual(result["applied_count"], 1)
        proof = result["receipt"]
        self.assertTrue(proof["zero_dangling_channels"] and proof["channel_obj_ids_verified"])
        self.assertFalse(proof["project_closed"] or proof["project_reopened"])
        self.assertEqual([op for op in self.events if op in ("data-delete-batch", "compile", "project-save")],
                         ["data-delete-batch", "compile", "project-save"])
        self.assertFalse(db.list_mappings(bid))
        disk = reader.read_offline(offline, require_compiled_ids=True)
        self.assertEqual(disk.receipt["table_count"], proof["table_count"])
        self.assertTrue(disk.receipt["channel_obj_ids_verified"] and disk.receipt["zero_dangling_channels"])
        self.assertEqual((disk.variables, disk.channels), (self.after.variables, []))
        published = s7._sha(self.project)
        self.assertEqual(published, s7._sha(self.saved))
        self.assertEqual(engine.scan(bid, raw_root=cache)["plan"]["items"], [])
        self.assertEqual(len(db.list_backups(bid)), 1)
        engine.rollback(bid, result["backup_id"])
        self.assertEqual((s7._sha(self.project), s7._sha(side)), (sha, bak_sha))
        restored, = db.list_mappings(bid)
        self.assertEqual(restored.hmi_var_id, 5)
        self.assertEqual(restored.hmi_var_name, self.old.hmi_var_name)
        self.assertEqual(restored.comment, self.live_note)
        return dict(simulated_native=True, source_sha=sha, published_sha=published, rolled_back=s7._sha(self.project),
                    channels=(1, 0), variables=(6, 5), rescan=0, restored_comment=restored.comment,
                    later_comment_plan=comment_plan)

    def rpc(self, bridge, operation, **kw):
        self.assertEqual(Path(bridge.project), self.project)
        self.events.append(operation)
        op = "data-reference-inspect" if operation == "data-reference-read" else operation
        identity = dict(engine_family="McgsStu", project_path=str(self.project), application_project_path=str(self.project),
                        actual_project=str(self.project), expected_project=str(self.project), process_id=214,
                        thread_id=11, creation_filetime=172300000, engine_sha256=caps.ENGINE_SHA256,
                        engineering_delivery_scope_sha256="e"*64, bridge_bootstrap_scope_sha256="b"*64)
        response = dict(ok=True, read_only=True, write_attempted=False, op=op)
        if op in (StuBridge.STATE, "data-reference-inspect", "device-catalog", "data-catalog"):
            response = _json(self.snapshot / (self.receipt_prefix + op + ".json"))
            self.assertEqual(response["engine_sha256"], caps.ENGINE_SHA256)
            if op == "data-reference-inspect":
                self.assertEqual(kw["spec"]["native_id"], 5)
                self.assertEqual(kw["spec"]["name"], response["record"]["name"])
            elif op == "device-catalog" and self.memory is self.after:
                response["devices"][0].update(channels=[], channel_count=0, bound_channel_count=0)
            elif op == "data-catalog" and self.memory is self.after:
                response.update(records=response["records"][:5], data_count=5)
        elif op == "capabilities":
            response.update(features={k: {"state": "located"} for k in caps._OPS}, native_write=list(caps._OPS))
        elif op == "data-delete-batch":
            self.assertIs(self.memory, self.before)
            variables = [dict(native_id=5, name=self.old.hmi_var_name)]
            self.assertEqual(kw["spec"], dict(variables=variables, delete_bound_channels=True,
                                            force_referenced=False, save=False))
            inventory = (_identities(self.before.channels),
                         {v.var_id: (v.var_name, v.mcgs_kind, v.comment) for v in self.before.variables}, [])
            response.update(delete_receipt(variables, inventory[0], bridge.device, inventory=inventory))
            self.memory = self.after
        elif op == "compile":
            self.assertIs(self.memory, self.after)
            response.update(native_compile_verified=True, errors=0)
        elif op == "project-save":
            self.assertIn("compile", self.events)
            shutil.copyfile(self.saved, self.project)
            response.update(status="project_saved", project_saved=True, device_module_saved=True,
                            ids_reindexed=False, channel_obj_ids_verified=True, reindexed_variable_count=0,
                            data_module_saved=True, device_dirty_after=False, data_dirty_after=False,
                            root_dirty_after=False)
        else:
            self.fail(f"unexpected editor command {op}")
        return dict(response, **identity)
