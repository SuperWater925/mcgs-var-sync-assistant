"""Replay a pinned, read-only mixed scan. Never contacts a live editor.

The normal tests generate their own edges. For the detached two-save replay,
provide STU_BATCH_DIR containing an isolated ledger, projects and evidence.
The Jet images are real ACE outputs. Only the editor/compile RPCs are simulated.
"""
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engine.adapters.hmi import auto_route, mcgs_stu_bridge as s7, s7_cache
from engine.adapters.hmi import stu_delete_capability as caps
from engine.adapters.hmi.mcgs_stu import StuBridge, StuPlanConflict
from engine.adapters.hmi.mcgs_stu_cleanup import McgsStuCleanupBridge
from engine.adapters.hmi.stu_lifecycle import _identities
from engine.core import orchestrator
from engine.core.registry_db import RegistryDB
from engine.core.rollback import create_backup
from engine.ir.models import BindingConfig, CanonicalTagIR, HmiChannelSnapshot, SyncPlan
from tests.stu_v2_image import make_reindexed_copy
from tests.test_stu_delete_proof import delete_receipt
from tests.external_samples import native_enabled, sample


def _json(path):
    return json.loads(path.read_bytes())


def replay(ledger, run_id, evidence_dir, cache_dir):
    case = MixedFieldTests()
    try:
        return case.field(Path(ledger), run_id, Path(evidence_dir), Path(cache_dir))
    finally:
        case.doCleanups()


class MixedFieldTests(unittest.TestCase):
    @unittest.skipUnless(native_enabled() and sample("STU_BATCH_DIR").is_dir()
                         and os.getenv("PLCMCGSSYNC_TEST_STU_BATCH_RUN"),
                         "需要隔离批次 STU_BATCH_DIR 和 STU_BATCH_RUN")
    def test_isolated_mixed_selection(self):
        root = sample("STU_BATCH_DIR")
        self.field(root / "registry.sqlite3", os.environ["PLCMCGSSYNC_TEST_STU_BATCH_RUN"],
                   root / "receipts", root / "cache")

    def test_approved_projection_requires_all_nine_identities(self):
        rows = [HmiChannelSnapshot(hmi_channel_path=f"PLC.Blocks.DB[{i}].int",
                                   hmi_var_name=f"设备0_DB_{i}__int", hmi_var_id=i, mcgs_kind=1, rw_dir=2)
                for i in range(7, 16)]
        edges = _identities(rows)
        report = dict(status="plan_conflicts", naming_conflicts=[dict(tag=p, var_name=n, reason="new_tree_would_orphan_channel")
                                        for p, n, *_ in edges], unsupported_types=[])
        report.update(root_aliases={"G2_PLC_1": "PLC"}, operation_phase="build_channel_plan",
                      persisted_project_key="G2_PLC_1", live_project_key="G2_PLC_1", apply_available=False,
                      replacement_apply_available=True, publish_disposition="prepared", publish_detached_released=True)
        s7._check_retiring_conflicts(report, s7._approved_edges(rows, edges), "G2_PLC_1")
        with self.assertRaisesRegex(ValueError, "工程键"):
            s7._check_retiring_conflicts(report, s7._approved_edges(rows, edges), "Other")
        for i in range(9):
            less = edges[:i] + edges[i + 1:]
            for selected in (less, less + [(*edges[i][:2], 999, 1, 2)]):
                with self.subTest(skipped=i), self.assertRaises(StuPlanConflict) as caught:
                    s7._check_retiring_conflicts(report, s7._approved_edges(rows, selected), "G2_PLC_1")
                self.assertIn(rows[i].hmi_channel_path, str(caught.exception))
                self.assertNotIn("new_tree_would_orphan_channel", str(caught.exception))
        self.assertEqual(len(report["naming_conflicts"]), 9)

    def field(self, ledger, run_id, evidence, cache):
        root = self.root = Path(self.enterContext(TemporaryDirectory(prefix="stu-mixed-"))).resolve()
        self.evidence = evidence
        with closing(sqlite3.connect(ledger.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            run = conn.execute("SELECT * FROM sync_runs WHERE run_id=?", (run_id,)).fetchone()
            bid = run["binding_id"]
            config = conn.execute("SELECT * FROM project_bindings WHERE binding_id=?", (bid,)).fetchone()
            baseline = [CanonicalTagIR.from_json(r[0]) for r in conn.execute(
                "SELECT tag_json FROM tag_mappings WHERE binding_id=?", (bid,))]
            archive = conn.execute("SELECT * FROM backups WHERE binding_id=? AND created_at<? "
                                   "ORDER BY rowid DESC LIMIT 1", (bid, run["started_at"])).fetchone()
            prior = conn.execute("SELECT * FROM sync_runs WHERE backup_id=? AND binding_id=?",
                                 (archive["backup_id"], bid)).fetchone()
            self.assertEqual((prior["status"], archive["execution_mode"]), ("failed", "archived"))
            self.prior_plan = SyncPlan.from_json(prior["plan_json"])
            self.prior_sha = prior["snapshot_sha256"]
            self.archived = dict(archive)
        original = SyncPlan.from_json(run["plan_json"])
        self.assertEqual(original.summary["by_action"], {"DELETE": 8, "CONFLICT_HMI_DRIFT": 1, "ADD": 16})
        self.assertEqual(len(baseline), 11)
        self.pin = json.loads(run["scan_context_json"])["source_pin"]
        # Never follow absolute paths from a historical production registry.
        self.source = ledger.parent / "snapshot.MCS"
        self.sha = run["snapshot_sha256"]
        self.assertEqual(s7._sha(self.source), self.sha)
        self.addCleanup(lambda: self.assertEqual(s7._sha(self.source), self.sha))
        self.project = Path(shutil.copyfile(self.source, root / "working.MCS"))
        side = Path(str(self.project) + ".bak")
        shutil.copyfile(self.project, side)
        options = {"device_row": "1"}
        for name, key in (("tia_tags_manifest.json", "tia_tags_manifest"), ("symbols.aglink", "aglink_cache"),
                          ("*/native_paths.json", "native_paths_file")):
            source, = [p for p in cache.glob(name) if s7._sha(p) == self.pin[key]]
            options[key] = str(shutil.copyfile(source, root / source.name))
        options["native_paths"] = _json(root / "native_paths.json")["paths"]
        self.raw = Path(shutil.copytree(ledger.parent / "raw", root / "raw"))
        manifest = _json(root / "tia_tags_manifest.json")
        plc, = (ledger.parent / "plc").glob("*.ap[0-9][0-9]")
        hashes = manifest["provenance"]["snapshot_files_sha256"]
        self.assertEqual(s7_cache._fingerprints(plc), hashes)
        self.addCleanup(lambda: self.assertEqual(s7_cache._fingerprints(plc), hashes))
        # Only rebase the path in the isolated capture. Keep the captured XML,
        # PLC bytes, AGLink bytes and 04 selectors identical.
        detached = root / "plc" / plc.name
        (detached.parent / "System").mkdir(parents=True)
        for relative in (plc.name, "System/PEData.idx", "System/PEData.plf"):
            shutil.copyfile(plc.parent / relative, detached.parent / relative)
        self.assertEqual(s7_cache._fingerprints(detached), hashes)
        index = self.raw / "collector_receipt.json"
        capture = _json(index)
        self.assertEqual(s7_cache.scan_manifest(self.raw, capture)["manifest_sha256"],
                         manifest["provenance"]["scan_manifest_sha256"])
        for key in ("project", "project_before", "project_after"):
            capture[key]["path"] = str(detached)
        capture["raw_root"] = str(self.raw)
        index.write_text(json.dumps(capture), encoding="utf-8")
        revised = s7_cache._attest(s7_cache.scan_manifest(self.raw, capture), hashes, root / "symbols.aglink",
                                   manifest["provenance"]["aglink_mode"])
        self.assertEqual(revised["tags"], manifest["tags"])
        s7_cache._skill()[1].write_manifest(root / "fixture_manifest.json", revised)
        options["tia_tags_manifest"] = str(root / "fixture_manifest.json")
        offline = BindingConfig(binding_id=bid, plc_project_path=str(detached), plc_cpu=run["resolved_cpu"], hmi_mode="offline_mcs",
                                hmi_device=config["hmi_device"], hmi_project_path=str(self.project),
                                hmi_driver=config["hmi_driver"], s7plus_direction_policy="native", hmi_options=options)
        reader = McgsStuCleanupBridge(work_root=root / "jet", warm_read=True)
        self.before = reader.read_offline(offline, require_compiled_ids=True)
        self.old_plan = _json(evidence / "04_device_s7plus_plan.json")
        self.assertEqual(self.old_plan["cache_sha256"], self.pin["aglink_cache"])
        self.assertEqual(self.old_plan["write_attempted"], False)
        self.assertEqual(len(self.old_plan["naming_conflicts"]), 9)
        self.assertEqual({(p, n) for p, n, *_ in _identities(self.before.channels)},
                         {(c["tag_name"], c["var_name"]) for c in
                          _json(evidence / "02_device_catalog_before.json")["devices"][0]["channels"]})
        self.assertEqual([(v.var_id, v.var_name, v.mcgs_kind, v.comment) for v in self.before.variables],
                         [(v["native_id"], v["name"], v["native_type"], v["comment"]) for v in
                          _json(evidence / "03_data_catalog_before_000000.json")["records"]])
        removals = {i.old_tag.hmi_var_id for i in original.items if i.old_tag}
        self.assertEqual(removals, set(range(7, 16)))
        self.middle = root / "after_delete.MCS"
        self.deleted = make_reindexed_copy(self.project, self.middle, removals)
        self.final = Path(shutil.copyfile(self.middle, root / "after_import.MCS"))
        additions = [i for i in original.items if i.action == "ADD"]
        target = replace(offline, hmi_project_path=str(self.final))
        result = s7.execute_real(target, additions, dry_run=False, raw_root=self.raw,
                                 expected_sha256=s7._sha(self.middle), backup=create_backup(self.final, root / "seed"))
        self.assertTrue(result.receipt["independent_readback"])
        # Native offline selection creates uncompiled channel slots. Model
        # only F4's name-to-ID backfill, then demand an independent Jet read.
        added = reader.read_offline(target)
        self.assertEqual(added.receipt["table_count"], result.receipt["table_count"])
        compiled = root / "after_compile.MCS"
        self.loaded = make_reindexed_copy(self.final, compiled, set())
        self.assertEqual(added.variables, self.loaded.variables)
        self.final = compiled
        self.images = []
        for image, counts in zip((self.before, self.deleted, self.loaded), ((11, 16), (2, 7), (18, 23)), strict=True):
            info = image.receipt
            self.assertTrue(info["channel_obj_ids_verified"] and info["zero_dangling_channels"])
            self.assertEqual((len(image.channels), len(image.variables), info["table_count"]),
                             (*counts, added.receipt["table_count"]))
            self.images.append(dict(channels=counts[0], variables=counts[1], sha256=info["project_sha256"]))
        return self.submit(offline, baseline, original, side, ledger.parent)

    def submit(self, offline, baseline, original, side, images):
        connection = self.root / "connection.json"
        connection.write_text(json.dumps(dict(status="connected", family="stu", phase="ready",
            reused_connection=True, project_written=False, queue_liveness={"verified": True}, scope_sha256="e"*64,
            target=dict(editor=str(self.root / "McgsSetStu.exe"), pid=214, ui_thread=11, creation_filetime=172300000),
            active_engine=dict(bootstrap_scope_sha256="b"*64, engine_scope_sha256="e"*64,
                               sha256=caps.ENGINE_SHA256))), encoding="utf-8")
        db = RegistryDB(self.root / "fixture.sqlite3")
        self.addCleanup(db.close)
        engine = orchestrator.Orchestrator(db)
        self.addCleanup(engine.close)
        binding = db.save_binding(replace(offline, hmi_mode="online_stu",
                                    hmi_options=dict(offline.hmi_options, connection=str(connection))))
        self.memory, self.events = self.before, []
        self.enterContext(patch.object(engine, "_route", side_effect=lambda b: b))
        self.enterContext(patch.object(auto_route, "_stu_processes", return_value={214: 172300000}))
        self.enterContext(patch.object(orchestrator, "_stu_processes", return_value={}))
        self.enterContext(patch.dict(caps._CAPS, clear=True))
        self.enterContext(patch.object(caps, "_release", return_value=(self.root / "fixture.py", self.root)))
        self.enterContext(patch.object(caps, "_prepare", side_effect=AssertionError("禁止连接任何工程")))
        self.enterContext(patch.object(StuBridge, "_run", lambda b, op, **kw: self.rpc(b, op, **kw)))
        bid = binding.binding_id
        # Rebase the failed write's backup onto the private path. Retain the
        # exact old mapping, comment plan, and both captured preimage digests.
        db.save_mappings(bid, baseline)
        old = self.prior_plan
        db.begin_run(binding, old.run_id, "watch")
        db.save_plan(old, "planned", self.prior_sha)
        db.fail_run(bid, old.run_id, "保存后文件变化，禁止重放")
        shutil.copyfile(images / "original.MCS", self.project)
        shutil.copyfile(images / "original.MCS.bak", side)
        archive = create_backup(self.project, self.root / "history")
        self.assertEqual(archive["source_sha256"], self.prior_sha)
        self.assertEqual(archive["bak_sha256"], self.archived["bak_sha256"])
        db.archive_unconfirmed(bid, old.run_id, archive, baseline, self.archived["connection_sha256"])
        shutil.copyfile(self.source, self.project)
        shutil.copyfile(self.source, side)
        self.assertEqual(s7._sha(self.project), self.sha)
        scan = engine.scan(bid, raw_root=self.raw)
        run = scan["run_id"]
        current = db.get_run(bid, run)
        plan = current["plan"]
        self.assertEqual(plan.summary["by_action"], {"DELETE": 9, "ADD": 16})
        recovered = next(t for t in db.list_mappings(bid) if t.hmi_var_id == 13)
        self.assertEqual((recovered.hmi_var_id, recovered.comment), (13, "测试注释_温度设定"))
        amended = db.list_mappings(bid)
        self.assertEqual(plan.summary["auto_apply_count"], 25)
        self.assertCountEqual([(i.canonical_key, i.hmi_var_name) for i in original.items],
                              [(i.canonical_key, i.hmi_var_name) for i in plan.items])
        partial = [i.item_id for i in plan.items if i.hmi_var_id != 13]
        self.assertEqual(len(partial), 24)
        with self.assertRaisesRegex((RuntimeError, ValueError), r"Static_2\[1\]\.int") as caught:
            engine.apply(bid, run, item_ids=partial)
        self.assertNotIn("new_tree_would_orphan_channel", str(caught.exception))
        self.assertFalse(db.list_backups(bid))
        self.assertNotIn("data-delete-batch", self.events)
        self.assertEqual(s7._sha(self.project), self.sha)
        result = engine.apply(bid, run, automatic=True)
        self.assertEqual(result["applied_count"], 25)
        proof = result["receipt"]
        self.assertTrue(proof["zero_dangling_channels"] and proof["channel_obj_ids_verified"])
        self.assertFalse(proof["project_closed"] or proof["project_reopened"])
        self.assertEqual(self.events.count("data-delete-batch"), 1)
        self.assertEqual(self.events.count("project-save"), 2)
        self.assertEqual(s7._sha(self.project), s7._sha(self.final))
        self.assertEqual(len(db.list_mappings(bid)), 18)
        rescan = engine.scan(bid, raw_root=self.raw)
        self.assertEqual(rescan["plan"]["items"], [])
        self.assertEqual(len(db.list_backups(bid)), 1)
        engine.rollback(bid, result["backup_id"])
        self.assertEqual((s7._sha(self.project), s7._sha(side)), (self.sha, self.sha))
        self.assertCountEqual(db.list_mappings(bid), amended)
        return dict(images=self.images, simulated_native=True, partial=str(caught.exception),
                    applied=result["applied_count"], rescan=0, rollback=s7._sha(self.project))

    def rpc(self, bridge, operation, **options):
        self.events.append(operation)
        self.assertEqual(Path(bridge.project), self.project)
        if operation == StuBridge.SYNC:
            return self.sync(bridge, options["tags"], options["dry_run"])
        op = "data-reference-inspect" if operation == "data-reference-read" else operation
        response = dict(ok=True, read_only=True, write_attempted=False, op=op, **self.identity())
        if op == StuBridge.STATE:
            response.update(lifecycle_state="open", verified_same_project=True, roots_agree=True,
                            current_root_present=True, canonical_root_present=True, root_modified=False,
                            open_in_progress=False, project_file_available=True, project_sha256=s7._sha(self.project))
        elif op == "capabilities":
            response.update(features={k: {"state": "located"} for k in caps._OPS}, native_write=list(caps._OPS))
        elif op == "data-reference-inspect":
            record = options["spec"]
            response.update(record=record, registered_incoming_edges=[],
                            before_reference=dict(status=0, target_linker=record["name"], first_reference_linker=""))
        elif op == "device-catalog":
            device = _json(self.evidence / "02_device_catalog_before.json")["devices"][0]
            rows = {row["tag_name"]: row for row in device["channels"]}
            types = {row["tag"]: row["data_type"] for row in self.old_plan["channels"]}
            channels = [dict(rows.get(c.hmi_channel_path, {}), vector_index=i, ch_index=i, tag_name=c.hmi_channel_path,
                        var_name=c.hmi_var_name, var_type=c.mcgs_kind, rw_dir=c.rw_dir,
                        data_type=types[c.hmi_channel_path] if c.hmi_channel_path in types
                        else rows[c.hmi_channel_path]["data_type"]) for i, c in enumerate(self.memory.channels)]
            device.update(channels=channels, channel_count=len(channels), bound_channel_count=len(channels))
            response.update(devices=[device], device_doc_dirty=0, device_count=1, total_device_count=1)
        elif op == "data-catalog":
            records = [dict(index=i, name=v.var_name, native_type=v.mcgs_kind, native_id=v.var_id,
                            comment=v.comment, unit="", initial_text="0") for i, v in enumerate(self.memory.variables)]
            response.update(records=records, offset=0, next_offset=None, data_count=len(records), data_module_dirty=0)
        elif op == "data-delete-batch":
            self.assertIs(self.memory, self.before)
            variables = options["spec"]["variables"]
            self.assertEqual({x["native_id"] for x in variables}, set(range(7, 16)))
            inventory = (_identities(self.before.channels),
                         {v.var_id: (v.var_name, v.mcgs_kind, v.comment) for v in self.before.variables}, [])
            response.update(delete_receipt(variables, inventory[0][2:], bridge.device, inventory=inventory))
            self.memory = self.deleted
        elif op == "compile":
            response.update(native_compile_verified=True, errors=0)
        elif op == "project-save":
            self.assertEqual(self.events.count("compile"), self.events.count("project-save"))
            source = self.middle if self.memory is self.deleted else self.final
            shutil.copyfile(self.project, Path(str(self.project) + ".bak"))
            shutil.copyfile(source, self.project)
            response.update(status="project_saved", project_saved=True, device_module_saved=True,
                            ids_reindexed=False, channel_obj_ids_verified=True, reindexed_variable_count=0,
                            data_module_saved=True, device_dirty_after=False, data_dirty_after=False,
                            root_dirty_after=False)
        else:
            self.fail(f"unexpected editor command {op}")
        return response

    def identity(self):
        return dict(engine_family="McgsStu", project_path=str(self.project), application_project_path=str(self.project),
                    actual_project=str(self.project), expected_project=str(self.project), process_id=214,
                    thread_id=11, creation_filetime=172300000, engine_sha256=caps.ENGINE_SHA256,
                    engineering_delivery_scope_sha256="e"*64, bridge_bootstrap_scope_sha256="b"*64)

    def sync(self, bridge, tags, dry_run):
        self.assertCountEqual(tags, _json(self.evidence / "tags.json"))
        if self.memory is self.before:
            # Rebase only the project/session and receipt filenames. Let
            # production code parse the exact native conflict rows and counts.
            self.assertTrue(dry_run)
            folder = self.root / f"plan-{len(self.events)}"
            folder.mkdir()
            report = _json(self.evidence / "online_sync_report.json")
            report["project"] = str(self.project)
            for key, summary in report["stages"].items():
                if key[:2].isdigit():
                    payload = _json(self.evidence / (key + ".json"))
                    payload.update(self.identity())
                    output = folder / (key + ".json")
                    output.write_text(json.dumps(payload), encoding="utf-8")
                    summary["receipt"] = str(output)
            for filename in ("stdout.json", "online_sync_report.json"):
                (folder / filename).write_text(json.dumps(report), encoding="utf-8")
            conflict = bridge._readonly_plan_error(folder, dry_run)
            self.assertIsInstance(conflict, StuPlanConflict)
            self.assertEqual(conflict.plan["naming_conflicts"], self.old_plan["naming_conflicts"])
            raise conflict
        self.assertIs(self.memory, self.deleted)
        self.assertEqual(s7._sha(self.project), s7._sha(self.middle))
        plan = dict(self.old_plan, **self.identity(), status="planned", operation_phase="complete",
                    channels_before_count=2, existing_channels_preserved=2, live_project_key="G2_PLC_1",
                    apply_available=True, apply_unavailable_reason="", naming_conflicts=[])
        stages = {"04_device_s7plus_plan": plan}
        result = dict(ok=True, dry_run=dry_run, device=bridge.device, driver=bridge.DRIVER, errors=[],
                      project=str(self.project), stages=stages)
        if not dry_run:
            self.memory = self.loaded
            stages["05_device_s7plus_import"] = dict(plan, op="device-s7plus-import", status="imported_unsaved",
                saved=False, read_only=False, write_attempted=True, tree_published=True, bindings_verified=True,
                channels_added=16, variables_created=16)
            stages["06_compile"] = self.rpc(bridge, "compile")
            stages["07_project_save"] = self.rpc(bridge, "project-save")
            stages["before_save_readback_verify"] = stages["readback_verify"] = {"readback_ok": True}
            result["verified_variable_ids"] = {v.var_name: v.var_id for v in self.loaded.variables}
        return result
