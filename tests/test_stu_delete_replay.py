"""Timed SQLite + live Jet worker replay. Only the editor RPCs are simulated."""
from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from time import perf_counter_ns
import unittest
from unittest.mock import patch

from engine.adapters.hmi import auto_route, stu_daemon, stu_delete, stu_delete_capability as caps
from engine.adapters.hmi.mcgs_stu import StuBridge
from engine.adapters.hmi.mcgs_stu_bridge import _sha
from engine.adapters.hmi.mcgs_stu_cleanup import McgsStuCleanupBridge
from engine.adapters.hmi.stu_lifecycle import _identities
from engine.core import orchestrator
from engine.core.diff_engine import build_plan
from engine.core.registry_db import RegistryDB
from engine.core.rollback import create_backup
from engine.core.sync_trace import scan_trace
from engine.core.unified import _observed
from engine.ir.models import BindingConfig
from tests.test_stu_delete_proof import delete_receipt
from tests.external_samples import native_enabled, sample
from tests.stu_samples import four_point_sample
from tests.stu_v2_image import make_reindexed_copy


_CACHE = sample("STU_CACHE")


@unittest.skipUnless(native_enabled() and (_CACHE / "tia_tags_manifest.json").is_file()
                     and (_CACHE / "symbols.aglink").is_file(), "需要显式提供测试工程的 S7Plus 缓存")
class DeleteReplay(unittest.TestCase):
    def queue(self, argv, *, cwd, env, timeout):
        # Intercept only at the worker boundary, after the real CLI argv,
        # request ID and UTF-8 spec have been produced. No editor discovery.
        self.assertEqual(argv[7:10], ["native-engineering", "--family", "stu"])
        self.assertEqual(argv[10], "--connection")
        self.assertEqual(argv[13:15], ["--project", str(self.project)])
        self.assertEqual(argv[-2:], ["--id", Path(cwd).name])
        op = argv[12]
        spec = None
        if "--spec" in argv:
            path = Path(argv[argv.index("--spec") + 1])
            self.assertEqual(path, Path(cwd) / "spec.json")
            spec = json.loads(path.read_bytes())
        if op == "data-reference-inspect":
            op = "data-reference-read"
        result = self.rpc(op, spec=spec)
        result["request_id"] = Path(cwd).name
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(result, ensure_ascii=False), stderr="")

    def rpc(self, op, **kw):
        self.events.append(op)
        self.assertNotIn(op, (StuBridge.CLOSE, StuBridge.OPEN))
        result = dict(op=op, ok=True, read_only=True, write_attempted=False, engine_family="McgsStu",
                      project_path=str(self.project), application_project_path=str(self.project),
                      actual_project=str(self.project), expected_project=str(self.project),
                      process_id=214, thread_id=11, creation_filetime=172300000,
                      engine_sha256=caps.ENGINE_SHA256, engineering_delivery_scope_sha256="e"*64,
                      bridge_bootstrap_scope_sha256="b"*64)
        if op == "capabilities":
            result.update(features={k: {"state": "located"} for k in caps._OPS}, native_write=list(caps._OPS))
        elif op == StuBridge.STATE:
            result.update(lifecycle_state="open", verified_same_project=True, roots_agree=True,
                          current_root_present=True, canonical_root_present=True, root_modified=False,
                          open_in_progress=False, project_file_available=True, project_sha256=_sha(self.project))
        elif op == "data-reference-read":
            result.update(op="data-reference-inspect", record=kw["spec"], registered_incoming_edges=[],
                          before_reference=dict(status=0, target_linker=self.victim.hmi_var_name,
                                                first_reference_linker=""))
        elif op == "data-catalog":
            rows = [dict(index=i, native_id=v.var_id, name=v.var_name, native_type=v.mcgs_kind, comment=v.comment)
                    for i, v in enumerate(self.memory.variables)]
            result.update(records=rows, offset=0, data_count=len(rows), data_module_dirty=0, next_offset=None)
        elif op == "device-catalog":
            rows = [dict(ch_index=i, vector_index=i, tag_name=c.hmi_channel_path, var_name=c.hmi_var_name,
                         var_type=c.mcgs_kind, rw_dir=c.rw_dir) for i, c in enumerate(self.memory.channels)]
            device = dict(name="设备0", ui_path="Siemens_S7plus_1200_1500_Tag.ui", is_tag_device=True,
                          channels=rows, channel_count=len(rows), bound_channel_count=len(rows), modified=False)
            result.update(devices=[device], device_count=1, total_device_count=1, device_doc_dirty=0)
        elif op == "data-delete-batch":
            variables = [dict(name=self.victim.hmi_var_name, native_id=self.victim.hmi_var_id)]
            self.assertEqual(kw["spec"], dict(variables=variables, delete_bound_channels=True,
                                             force_referenced=False, save=False))
            inventory = (_identities(self.memory.channels),
                         {v.var_id: (v.var_name, v.mcgs_kind, v.comment) for v in self.memory.variables}, [])
            result.update(delete_receipt(variables, _identities([self.victim]), "设备0", inventory=inventory))
            self.memory = self.after
        elif op == "compile":
            self.assertIs(self.memory, self.after)
            self.assertEqual(_sha(self.project), self.original)
            result.update(native_compile_verified=True, errors=0)
        elif op == "project-save":
            self.assertIn("compile", self.events)
            self.assertEqual(kw["spec"], dict(save_device=True, save_data=True, force=False))
            shutil.copyfile(self.saved, self.project)
            old = {v.var_name:v.var_id for v in self.memory.variables}
            self.memory = self.compacted
            count = sum(old[v.var_name] != v.var_id for v in self.memory.variables)
            result.update(status="project_saved", project_saved=True, device_module_saved=True,
                          ids_reindexed=True, channel_obj_ids_verified=True, reindexed_variable_count=count,
                          post_save_compile_ran=True, post_save_compile_verified=True, post_save_compile_errors=0,
                          data_module_saved=True, device_dirty_after=False, data_dirty_after=False,
                          root_dirty_after=False)
        else:
            self.fail(op)
        return result

    @unittest.skipUnless(four_point_sample().is_file(), "需要四点 Stu 隔离样本")
    def test_real_offline_after_image_and_mapped_online_delete(self):
        self.replay(four_point_sample(), ".Static_4")

    @unittest.skipUnless(sample("STU_INDEX_PROJECT").is_file(), "需要重排变量编号的 Stu 隔离样本")
    def test_middle_id_reindexed_and_next_scan_empty(self):
        self.replay(sample("STU_INDEX_PROJECT"), ".Static_7.Static_2")

    def replay(self, source, suffix):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="delete-replay-"))).resolve()
        self.original = _sha(source)
        self.addCleanup(lambda: self.assertEqual(_sha(source), self.original))
        self.project = Path(shutil.copyfile(source, root / "before.MCS"))
        side = Path(shutil.copyfile(self.project, root / "before.MCS.bak"))
        self.saved = Path(shutil.copyfile(self.project, root / "after.MCS"))
        offline = BindingConfig(hmi_mode="offline_mcs", hmi_project_path=str(self.saved), plc_cpu="G2_PLC_1")
        reader = McgsStuCleanupBridge(work_root=root / "jet", warm_read=True)
        self.addCleanup(stu_daemon.close_stu)
        worker = stu_daemon.warm_stu()
        before = reader.read_offline(offline)
        self.victim, = [c for c in before.channels if c.hmi_channel_path.endswith(suffix)]
        variable, = [v for v in before.variables if v.var_id == self.victim.hmi_var_id]
        before = reader.read_offline(offline, reference_names=[variable.var_name])
        proof = reader.delete_channel_and_variable(offline, self.victim, variable, reference_map=before.reference_map,
            expected_sha256=self.original, dry_run=False, backup=create_backup(self.saved, root / "snapshots"))
        self.assertTrue(proof["published"] and proof["independent_readback"] and proof["zero_dangling_channels"])
        self.assertEqual(proof["project_sha256"], _sha(self.saved))
        self.after = reader.read_offline(offline)
        self.assertEqual(self.after.receipt["table_count"], before.receipt["table_count"])
        self.assertEqual(self.after.variables, [v for v in before.variables if v != variable])
        self.assertEqual(self.after.channels, [c for c in before.channels if c != self.victim])
        self.saved = root / "compiled.MCS"
        self.compacted = make_reindexed_copy(self.project, self.saved, {variable.var_id})
        self.assertTrue(self.compacted.receipt["channel_obj_ids_verified"])
        self.memory = before
        self.events = []
        connection = root / "connection.json"
        connection.write_text(json.dumps(dict(status="connected", family="stu", phase="ready",
            reused_connection=True, project_written=False, queue_liveness={"verified": True}, scope_sha256="e"*64,
            target=dict(editor=str(root / "McgsSetStu.exe"), pid=214, ui_thread=11, creation_filetime=172300000),
            active_engine=dict(bootstrap_scope_sha256="b"*64, engine_scope_sha256="e"*64,
                               sha256=caps.ENGINE_SHA256))), encoding="utf-8")
        # Freeze an existing same-project export. Deletion uses only its identity pins.
        manifest = _CACHE / "tia_tags_manifest.json"
        options = dict(connection=str(connection),
                       tia_tags_manifest=shutil.copyfile(manifest, root / manifest.name),
                       aglink_cache=shutil.copyfile(manifest.parent / "symbols.aglink", root / "symbols.aglink"))
        db = RegistryDB(root / "ledger.sqlite")
        self.addCleanup(db.close)
        engine = orchestrator.Orchestrator(db)
        self.addCleanup(engine.close)
        b = db.save_binding(replace(offline, hmi_project_path=str(self.project), hmi_mode="online_stu",
                                    hmi_options={k: str(v) for k, v in options.items()}))
        baseline = [_observed(b, ch) for ch in before.channels]
        survivors = [t for t in baseline if t.hmi_var_id != variable.var_id]
        db.save_mappings(b.binding_id, baseline)
        plan = build_plan(baseline, survivors, [replace(c, references=[]) for c in before.channels], binding=b)
        plan = replace(plan, execution_mode="online_stu", hmi_mode="online_stu", real_write_supported=True,
                       binding_id=b.binding_id)
        self.assertEqual(plan.summary["by_action"], {"DELETE": 1})
        db.begin_run(b, plan.run_id, "watch")
        db.save_plan(plan, "scanned", self.original, raw_root=str(root), resolved_cpu=b.plc_cpu,
                     context={"plan_safety_version": db.PLAN_SAFETY_VERSION,
                              "partial_export": False, "preview_only": False,
                              "source_pin": orchestrator._source_evidence(b)})
        def inspect(work, command, *args):
            self.assertEqual(command, "native-engineering")
            self.assertIn("inspect", args)
            return dict(ok=True, op="inspect", read_only=True, request_id=args[-1],
                        engine_family="McgsStu", process_id=214, creation_filetime=172300000,
                        project_path=str(self.project), application_project_path=str(self.project))
        self.enterContext(patch.object(auto_route, "_stu_processes", return_value={214: 172300000}))
        self.enterContext(patch.object(orchestrator, "_stu_processes", return_value={}))
        self.enterContext(patch.object(auto_route, "_ps", side_effect=inspect))
        self.enterContext(patch.dict(auto_route._RECENT, clear=True))
        self.enterContext(patch.dict(caps._CAPS, clear=True))
        self.enterContext(patch.object(caps, "_release", return_value=(root / "fixture.py", root)))
        self.enterContext(patch.object(caps, "_prepare", side_effect=AssertionError("禁止接入真实编辑器")))
        self.enterContext(patch.object(stu_daemon, "run_stu", side_effect=self.queue))
        row = dict(snapshot_sha256=self.original)
        stu_delete.connect(b, row, engine.root)
        self.assertEqual(self.events, ["capabilities"])
        self.events.clear()
        with scan_trace(db) as trace:
            trace.run_id = plan.run_id
            engine._verify(b, self.original)
            with patch.object(subprocess, "Popen", side_effect=AssertionError("删除热路径禁止启动子进程")):
                start = perf_counter_ns()
                applied = engine.apply(b.binding_id, plan.run_id, automatic=True)
                elapsed = round((perf_counter_ns() - start) / 1e6, 3)
        self.assertEqual(worker, stu_daemon.warm_stu())
        self.assertEqual(applied["applied_count"], 1)
        self.assertEqual(applied["status"], "applied")
        result = applied["receipt"]
        self.assertTrue(result["native_compile_verified"] and result["zero_dangling_channels"])
        self.assertFalse(result["project_closed"] or result["project_reopened"])
        self.assertEqual(result["table_count"], self.after.receipt["table_count"])
        self.assertEqual(_sha(self.project), _sha(self.saved))
        self.assertEqual([x for x in self.events if x in {"capabilities", "data-delete-batch", "compile", "project-save"}],
                         ["data-delete-batch", "compile", "project-save"])
        run = db.get_run(b.binding_id, plan.run_id)
        self.assertEqual(run["status"], "applied")
        self.assertEqual(run["applied_ids"], {plan.items[0].item_id})
        timings = run["receipt"]["timings_ms"]
        for k in ("delete_ms", "compile_ms", "save_ms", "readback_ms"):
            self.assertEqual(timings[k], result["timings_ms"][k])
        self.assertGreater(timings["backup_ms"], 0)
        ledger = db.list_mappings(b.binding_id)
        self.assertTrue(result["ids_reindexed"] and result["post_save_compile_verified"])
        self.assertTrue(result["channel_obj_ids_verified"])
        actual = {c.hmi_channel_path:c.hmi_var_id for c in self.compacted.channels}
        self.assertCountEqual(ledger, [replace(t,hmi_var_id=actual[t.hmi_channel_path]) for t in survivors])
        self.assertFalse(build_plan(ledger, survivors, self.compacted.channels, binding=b).items)
        if suffix == ".Static_7.Static_2":
            self.assertEqual(variable.var_id, 12)
            self.assertEqual([actual["PLC.Blocks.数据块_1.Static_8." + leaf] for leaf in
                              ("int","bool","real")], [12,13,14])
            self.assertEqual(result["reindexed_variable_count"], 3)
            self.assertEqual(result["refreshed_mapping_count"], 3)
        self.assertEqual(len(db.list_backups(b.binding_id)), 1)
        engine.rollback(b.binding_id, applied["backup_id"])
        self.assertEqual((_sha(self.project), _sha(side)), (self.original, self.original))
        self.assertCountEqual(db.list_mappings(b.binding_id), baseline)
        phases = {k: timings[k] for k in ("capabilities_ms", "delete_check_ms", "backup_ms", "delete_ms",
                                            "compile_ms", "save_ms", "readback_ms")}
        print("StuDeleteReplay", json.dumps(dict(total_ms=elapsed, **phases,
            remaining_ms=round(elapsed - sum(phases.values()), 3), worker=worker,
            channels=[len(before.channels), len(self.after.channels)],
            variables=[len(before.variables), len(self.after.variables)],
            rollback_sha256=self.original, simulated_editor=True), ensure_ascii=False), flush=True)
