"""Stale mapping replay without loading a live project, editor or registry."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from engine.core.orchestrator import Orchestrator
from engine.core.registry_db import RegistryDB
from engine.core.reconciler import HmiVariableRecord
from engine.core.hmi_reference_scanner import VariableReferenceReport
from engine.core.errors import user_message
from engine.core.rollback import create_backup
from engine.core.stale_mappings import retired_mappings
from engine.core.diff_engine import build_plan
from engine.core.unified import plan_inventory
from engine.ir.models import BindingConfig, CanonicalTagIR, HmiChannelSnapshot


def plc(leaf, datatype="Bool", kind=1):
    path = "数据块_1." + leaf
    return CanonicalTagIR(canonical_key="tia::" + path, symbolic_path=path, canonical_type=datatype,
                          container_kind="global_db", container_name="数据块_1", mcgs_kind=kind, access="RW")


def mapped(tag):
    path = "PLC.Blocks." + tag.symbolic_path
    return replace(tag, hmi_channel_path=path, hmi_var_id=12,
                   hmi_var_name="设备0_" + path.replace(".", "_"), rw_dir=2)


class SavedCommentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.root / "隔离.MCS"
        self.project.write_bytes(b"before")
        self.db = RegistryDB(self.root / "fixture.sqlite3")
        self.addCleanup(self.db.close)
        self.binding = self.db.save_binding(BindingConfig(hmi_device="设备0",
            binding_id="test", name="fixture", hmi_mode="offline_mcs", hmi_driver="siemens_s7plus",
            hmi_project_path=str(self.project), plc_project_path=str(self.root / "PLC.ap21")))
        self.old = replace(mapped(plc("Static_2[1].int")), hmi_var_id=13)
        edit = replace(plc("Static_2[1].int"), comment="测试注释_温度设定", content_hash="")
        self.ch = HmiChannelSnapshot(canonical_key=edit.canonical_key, symbolic_path=edit.symbolic_path,
            hmi_channel_path=self.old.hmi_channel_path, hmi_var_id=13, hmi_var_name=self.old.hmi_var_name,
            canonical_type="Bool", mcgs_kind=1, rw_dir=2, access="RW", comment="")
        self.var = HmiVariableRecord(self.old.hmi_var_name, 13, 1, edit.comment,
                                     bound_channels=(self.ch.hmi_channel_path,))
        self.backup = create_backup(self.project, self.root / "backups")
        self.db.save_mappings("test", [self.old])
        self.db.begin_run(self.binding, "edit", "watch")
        prior = build_plan([self.old], [edit], [self.ch], binding_id="test", run_id="edit")
        self.db.save_plan(replace(prior, execution_mode="online_stu"), "planned", self.backup["source_sha256"])
        self.db.fail_run("test", "edit", "保存后文件变化，禁止重放")
        self.db.archive_unconfirmed("test", "edit", self.backup, [self.old], "c" * 64)
        self.project.write_bytes(b"saved")
        self.ch.comment = edit.comment
        self.plan = build_plan([self.old], [], [self.ch])
        self.assertEqual(self.plan.items[0].action, "DELETE")
        self.assertEqual(self.plan.items[0].old_comment, self.var.comment)

    def test_rollback_requires_authorized_history_and_blocks_investigation_even_after_migration(self):
        engine = Orchestrator(self.db, state_dir=self.root)
        self.addCleanup(engine.close)
        failed = self.backup["backup_id"]
        self.assertTrue(self.db.get_backup("test", failed)["investigation_only"])
        with self.db.transaction() as conn:
            conn.execute("UPDATE backups SET investigation_only=0")
        legacy = RegistryDB(self.db.path)
        self.assertTrue(legacy.get_backup("test", failed)["investigation_only"])
        legacy.close()
        history = create_backup(self.project, self.root / "backups")
        self.db.add_backup("test", history, [self.old], execution_mode="offline_mcs")
        valid = history["backup_id"]
        self.db.record_publication("test", valid, "c" * 64)
        with patch("engine.adapters.hmi.auto_route.assert_offline_available") as gate:
            for force in (False, True):
                with self.assertRaisesRegex(ValueError, "仅供调查"):
                    engine.rollback("test", failed, force=force, confirm_backup_id=failed)
            for confirmation in (None, failed):
                with self.assertRaisesRegex(ValueError, "明确确认"):
                    engine.rollback("test", valid, force=True, confirm_backup_id=confirmation)
            self.db.mark_restored("test", valid)
            with self.assertRaisesRegex(ValueError, "已还原"):
                engine.rollback("test", valid, force=True, confirm_backup_id=valid)
            gate.assert_not_called()
        self.assertEqual(self.project.read_bytes(), b"saved")

    def test_authorized_force_rolls_back_and_keeps_independent_safety_backup(self):
        engine = Orchestrator(self.db, state_dir=self.root)
        self.addCleanup(engine.close)
        history = create_backup(self.project, self.root / "backups")
        self.db.add_backup("test", history, [self.old], execution_mode="offline_mcs")
        valid = history["backup_id"]
        self.db.record_publication("test", valid, "c" * 64)
        self.project.write_bytes(b"later")
        with patch("engine.adapters.hmi.auto_route.assert_offline_available") as gate:
            result = engine.rollback("test", valid, force=True, confirm_backup_id=valid)
        self.assertEqual(gate.call_count, 2)
        self.assertEqual(self.project.read_bytes(), b"saved")
        safety = self.db.get_backup("test", result["safety_backup_id"])
        self.assertEqual(Path(safety["backup_path"]).read_bytes(), b"later")
        self.assertTrue(self.db.get_backup("test", valid)["restored_at"])

    def scan(self, hits=(), plc_rows=()):
        engine = Orchestrator(self.db, state_dir=self.root)
        self.addCleanup(engine.close)
        for method in ("_route", "_verify", "_prepare_source"):
            self.enterContext(patch.object(engine, method, side_effect=lambda b,*a,**kw:b))
        source = Mock(last_receipt={"resolved_cpu": "G2_PLC_1"})
        source.collect.return_value = list(plc_rows)
        self.enterContext(patch.object(engine, "_plc", return_value=source))
        ref = VariableReferenceReport(self.var.var_name, 13, False, (self.ch.hmi_channel_path,), hits, True)
        with patch.object(engine, "_snapshot", return_value=([self.ch], [self.var],
                                                              {self.var.var_name.casefold(): ref})):
            return self.db.get_run("test", engine.scan("test")["run_id"])["plan"]

    def test_scan_refreshes_actual_note_and_rescans_references_without_retry(self):
        for hits, tier in [((), "auto_apply"), (("画面1.温度",), "require_confirm")]:
            item, = self.scan(hits).items
            self.assertEqual((item.action, item.execution_tier, item.old_comment), ("DELETE", tier, self.var.comment))
            self.assertEqual(item.approved_channel_paths, () if hits else self.var.bound_channels)
            self.assertEqual(self.db.list_mappings("test")[0].comment, self.var.comment)
            self.assertEqual(self.db.get_run("test", "edit")["status"], "failed")
            self.assertEqual(self.project.read_bytes(), b"saved")
            self.assertEqual(item.hmi_references, list(hits))

    def test_f3_y_saved_note_and_clean_references_cannot_replace_missing_bindings(self):
        self.var = replace(self.var, bound_channels=())
        item, = self.scan().items
        self.assertEqual((item.action, item.execution_tier, item.cleanup_mode),
                         ("DELETE", "require_confirm", "review_only"))
        self.assertEqual(item.approved_channel_paths, ())
        self.assertEqual(self.db.list_mappings("test")[0].comment, self.var.comment)
        self.assertEqual(self.project.read_bytes(), b"saved")

    def test_current_comment_needs_no_archive_or_prior_success(self):
        Path(self.backup["backup_path"]).unlink()
        self.ch.comment = self.var.comment = "用户手改"
        match = replace(plc("Static_2[1].int"), comment=self.ch.comment)
        self.assertFalse(self.scan(plc_rows=[match]).items)
        self.assertEqual(self.db.list_mappings("test")[0].comment, self.ch.comment)
        item, = self.scan(plc_rows=[replace(match, comment="")]).items
        self.assertEqual((item.action, item.old_comment, item.new_comment), ("UPDATE_METADATA", "用户手改", ""))
        self.assertEqual(item.execution_tier, "auto_apply")

    def test_newer_publication_does_not_hide_the_last_live_target(self):
        self.db.add_backup("test", create_backup(self.project, self.root / "backups"), [self.old])
        item, = self.scan().items
        self.assertEqual((item.action, item.hmi_var_id, item.execution_tier), ("DELETE", 13, "auto_apply"))
        self.assertEqual(item.approved_channel_paths, (self.ch.hmi_channel_path,))
        self.assertEqual(self.project.read_bytes(), b"saved")

    def test_historical_orphan_codes_are_translated_without_losing_unknown_write_warning(self):
        message = user_message("Stu 只读预检未通过（new_tree_would_orphan_channel）")
        self.assertNotIn("new_tree", message)
        self.assertIn("未选中", message)
        self.assertIn("禁止重放", user_message("new_tree_would_orphan_channel，禁止重放"))


class RetiredMappingsTests(unittest.TestCase):
    def setUp(self):
        self.binding = BindingConfig(hmi_device="设备0", hmi_mode="online_stu", hmi_driver="siemens_s7plus")
        self.old = mapped(plc("aaa", "Time", 2))
        self.tag = plc("Static_7.Static_2", "Int16", 2)
        self.live = mapped(self.tag)
        self.ch = HmiChannelSnapshot(canonical_key=self.live.canonical_key, symbolic_path=self.live.symbolic_path,
            hmi_channel_path=self.live.hmi_channel_path, hmi_var_id=12, hmi_var_name=self.live.hmi_var_name,
            canonical_type="Int16", mcgs_kind=2, access="RW", rw_dir=2)
        self.var = HmiVariableRecord(self.live.hmi_var_name, 12, 2)

    def retired(self, **changes):
        inputs = dict(binding=self.binding, baseline=[self.old, self.live],
                      tags=[self.tag], channels=[self.ch], variables=[self.var])
        return retired_mappings(**dict(inputs, **changes))

    def test_aaa_id_reused_by_int16_survives_and_six_additions_remain(self):
        tags = [self.tag] + [plc(f"Static_9[{n}].{leaf}") for n in (0, 1) for leaf in ("bool", "int", "real")]
        for mode in ("online_stu", "offline_mcs"):
            binding = replace(self.binding, hmi_mode=mode)
            for baseline in ([self.live, self.old], [self.old, self.live]):
                with self.subTest(mode=mode, first=baseline[0].canonical_key):
                    removed = self.retired(binding=binding, baseline=baseline, tags=tags)
                    self.assertEqual(removed, [self.old])
                    keys = {t.normalized_key for t in removed}
                    remaining = [t for t in baseline if t.normalized_key not in keys]
                    self.assertEqual(remaining, [self.live])
                    plan, _ = plan_inventory(binding, "test", remaining, tags, [self.ch], [self.var], {})
                    self.assertEqual(plan.summary["by_action"], {"ADD": 6})
                    self.assertEqual(plan.summary["auto_apply_count"], 6)

    def test_scan_then_adopt_or_sync_archives_only_the_obsolete_key(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        project = root / "隔离.MCS"
        project.write_bytes(b"stable")
        db = RegistryDB(root / "ledger.sqlite")
        self.addCleanup(db.close)
        engine = Orchestrator(db, state_dir=root)
        self.addCleanup(engine.close)
        bid = db.save_binding(replace(self.binding, name="isolated", hmi_mode="offline_mcs",
            plc_project_path=str(root / "local.ap21"), hmi_project_path=str(project))).binding_id
        for method in ("_route", "_verify", "_prepare_source"):
            self.enterContext(patch.object(engine, method, side_effect=lambda b,*a,**kw:b))
        plc_source = Mock(last_receipt={"resolved_cpu":"G2_PLC_1"})
        plc_source.collect.return_value = [self.tag]
        self.enterContext(patch.object(engine, "_plc", return_value=plc_source))
        self.enterContext(patch.object(engine, "_snapshot", return_value=([self.ch], [self.var], {})))
        for auto in (False, True):
            with self.subTest(auto=auto):
                db.save_mappings(bid, [self.old, self.live], replace_all=True)
                result = engine.scan(bid, auto_execute_safe=auto)
                self.assertFalse(result["plan"]["items"])
                if not auto:
                    self.assertEqual(len(db.list_mappings(bid)), 1)
                    self.assertEqual(engine.adopt_baseline(bid)["retired_count"], 0)
                live, = db.list_mappings(bid)
                self.assertEqual((live.canonical_key, live.hmi_var_id), (self.live.canonical_key, 12))
                self.assertFalse(db.list_backups(bid))
                self.assertEqual(project.read_bytes(), b"stable")

    def test_absent_name_and_path_are_retired_independently_of_id_reuse(self):
        self.assertEqual(self.retired(baseline=[self.old]), [self.old])
        self.assertEqual(self.retired(channels=[], variables=[], tags=[]), [self.old, self.live])
        self.assertEqual(self.retired(channels=[], variables=[], tags=[self.old]), [self.old, self.live])
        self.assertEqual(self.retired(channels=[replace(self.ch, hmi_var_id=13)]), [self.old])
        for candidate in (replace(self.old, alias_locked=True), replace(self.old, hmi_var_name="$Clock")):
            self.assertEqual(self.retired(baseline=[candidate]), [])
        for name in ("InputUser1", "设备0_通讯状态"):
            candidate = replace(self.old, hmi_var_name=name)
            self.assertEqual(self.retired(baseline=[candidate]), [candidate])

    def test_same_name_or_old_path_never_suppresses_an_orphan_or_a_rename(self):
        other = replace(self.ch, canonical_key="tia::另外一个", hmi_var_name="另外一个",
                        hmi_var_id=18, symbolic_path=self.old.hmi_channel_path, hmi_channel_path="PLC.Blocks.其它")
        for overrides in (
            dict(variables=[self.var, HmiVariableRecord(self.old.hmi_var_name.upper(), 18, 2)]),
            dict(channels=[self.ch, replace(self.ch, hmi_var_id=18, hmi_channel_path=self.old.hmi_channel_path)]),
            dict(channels=[self.ch, other]),
        ):
            with self.subTest(changes=overrides):
                self.assertEqual(self.retired(**overrides), [])

    def test_read_only_comparison_never_archives_mappings(self):
        for binding in (BindingConfig(hmi_device="设备0", plc_platform="tabular_plc", hmi_mode="offline_mcs"),
                        BindingConfig(hmi_device="设备0", plc_platform="codesys_plcopen", hmi_mode="offline_mcp", hmi_platform="mcgs_pro")):
            self.assertEqual(self.retired(binding=binding), [])

    def test_shifted_ids_never_authorize_native_deletion(self):
        third = plc("Static_8.int", "Int16", 2)
        row = replace(mapped(third), hmi_var_id=13)
        ch = replace(self.ch, canonical_key=row.canonical_key, symbolic_path=row.symbolic_path,
                     hmi_channel_path=row.hmi_channel_path, hmi_var_name=row.hmi_var_name)
        var = replace(self.var, var_name=row.hmi_var_name)
        prior = [self.old, self.live, row]
        removed = self.retired(baseline=prior, tags=[third], channels=[ch], variables=[var])
        self.assertEqual(removed, [self.old, self.live])
        plan, adopted = plan_inventory(self.binding, "shifted", prior, [third], [ch], [var], {})
        self.assertEqual(plan.items, [])
        self.assertEqual(adopted[0].hmi_var_id, 12)
