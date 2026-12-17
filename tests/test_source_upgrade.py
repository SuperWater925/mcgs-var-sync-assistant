from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engine.core.orchestrator import Orchestrator
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig, HmiChannelSnapshot
from tests.fake_hmi import install_fakes


def program_xml(declarations=1, instances=("Task_A",)):
    declaration = """<pou name="Program_A" pouType="program"><interface><localVars>
    <variable name="Run"><type><BOOL/></type><attribute name="symbol" value="readwrite"/></variable>
    </localVars></interface></pou>"""
    calls = "".join(f'<pouInstance name="{i}" typeName="Program_A"/>' for i in instances)
    return f"""<project xmlns="http://www.plcopen.org/xml/tc6_0201">
    <contentHeader name="Line" deviceName="CPU_A"/>
    <types><pous>{declaration * declarations}</pous></types>
    <instances><configurations><configuration name="CPU_A"><resource name="Main">
    <globalVars name="G"><variable name="Speed"><type><INT/></type>
    <attribute name="symbol" value="readonly"/></variable></globalVars>
    <task>{calls}</task></resource></configuration></configurations></instances></project>"""


MISSING_TYPE = """<project><contentHeader name="Line" appName="Run" deviceName="CPU-A"/>
<instances><configurations><configuration><resource><globalVars name="Cell">
<variable name="Pressure"><type><INT/></type><attribute name="NetAccess" value="0"/></variable>
<variable name="Missing"><type><derived name="Uninstalled"/></type>
<attribute name="symbol" value="public"/></variable></globalVars></resource></configuration>
</configurations></instances></project>"""


def binding(root, engine, text):
    source = root / "input.xml"
    source.write_text(text, encoding="utf-8")
    return engine.save_binding(BindingConfig(
        name="Upgrade", plc_platform="inovance_ifa", plc_project_path=str(source), plc_filter={"raw_root": str(source)},
        plc_cpu="CPU-A" if text == MISSING_TYPE else "CPU_A", hmi_device="Device",
        hmi_mode="offline_mcs", hmi_driver="inovance_freetag", hmi_project_path=str(root / "test.MCS")))


def channel(tag):
    return HmiChannelSnapshot(canonical_key=tag.canonical_key, symbolic_path=tag.symbolic_path,
                              hmi_channel_path=tag.hmi_channel_path, hmi_var_name=tag.hmi_var_name,
                              hmi_var_id=tag.hmi_var_id, alias_locked=tag.alias_locked,
                              mcgs_kind=tag.mcgs_kind, canonical_type=tag.canonical_type,
                              rw_dir=2 if tag.access == "RW" else 0, references=[])


def store_history(engine, b, tags, *, tracked=True):
    saved = [replace(t, hmi_channel_path=t.symbolic_path, hmi_var_id=32 if t.symbolic_path.endswith(
        (".Missing", ".Run")) else 31, hmi_var_name="Stable" if t.symbolic_path.endswith(".Run")
        else t.symbolic_path.split(".")[-1], alias_locked=t.symbolic_path.endswith(".Run"),
        rw_dir=2 if t.access == "RW" else 0, content_hash="") for t in tags]
    engine.hmi.store(b, list(map(channel, saved)))
    if tracked:
        engine.db.save_mappings(b.binding_id, saved)
    return saved


def missing_history(engine, b):
    pressure, = engine._plc(b).collect(b, raw_root=b.plc_project_path)
    missing = replace(pressure, canonical_key="ifa::Run.Cell.Missing", symbolic_path="Run.Cell.Missing",
                      content_hash="")
    return store_history(engine, b, [pressure, missing], tracked=False)


def legacy_program(engine, b, tracked=True):
    rows = engine._plc(b).collect(b, raw_root=b.plc_project_path)
    current = next(t for t in rows if t.symbolic_path.endswith(".Run"))
    program = replace(current, canonical_key="ifa::Application.Program_A.Run",
                      symbolic_path="Application.Program_A.Run", container_name="Program_A",
                      symbol_parts=["Application", "Program_A", "Run"], content_hash="")
    return store_history(engine, b, [program, *(t for t in rows if t.container_name == "G")], tracked=tracked)


class SourceUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.open_engine()

    def open_engine(self):
        self.db = RegistryDB(self.root / "ledger.db")
        self.engine = install_fakes(Orchestrator(self.db))
        self.addCleanup(self.close_engine)

    def close_engine(self):
        if self.db:
            self.engine.close()
            self.db.close()
            self.db = None

    def replay_files(self, b):
        adapter = self.engine._plc(b)
        adapter.collect(b, raw_root=b.plc_project_path)
        folder = self.root / b.binding_id
        folder.mkdir()
        manifest, xml = (folder / name for name in ("plc_tags_manifest.json", "plc_symbols.xml"))
        manifest.write_bytes(Path(adapter.last_receipt["manifest_path"]).read_bytes())
        xml.write_bytes(Path(adapter.last_receipt["xml_path"]).read_bytes())
        return manifest, xml

    def assert_review(self, b, result, *, auto_count=0):
        bid, run = b.binding_id, result["run_id"]
        row = self.db.get_run(bid, run)
        self.assertTrue(result["collection"]["complete"])
        self.assertFalse(row["context"]["partial_export"])
        self.assertFalse(row["context"]["preview_only"])
        items = row["plan"].items
        self.assertEqual(sum(i.execution_tier == "auto_apply" for i in items), auto_count)
        review = [i for i in items if i.execution_tier != "auto_apply"]
        self.assertTrue(any(i.hmi_var_id == 32 for i in review))
        self.assertTrue(any("Task_A" in i.canonical_key for i in review))
        for item in review:
            self.assertEqual((item.action, item.execution_tier, item.cleanup_mode),
                             ("CONFLICT_HMI_DRIFT", "require_confirm", "review_only"))
            self.assertFalse(item.approved_channel_paths)
        self.assertNotIn(32, {t["hmi_var_id"] for t in row["context"]["adoptable"]})
        with patch.object(self.engine, "_executor", side_effect=AssertionError("review reached executor")):
            for ids in [[i.item_id] for i in review] + [[i.item_id for i in items]]:
                for dry in (True, False):
                    for automatic in (True, False):
                        with self.assertRaisesRegex(ValueError, "核对|禁止自动"):
                            self.engine.apply(bid, run, item_ids=ids, dry_run=dry, automatic=automatic)
        projected = self.engine.apply(bid, run, dry_run=True, automatic=True)
        self.assertEqual(projected["applied_count"], auto_count)
        self.assertFalse(self.db.get_run(bid, run)["applied_ids"])
        self.assertFalse(self.db.list_backups(bid))
        return review

    def test_same_export_directory_upgrade_reopens_ledger_and_never_deletes_legacy_key(self):
        b = binding(self.root, self.engine, program_xml())
        manifest, xml = self.replay_files(b)
        current = manifest.read_bytes(), xml.read_bytes()
        # Reconstruct the old wire format, without a type-to-instance table.
        legacy = json.loads(current[0].replace(b"Task_A", b"Program_A"))
        for key in ("program_instances", "program_instances_complete", "unresolved_program_instances"):
            legacy.pop(key, None)
        legacy["summary"].pop("complete", None)
        xml.write_bytes(current[1].replace(b"Task_A", b"Program_A"))
        legacy["xml_sha256"] = sha256(xml.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(legacy), encoding="utf-8")
        b = self.engine.save_binding(replace(b, plc_filter={"raw_root": str(manifest.parent)}))
        rows = self.engine._plc(b).collect(b, raw_root=manifest.parent)
        store_history(self.engine, b, rows)
        bid = b.binding_id
        before = self.engine.hmi.fingerprint(b)
        self.assertEqual(self.engine.scan(bid)["plan"]["items"], [])
        self.close_engine()
        self.open_engine()
        self.assertEqual(self.engine.scan(bid)["plan"]["items"], [])
        old = self.db.list_mappings(bid)
        stable, = [t for t in old if t.hmi_var_id == 32]
        self.assertEqual((stable.canonical_key, stable.hmi_var_name, stable.alias_locked),
                         ("ifa::Application.Program_A.Run", "Stable", True))
        manifest.write_bytes(current[0])
        xml.write_bytes(current[1])
        for auto in (False, True):
            result = self.engine.scan(bid, auto_execute_safe=auto)
            self.assertIsNone(result["auto_applied_result"])
            review = self.assert_review(b, result)
            self.assertEqual({i.canonical_key for i in review},
                             {stable.canonical_key, "ifa::Application.Task_A.Run"})
            self.assertEqual(self.engine.hmi.fingerprint(b), before)
            self.assertEqual(self.db.list_mappings(bid), old)

    def test_paired_and_detached_program_replays_with_and_without_history(self):
        for tracked in (False, True):
            b = binding(self.root, self.engine, program_xml())
            manifest, xml = self.replay_files(b)
            legacy_program(self.engine, b, tracked=tracked)
            before = self.engine.hmi.fingerprint(b)
            bid = b.binding_id
            history = self.db.list_mappings(bid)
            # Detached sources lack the counterpart. Even an explicit claim
            # of complete instance evidence in a file cannot authorize a move.
            detached = manifest.parent / "detached"
            detached.mkdir()
            doc = json.loads(manifest.read_bytes())
            doc.pop("program_instances")
            doc["program_instances_complete"] = True
            (detached / "only.json").write_text(json.dumps(doc), encoding="utf-8")
            (detached / "only.xml").write_bytes(xml.read_bytes())
            for source in (manifest.parent, manifest, xml, detached / "only.json", detached / "only.xml"):
                with self.subTest(source=source.name, tracked=tracked):
                    result = self.engine.scan(bid, raw_root=source)
                    receipt = self.engine._plc(b).last_receipt
                    self.assertIs(receipt["program_instances_complete"], False)
                    self.assertEqual(receipt["program_instances"], [])
                    self.assertEqual(len(self.assert_review(b, result)), 2)
                    self.assertEqual(self.engine.hmi.fingerprint(b), before)
                    self.assertEqual(self.db.list_mappings(bid), history)

    def test_replay_shared_id_and_multiple_instances_leave_only_unrelated_addition_automatic(self):
        text = program_xml(instances=("Task_A", "Task_B")).replace(
            "</localVars>", '<variable name="Reset"><type><BOOL/></type>'
            '<attribute name="symbol" value="readwrite"/></variable></localVars>').replace(
            "</globalVars>", '<variable name="Independent"><type><INT/></type>'
            '<attribute name="symbol" value="readonly"/></variable></globalVars>')
        for tracked in (False, True):
            with self.subTest(tracked=tracked):
                b = binding(self.root, self.engine, text)
                bid = b.binding_id
                manifest, xml = self.replay_files(b)
                tags = self.engine._plc(b).collect(b, raw_root=b.plc_project_path)
                run = next(t for t in tags if t.symbolic_path == "Application.Task_A.Run")
                speed = next(t for t in tags if t.symbolic_path == "Application.G.Speed")
                old = []
                for group, member, ident, name in (("Aux", "Peer", 32, "Stable"),
                                                   ("Program_A", "Run", 32, "Stable"),
                                                   ("Program_A", "Reset", 34, "LockedReset")):
                    path = f"Application.{group}.{member}"
                    old.append(replace(run, canonical_key="ifa::" + path, symbolic_path=path,
                                       symbol_parts=path.split("."), container_name=group, hmi_channel_path=path,
                                       hmi_var_id=ident, hmi_var_name=name, alias_locked=True, rw_dir=2, content_hash=""))
                old.append(replace(speed, hmi_var_id=31, hmi_var_name="Speed", hmi_channel_path=speed.symbolic_path,
                                   rw_dir=0, content_hash=""))
                self.engine.hmi.store(b, list(map(channel, old)))
                if tracked:
                    self.db.save_mappings(bid, old)
                before = self.engine.hmi.snapshot(b)
                for source in (manifest, xml):
                    result = self.engine.scan(bid, raw_root=source)
                    review = self.assert_review(b, result, auto_count=1)
                    self.assertEqual({i.hmi_var_id for i in review if i.hmi_var_id is not None}, {32, 34})
                    self.assertEqual({i.symbolic_path for i in review if i.new_tag},
                                     {f"Application.{task}.{member}" for task in ("Task_A", "Task_B")
                                      for member in ("Run", "Reset")})
                    self.assertEqual(self.engine.hmi.snapshot(b), before)
                with patch("engine.adapters.hmi.auto_route.assert_offline_available"):
                    result = self.engine.scan(bid, raw_root=manifest.parent, auto_execute_safe=True)
                self.assertEqual(result["auto_applied_result"]["applied_count"], 1)
                row = self.db.get_run(bid, result["run_id"])
                self.assertEqual([i.symbolic_path for i in row["plan"].items if i.item_id in row["applied_ids"]],
                                 ["Application.G.Independent"])
                after = self.engine.hmi.snapshot(b)
                self.assertEqual([c for c in after if c.hmi_var_id in (32, 34)],
                                 [c for c in before if c.hmi_var_id in (32, 34)])
                self.assertEqual(len(after), len(before) + 1)
                preserved = [t for t in self.db.list_mappings(bid) if t.hmi_var_id in (32, 34)]
                self.assertCountEqual(preserved, old[:3] if tracked else [])

    def test_program_review_preserves_detached_ledger_id_and_unrelated_live_peer(self):
        b = binding(self.root, self.engine, program_xml())
        manifest, _ = self.replay_files(b)
        old, speed = legacy_program(self.engine, b)
        channels, variables, refs = self.engine.hmi.snapshot_full(b)
        # The old channel has already disappeared, but its ObjData variable
        # is still present. A review by channel key alone would delete it.
        self.engine.hmi.store(b, [channel(speed)],
                              [replace(v, bound_channels=()) if v.var_id == 32 else v for v in variables],
                              {k: replace(r, device_channels=()) if r.var_id == 32 else r for k, r in refs.items()})
        before = self.engine.hmi.fingerprint(b)
        result = self.engine.scan(b.binding_id, raw_root=manifest)
        review = self.assert_review(b, result)
        self.assertIn("orphan::32", {i.canonical_key for i in review})
        self.assertEqual(self.engine.hmi.fingerprint(b), before)
        # A verified one-to-one program name is insufficient if the object
        # also owns a second physical path.
        peer = replace(channel(old), canonical_key="ifa::Application.Aux.Other",
                       symbolic_path="Application.Aux.Other", hmi_channel_path="Application.Aux.Other")
        self.engine.hmi.store(b, [peer, *channels], variables=[
            replace(v, bound_channels=(peer.hmi_channel_path, old.hmi_channel_path)) if v.var_id == 32 else v
            for v in variables], reference_map={
                k: replace(r, device_channels=(peer.hmi_channel_path, old.hmi_channel_path)) if r.var_id == 32 else r
                for k, r in refs.items()})
        before = self.engine.hmi.fingerprint(b)
        result = self.engine.scan(b.binding_id)
        self.assert_review(b, result)
        self.assertEqual(self.engine.hmi.fingerprint(b), before)
        self.assertCountEqual(self.db.list_mappings(b.binding_id), [old, speed])

    def test_replay_hints_only_block_and_unrelated_gvl_retirement_remains_actionable(self):
        b = binding(self.root, self.engine, program_xml())
        old, speed = legacy_program(self.engine, b)
        # No matching member survives. A saved instance hint alone is enough
        # to require review, never enough to silently migrate the mapping.
        Path(b.plc_project_path).write_text(program_xml().replace('name="Run"', 'name="Start"'), encoding="utf-8")
        manifest, xml = self.replay_files(b)
        stale = replace(speed, symbolic_path="Application.G.Obsolete", canonical_key="ifa::Application.G.Obsolete",
                        hmi_channel_path="Application.G.Obsolete", hmi_var_name="Obsolete", hmi_var_id=40,
                        symbol_parts=["Application", "G", "Obsolete"], content_hash="")
        self.engine.hmi.store(b, [channel(t) for t in (old, speed, stale)])
        self.db.save_mappings(b.binding_id, [stale])
        before = self.engine.hmi.fingerprint(b)
        for source in (manifest, xml):
            result = self.engine.scan(b.binding_id, raw_root=source)
            review = self.assert_review(b, result, auto_count=1)
            self.assertEqual({i.symbolic_path for i in review}, {old.symbolic_path, "Application.Task_A.Start"})
            row = self.db.get_run(b.binding_id, result["run_id"])
            safe, = [i for i in row["plan"].items if i.execution_tier == "auto_apply"]
            self.assertEqual((safe.action, safe.hmi_var_id, safe.approved_channel_paths),
                             ("DELETE", 40, (stale.hmi_channel_path,)))
            self.assertEqual(self.engine.hmi.fingerprint(b), before)

    def test_upgrade_rejects_unversioned_legacy_cleanup_before_preflight_and_commit(self):
        from engine.ir.models import DiffItem, SyncPlan
        b = binding(self.root, self.engine, MISSING_TYPE)
        bid = b.binding_id
        _, old = missing_history(self.engine, b)
        before = self.engine.hmi.fingerprint(b)
        # Recreate the legacy sqlite row, including its incorrect completeness
        # claim. No current scan or save_plan can silently stamp this record.
        item = DiffItem(action="DELETE", old_tag=old, execution_tier="auto_apply",
                        canonical_key=old.canonical_key, hmi_var_id=32, hmi_var_name=old.hmi_var_name,
                        cleanup_mode="delete_channel_and_variable", approved_channel_paths=[old.hmi_channel_path])
        plan = SyncPlan(binding_id=bid, items=[item])
        self.db.begin_run(b, plan.run_id, "manual")
        context = dict(partial_export=False, preview_only=False)
        with self.db.transaction() as con:
            con.execute("""UPDATE sync_runs SET status='planned',plan_json=?,snapshot_sha256=?,
                        scan_context_json=?,resolved_cpu=? WHERE run_id=?""",
                        (plan.to_json(), before, json.dumps(context), b.plc_cpu, plan.run_id))
        self.close_engine()
        # The candidate schema did not yet have a structured error column.
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.root / "ledger.db")) as legacy:
            legacy.execute("ALTER TABLE sync_runs DROP COLUMN error_code")
            legacy.commit()
        self.open_engine()
        self.assertEqual(self.db.current_run_id(bid), plan.run_id)
        self.assertNotIn("plan_safety_version", self.db.get_run(bid, plan.run_id)["context"])
        with patch.object(self.engine, "_route", side_effect=AssertionError("no routing on replay")):
            for version in (None, 0, True, "1", 1):
                if version is not None:
                    context["plan_safety_version"] = version
                    with self.db.transaction() as con:
                        con.execute("UPDATE sync_runs SET scan_context_json=? WHERE run_id=?",
                                    (json.dumps(context), plan.run_id))
                for dry in (True, False):
                    for ids in (None, [item.item_id]):
                        with self.subTest(version=version, dry_run=dry, ids=ids), self.assertRaisesRegex(
                                ValueError, "重新扫描"):
                            self.engine.apply(bid, plan.run_id, item_ids=ids, dry_run=dry, automatic=ids is None)
        self.assertEqual(self.engine.hmi.fingerprint(b), before)
        self.assertFalse(self.db.list_backups(bid))
        self.assertFalse(self.db.get_run(bid, plan.run_id)["applied_ids"])
        fresh = self.engine.scan(bid, auto_execute_safe=True)
        row = self.db.get_run(bid, fresh["run_id"])
        self.assertIs(type(row["context"]["plan_safety_version"]), int)
        self.assertTrue(row["context"]["partial_export"])
        self.assertFalse(any(i.execution_tier == "auto_apply" or i.approved_channel_paths for i in row["plan"].items))
        self.assertEqual(self.engine.hmi.fingerprint(b), before)

    def test_missing_pou_with_retained_gvl_never_retires_the_instance(self):
        b = binding(self.root, self.engine, program_xml())
        history = store_history(self.engine, b, self.engine._plc(b).collect(b, raw_root=b.plc_project_path))
        bid = b.binding_id
        self.assertIn("Application.Task_A.Run", [t.symbolic_path for t in history])
        before = self.engine.hmi.fingerprint(b)
        with patch.object(self.engine, "_executor", side_effect=AssertionError("unsafe projection")):
            for count in (0, 2):
                Path(b.plc_project_path).write_text(program_xml(count), encoding="utf8")
                for auto in (False, True):
                    result = self.engine.scan(bid, auto_execute_safe=auto)
                    self.assertFalse(result["collection"]["complete"])
                    self.assertTrue(result["collection"]["partial_export"])
                    self.assertIsNone(result["auto_applied_result"])
                    self.assertEqual(result["adoptable_count"], 0)
                    row = self.db.get_run(bid, result["run_id"])
                    self.assertTrue(any(i.hmi_var_id == 32 for i in row["plan"].items))
                    for item in row["plan"].items:
                        self.assertNotIn(item.action, ("DELETE", "VISIBILITY_REVOKED", "RENAME_CANDIDATE"))
                        self.assertNotEqual(item.execution_tier, "auto_apply")
                        self.assertFalse(item.approved_channel_paths)
                    with self.assertRaisesRegex(ValueError, "预览|不完整"):
                        self.engine.apply(bid, row["run_id"], item_ids=[i.item_id for i in row["plan"].items])
                    self.assertEqual(self.engine.hmi.fingerprint(b), before)
                    self.assertEqual(self.db.list_mappings(bid), history)

    def test_legacy_program_type_moves_only_the_key_and_preserves_referenced_channel(self):
        b = binding(self.root, self.engine, program_xml())
        bid = b.binding_id
        old, _ = legacy_program(self.engine, b)
        channels = self.engine.hmi.snapshot(b)
        self.engine.hmi.store(b, [replace(c, references=["Screen.Button"]) if c.hmi_var_id == 32 else c
                                  for c in channels])
        before = self.engine.hmi.fingerprint(b)
        self.close_engine()
        self.open_engine()
        with patch.object(self.engine, "_executor", side_effect=AssertionError("no edit for a migration")):
            for auto in (True, False):
                result = self.engine.scan(bid, auto_execute_safe=auto)
                self.assertTrue(result["collection"]["complete"])
                self.assertEqual(result["plan"]["items"], [])
                self.assertIsNone(result["auto_applied_result"])
                self.assertEqual(self.engine.hmi.fingerprint(b), before)
                self.assertEqual(len(self.db.list_mappings(bid)), 2)
                moved, = (t for t in self.db.list_mappings(bid) if t.hmi_var_id == 32)
                self.assertEqual(moved.canonical_key, "ifa::Application.Task_A.Run")
                self.assertEqual((moved.hmi_channel_path, moved.hmi_var_name, moved.alias_locked),
                                 (old.hmi_channel_path, old.hmi_var_name, True))
        self.assertFalse(self.db.list_backups(bid))

    def test_migration_refuses_reused_variable_id_before_updating_history(self):
        b = binding(self.root, self.engine, program_xml())
        original = legacy_program(self.engine, b)
        self.engine.hmi.store(b, [replace(channel(t), hmi_var_id=33) if t.hmi_var_id == 32
                                  else channel(t) for t in original])
        before = self.engine.hmi.fingerprint(b)
        result = self.engine.scan(b.binding_id, auto_execute_safe=True)
        self.assertIsNone(result["auto_applied_result"])
        plan = self.db.get_run(b.binding_id, result["run_id"])["plan"]
        self.assertTrue(plan.items)
        self.assertTrue(all(i.action == "CONFLICT_HMI_DRIFT" and not i.approved_channel_paths
                            and i.execution_tier == "require_confirm" for i in plan.items))
        self.assertEqual(self.db.list_mappings(b.binding_id), original)
        self.assertEqual(self.engine.hmi.fingerprint(b), before)

    def test_untracked_program_and_multi_instance_ambiguity_never_authorize_a_delete(self):
        b = binding(self.root, self.engine, program_xml())
        old, _ = legacy_program(self.engine, b, tracked=False)
        before = self.engine.hmi.fingerprint(b)
        with patch.object(self.engine, "_executor", side_effect=AssertionError("no write")):
            first = self.engine.scan(b.binding_id)
            self.assertEqual(first["plan"]["items"], [])
            self.assertEqual(first["adoptable_count"], 2)
            Path(b.plc_project_path).write_text(program_xml(instances=("Task_A", "Task_B")), encoding="utf8")
            for tracked in (False, True):
                if tracked:
                    self.db.save_mappings(b.binding_id, [old])
                checked = self.engine.scan(b.binding_id, auto_execute_safe=True)
                self.assertIsNone(checked["auto_applied_result"])
                plan = self.db.get_run(b.binding_id, checked["run_id"])["plan"]
                self.assertTrue(any(i.hmi_var_id == 32 for i in plan.items))
                for change in plan.items:
                    self.assertEqual(change.execution_tier, "require_confirm")
                    self.assertEqual(change.cleanup_mode, "review_only")
                    self.assertEqual(change.action, "CONFLICT_HMI_DRIFT")
                    self.assertFalse(change.approved_channel_paths)
                self.assertEqual(self.engine.hmi.fingerprint(b), before)
