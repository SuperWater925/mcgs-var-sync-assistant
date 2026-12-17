"""Reconciliation, mocked online operations and opt-in plant copy integration tests."""
from dataclasses import replace
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from engine.core.reconciler import (
    HmiVariableRecord, ReconcileAction, ReconcilePlan, Reconciler,
    build_adopted_mappings, reconcile, validate_cleanup_references,
)
from engine.ir.models import BindingConfig, CanonicalTagIR, HmiChannelSnapshot, utc_now
from engine.adapters.hmi.mcgs_stu_cleanup import McgsStuCleanupBridge, PROOFS, _verify_delta
from engine.adapters.hmi.mcgs_stu import StuBridge
from engine.core.rollback import create_backup
from engine.core.registry_db import RegistryDB
from engine.core.diff_engine import build_plan
from tests.external_samples import bridge_root, native_enabled, sample

WORK = Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "PlcMcgsSync-TrackM-Cleanup"
SKILL = bridge_root()
S7_SOURCE = sample("R8_PROJECT")
FT_SOURCE = sample("FREETAG_PROJECT")
R8_REFERENCED = os.environ.get("PLCMCGSSYNC_TEST_R8_REFERENCED", "")
R8_ORPHAN = os.environ.get("PLCMCGSSYNC_TEST_R8_ORPHAN", "")
FREETAG_VARIABLE = os.environ.get("PLCMCGSSYNC_TEST_FREETAG_VARIABLE", "")


def _sha(path):
    with Path(path).open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _plc(member, *, container="DB", comment=""):
    path = f"{container}.{member}"
    return CanonicalTagIR(canonical_key="tia::" + path, symbolic_path=path,
                          container_name=container, container_kind="global_db",
                          canonical_type="Int16", mcgs_kind=2, access="RW", comment=comment)


def _bound(tag, ident, *, locked=False):
    name = f"工程别名_{ident}"
    channel = HmiChannelSnapshot(
        canonical_key=tag.canonical_key, symbolic_path=tag.symbolic_path,
        hmi_channel_path="设备1/" + tag.symbolic_path, hmi_var_id=ident, hmi_var_name=name,
        mcgs_kind=tag.mcgs_kind, canonical_type=tag.canonical_type, comment=tag.comment,
        access=tag.access, alias_locked=locked, rw_dir=2,
    )
    return channel, HmiVariableRecord(name, ident, tag.mcgs_kind,
                                      bound_channels=(channel.hmi_channel_path,))


def _report(var, **changes):
    values = dict(var_id=var.var_id, var_name=var.var_name, is_system=False,
                  scan_complete=True, uncovered_areas=[], external_references=[],
                  device_channels=[SimpleNamespace(tag_name=p, var_id=var.var_id,
                                                    var_name=var.var_name) for p in var.bound_channels])
    return SimpleNamespace(**{**values, **changes})


class ReconcilerTests(unittest.TestCase):
    def test_all_six_actions_and_adopt_only_verified_mapping(self):
        keep = _plc("Keep")
        changed = _plc("Changed")
        rows = [_bound(keep, 31, locked=True), _bound(_plc("Old", comment="冷却设定"), 42),
                _bound(_plc("Gone"), 87), _bound(changed, 100)]
        channels, variables = zip(*rows)
        orphan = HmiVariableRecord("UnboundX", 103, 2)
        variables += (orphan,)
        refs = {v.var_name.casefold(): _report(v) for v in variables}
        tags = [keep, _plc("New", comment="冷却设定"), _plc("Gain"),
                replace(changed, canonical_type="Float32")]
        plan = Reconciler.reconcile(tags, channels, variables, refs)
        self.assertEqual(plan.summary["by_action"], {a.value: 1 for a in ReconcileAction})
        self.assertEqual(plan.summary["adoptable_count"], 1)
        self.assertEqual(plan.summary["auto_apply_count"], 5)
        self.assertEqual(plan.summary["require_confirm_count"], 0)
        items = {i.action.value: i for i in plan.items}
        self.assertEqual(items["MATCHED"].execution_tier, "no_action")
        self.assertEqual(items["PLC_ONLY_NEW"].execution_tier, "auto_apply")
        self.assertEqual(items["PLC_DELETED_CHANNEL"].cleanup_mode, "delete_channel_and_variable")
        self.assertEqual(items["ORPHAN_HMI_VARIABLE"].cleanup_mode, "delete_variable")
        rename = items["PLC_RENAMED_IN_HMI"]
        self.assertEqual(rename.rename_modes, ("cascade_rename", "keep_hmi_alias"))
        self.assertEqual(rename.hmi_channel, channels[1])
        self.assertEqual(rename.symbolic_path, "DB.New")
        self.assertEqual(rename.canonical_key, "tia::DB.New")
        restored = ReconcilePlan.from_json(plan.to_json())
        self.assertEqual(restored, plan)
        [mapped] = build_adopted_mappings(restored)
        self.assertEqual(mapped, replace(keep, hmi_channel_path=channels[0].hmi_channel_path,
                                        hmi_var_id=31, hmi_var_name="工程别名_31",
                                        alias_locked=True, rw_dir=2))
        next(i for i in restored.items if i.action == "MATCHED").channel.hmi_var_id = 999
        with self.assertRaises(ValueError):
            build_adopted_mappings(restored)

    def test_new_eligible_only_and_confirmation_policy(self):
        tags = [_plc("A"), replace(_plc("B"), external_visible=False),
                replace(_plc("C"), external_accessible=False),
                replace(_plc("D"), eligibility="pending_validation")]
        for policy, tier in (("option_a", "auto_apply"), ("option_b", "require_confirm")):
            [item] = reconcile(tags, [], [], policy=policy).items
            self.assertEqual((item.action, item.symbolic_path, item.execution_tier),
                             ("PLC_ONLY_NEW", "DB.A", tier))
        with self.assertRaises(ValueError):
            reconcile([], [], [], policy="unknown")

    def test_track_k_evidence_requires_complete_unambiguous_ownership(self):
        ch, var = _bound(_plc("X"), 9)
        path = ch.hmi_channel_path
        validate_cleanup_references(var, ch, _report(var))
        validate_cleanup_references(var, ch, vars(_report(var, device_channels=[
            {"hmi_channel_path": path, "hmi_var_id": 9, "hmi_var_name": var.var_name}
        ])))
        for report in (None, {}, _report(var, scan_complete=False), _report(var, is_system=True),
                       _report(var, var_id=10), _report(var, var_name="wrong"),
                       _report(var, uncovered_areas=["recipe"]), _report(var, external_references=None),
                       _report(var, device_channels=None), _report(var, device_channels=[path, path]),
                       _report(var, device_channels=[{"path": path, "var_id": 10}]),
                       _report(var, device_channels=[path, "other"])):
            with self.subTest(report=report):
                with self.assertRaises(ValueError):
                    validate_cleanup_references(var, ch, report)
                [item] = reconcile([], [ch], [var], {var.var_name.casefold(): report}).items
                self.assertEqual((item.action, item.cleanup_mode), ("PLC_DELETED_CHANNEL", "review_only"))

    def test_shared_and_external_consumers_block_cleanup(self):
        ch, var = _bound(_plc("X"), 23)
        other = replace(ch, canonical_key="tia::DB.Y", symbolic_path="DB.Y", hmi_channel_path="设备2/DB.Y")
        refs = {var.var_name.casefold(): _report(var)}
        plan = reconcile([], [ch, other], [var], refs)
        self.assertEqual(plan.summary["blocked_count"], 2)
        self.assertTrue(all(i.cleanup_mode == "review_only" for i in plan.items))
        refs[var.var_name.casefold()] = _report(var, external_references=[{"page": "温区画面"}])
        [blocked] = reconcile([], [replace(ch, references=["报警策略"])], [var], refs).items
        self.assertTrue(blocked.blocked_by_references)
        self.assertIn("温区画面", "".join(blocked.hmi_references))
        self.assertIn("报警策略", blocked.hmi_references)
        self.assertEqual(blocked.cleanup_mode, "review_only")

    def test_system_variables_and_unverified_orphans_are_not_candidates(self):
        variables = [HmiVariableRecord(name, n, 2, is_system=n == 1)
                     for n, name in enumerate(("$Sys", "内置", "!Clock", "@Status",
                                               "设备_通讯状态", "设备_通信状态", "NoScan", "Used"))]
        refs = {v.var_name.casefold(): _report(v) for v in variables[:-2]}
        refs["used"] = _report(variables[-1], external_references=["配方"])
        items = reconcile([], [], variables, refs).items
        self.assertEqual({i.variable.var_name for i in items}, {"!Clock", "@Status", "设备_通讯状态", "设备_通信状态"})

    def test_ambiguous_rename_never_becomes_two_automatic_adds(self):
        ch, var = _bound(_plc("Pump0", comment="泵"), 10)
        plan = reconcile([_plc("Pump1", comment="泵"), _plc("Pump2", comment="泵")],
                         [ch], [var], {var.var_name.casefold(): _report(var)})
        self.assertEqual(plan.summary["by_action"], {"PLC_DELETED_CHANNEL": 1, "PLC_ONLY_NEW": 2})
        self.assertEqual(plan.summary["require_confirm_count"], 3)
        self.assertEqual(plan.items[0].cleanup_mode, "review_only")

    def test_rename_needs_same_container_and_concrete_clue_preserves_lock(self):
        ch, var = _bound(_plc("Set01"), 11, locked=True)
        tag = replace(_plc("Set02"), db_bit_offset=0)
        self.assertNotIn("PLC_RENAMED_IN_HMI", reconcile([tag], [ch], [var]).summary["by_action"])
        ch.db_bit_offset = 0
        [item] = reconcile([tag], [ch], [var]).items
        self.assertEqual(item.action, "PLC_RENAMED_IN_HMI")
        self.assertEqual(item.rename_modes, ("keep_hmi_alias",))
        self.assertEqual(item.execution_tier, "require_confirm")
        foreign = replace(_plc("Set02", container="Other"), db_bit_offset=0)
        self.assertNotIn("PLC_RENAMED_IN_HMI", reconcile([foreign], [ch], [var]).summary["by_action"])

    def test_type_access_length_direction_and_binding_disagreements(self):
        tag = _plc("T")
        ch, var = _bound(tag, 3)
        for changes in (dict(access="RO"), dict(access="", rw_dir=0),
                        dict(canonical_type="UInt16"), dict(mcgs_kind=3),
                        dict(hmi_var_id=4), dict(hmi_var_name="OTHER")):
            with self.subTest(changes=changes):
                plan = reconcile([tag], [replace(ch, **changes)], [var])
                self.assertEqual(plan.summary["by_action"], {"TYPE_OR_ACCESS_MISMATCH": 1})
                self.assertEqual(build_adopted_mappings(plan), [])
        text = replace(tag, canonical_type="String", mcgs_kind=3, string_length=40)
        channel, variable = _bound(text, 6)
        [item] = reconcile([text], [replace(channel, string_length=20)], [variable]).items
        self.assertEqual(item.action, "TYPE_OR_ACCESS_MISMATCH")

    def test_duplicate_input_identity_rejected(self):
        tag = _plc("Temp")
        _, var = _bound(tag, 8)
        with self.assertRaises(ValueError):
            reconcile([tag, _plc("TEMP")], [], [])
        with self.assertRaises(ValueError):
            reconcile([], [], [var, replace(var, var_name="另一变量")])
        [item] = reconcile([tag], [], []).items
        with self.assertRaises(ValueError):
            ReconcilePlan(items=[item, item])


class CleanupCase(unittest.TestCase):
    def setUp(self):
        WORK.mkdir(parents=True, exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=WORK)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.bridge = McgsStuCleanupBridge(work_root=self.work)
        self.project = self.work / "working.MCS"
        self.sidecar = Path(str(self.project) + ".bak")
        self.binding = BindingConfig(hmi_device="设备0", hmi_project_path=str(self.project), hmi_mode="offline_mcs")

    def backup(self):
        return create_backup(self.project, self.work / "backups")


@unittest.skipUnless(native_enabled() and S7_SOURCE.is_file() and FT_SOURCE.is_file()
                     and R8_REFERENCED and R8_ORPHAN and FREETAG_VARIABLE,
                     "配置实物副本及 PLCMCGSSYNC_TEST_{R8_REFERENCED,R8_ORPHAN,FREETAG_VARIABLE} 后启用")
class PlantCleanupTests(CleanupCase):
    def _copy(self, source):
        before = _sha(source)
        shutil.copy2(source, self.project)
        shutil.copyfile(self.project, self.sidecar)
        self.assertEqual(_sha(self.project), before)
        self.assertEqual(_sha(self.sidecar), before)
        return before

    def _proof(self, result, counts, fields):
        self.assertFalse(result["simulated"] or result["native_compile_verified"])
        self.assertTrue(all(result["proofs"][k] is True for k in PROOFS))
        for k in ("independent_readback", "preflight_passed", "references_rechecked", "committed",
                  "published", "peer_unchanged", "variable_ids_unchanged", "all_unlisted_fields_unchanged",
                  "all_written_values_reread_equal", "all_original_rows_preserved"):
            self.assertIs(result[k], True, k)
        self.assertEqual(result["table_count"], 12)
        self.assertEqual((result["channel_count"], result["variable_count"]), counts)
        self.assertEqual((result["unchanged_channel_bindings"], result["unchanged_variable_records"]), counts)
        self.assertEqual({(d["table"], d["field"]) for d in result["changes"]}, fields)
        self.assertEqual(_sha(self.project), result["project_sha256"])
        self.assertNotEqual(result["project_sha256"], result["source_sha256"])

    def _rollback(self, binding, snapshot, result):
        restored = self.bridge.rollback(binding, snapshot, expected_sha256=result["project_sha256"])
        self.assertEqual(_sha(self.project), snapshot["source_sha256"])
        self.assertEqual(_sha(self.sidecar), snapshot["bak_sha256"])
        self.assertEqual(restored["sha256"], result["source_sha256"])
        result["restored_sha256"] = restored["sha256"]
        result["restored_bak_sha256"] = _sha(self.sidecar)

    @staticmethod
    def _tag(ch):
        return CanonicalTagIR(platform="tia_portal", canonical_key=ch.canonical_key,
                              symbolic_path=ch.symbolic_path, hmi_channel_path=ch.hmi_channel_path,
                              mcgs_kind=ch.mcgs_kind, canonical_type=ch.canonical_type, access=ch.access,
                              comment=ch.comment, external_accessible=True, external_visible=True,
                              external_writable=True)

    def _s7(self, evidence):
        b = self.binding
        if __package__:
            from .test_driver_registry import r8_dual_fixture
        else:
            from test_driver_registry import r8_dual_fixture
        fixture = r8_dual_fixture(self.work)
        evidence["synthetic_smart200_peer"] = fixture != S7_SOURCE
        original = self._copy(fixture)
        alias = "设备0_PLC_Tags_默认变量表_Q13_7"
        consumer = R8_REFERENCED
        orphan_name = R8_ORPHAN
        inv = self.bridge.read_offline(b, reference_names=[alias, consumer, orphan_name])
        evidence["s7_initial"] = inv.receipt
        evidence["targeted_static_scan"] = inv.reference_map
        self.assertEqual(inv.receipt["project_sha256"], original)
        self.assertEqual((len(inv.channels), len(inv.variables)), (7329, 8239))
        self.assertEqual(inv.receipt["peer_channels"], 8)
        by_name = {v.var_name: v for v in inv.variables}
        path = "PLC.Tags.默认变量表.Q13_7"
        channels = {c.hmi_channel_path: c for c in inv.channels}
        target = channels[path]
        self.assertEqual((target.hmi_var_name, target.hmi_var_id), (alias, 7332))
        q = by_name[alias]
        # Detached counterpart to the real equipment catalogue, omitting only this PLC tag.
        tags = [self._tag(c) for c in inv.channels if c != target]
        plan = reconcile(tags, inv.channels, inv.variables, inv.reference_map)
        evidence["simulated_plc_removal"] = plan.summary
        self.assertEqual(len(build_adopted_mappings(plan)), 7328)
        deletion, = [i for i in plan.items if i.action == "PLC_DELETED_CHANNEL"]
        self.assertEqual(deletion.cleanup_mode, "delete_channel_and_variable")
        orphan, = [i for i in plan.items if i.action == "ORPHAN_HMI_VARIABLE"]
        self.assertEqual(orphan.variable.var_name, orphan_name)
        self.assertTrue(inv.reference_map[consumer.casefold()]["external_references"])
        self.assertFalse(by_name[consumer].bound_channels)
        backup = self.backup()
        args = dict(reference_map=inv.reference_map, expected_sha256=original, backup=backup, dry_run=False)
        # In R8 this HMI variable is local, not a PLC channel. It has multiple consumers.
        with self.assertRaisesRegex(ValueError, "引用"):
            self.bridge.delete_orphan_variable(b, by_name[consumer], **args)
        self.assertEqual(_sha(self.project), original)
        bad = {consumer.casefold(): dict(inv.reference_map[consumer.casefold()], external_references=[])}
        with self.assertRaisesRegex(RuntimeError, "引用"):
            self.bridge.delete_orphan_variable(b, by_name[consumer], **{**args, "reference_map": bad})
        self.assertEqual(_sha(self.project), original)
        evidence["blocked"] = dict(name=consumer, var_id=by_name[consumer].var_id, business_reference=True,
                                   forged_zero_report_blocked=True, before_sha256=original,
                                   after_sha256=_sha(self.project), table_count=inv.receipt["table_count"])
        preview = self.bridge.execute_offline(b, [deletion], reference_map=inv.reference_map,
                                              expected_sha256=original)
        self.assertFalse(preview["committed"])
        self.assertEqual(_sha(self.project), original)
        result = self.bridge.execute_offline(b, [deletion], **args)
        self._proof(result, (7328, 8238), {("System", "lbContext"), ("WndDevice", "lbObjects")})
        self.assertEqual(result["removed_var_ids"], [q.var_id])
        self.assertEqual(result["removed_paths"], [path])
        self.assertEqual(result["peer_sha256"], inv.receipt["peer_sha256"])
        evidence["s7_delete"] = result
        # The deleted channel freed a real Bool leaf of the same PLC tag table.
        # Q13_6 -> Q13_7 simulates the approved path change; no driver tree is invented.
        old_path = "PLC.Tags.默认变量表.Q13_6"
        old_alias = channels[old_path].hmi_var_name
        post = self.bridge.read_offline(b, reference_names=[old_alias])
        self.assertEqual({c.hmi_channel_path: c for c in post.channels},
                         {k: v for k, v in channels.items() if k != path})
        self.assertEqual(post.variables, [v for v in inv.variables if v != q])
        old = next(c for c in post.channels if c.hmi_channel_path == old_path)
        old_var = next(v for v in post.variables if v.var_name == old_alias)
        intermediate = self.backup()
        change = self.bridge.rebind_channel_path(
            b, old, old_var, self._tag(target), reference_map=post.reference_map, rename_mode="keep_hmi_alias",
            expected_sha256=result["project_sha256"], backup=intermediate, dry_run=False)
        self._proof(change, (7328, 8238), {("WndDevice", "lbObjects")})
        self.assertEqual(change["objdata_sha256"], post.receipt["objdata_sha256"])
        moved = self.bridge.read_offline(b)
        ch = next(c for c in moved.channels if c.hmi_channel_path == path)
        self.assertEqual((ch.hmi_var_id, ch.hmi_var_name), (old.hmi_var_id, old_alias))
        self.assertNotIn(old_path, {c.hmi_channel_path for c in moved.channels})
        change.update(preserved_alias=old_alias, preserved_var_id=old.hmi_var_id)
        evidence["s7_rebind"] = change
        self._rollback(b, intermediate, change)
        self._rollback(b, backup, result)
        zombie = self.backup()
        cleaned = self.bridge.execute_offline(b, [orphan], **{**args, "backup": zombie})
        self._proof(cleaned, (7329, 8238), {("System", "lbContext")})
        self.assertEqual(cleaned["wnddevice_sha256"], inv.receipt["wnddevice_sha256"])
        self.assertEqual(cleaned["removed_var_ids"], [by_name[orphan_name].var_id])
        evidence["orphan_delete"] = cleaned
        self._rollback(b, zombie, cleaned)
        self.assertEqual(_sha(self.project), original)

    def _ft(self, evidence):
        b = replace(self.binding, plc_platform="inovance_ifa", hmi_mode="offline_mcs")
        original = self._copy(FT_SOURCE)
        name = FREETAG_VARIABLE
        inv = self.bridge.read_offline(b, reference_names=[name])
        evidence["ft_initial"] = inv.receipt
        evidence["ft_static_scan"] = inv.reference_map
        self.assertEqual((len(inv.channels), len(inv.variables)), (1264, 1813))
        ch = next(c for c in inv.channels if c.hmi_var_name == name)
        var = next(v for v in inv.variables if v.var_name == name)
        backup = self.backup()
        result = self.bridge.delete_channel_and_variable(
            b, ch, var, reference_map=inv.reference_map, expected_sha256=original,
            backup=backup, dry_run=False)
        self._proof(result, (1263, 1812), {("System", "lbContext"), ("WndDevice", "lbObjects")})
        self.assertEqual(result["removed_var_ids"], [var.var_id])
        evidence["ft_delete"] = result
        self._rollback(b, backup, result)

        # Re-export this very device tree. Rename one scalar in the detached XML only.
        from engine.adapters.hmi.mcgs_stu_freetag import _ps, _run
        base = _run([*_ps(SKILL), "baseline", "-Project", self.project,
                     "-Out", self.work / "ft-tree"], cwd=self.work)
        self.assertEqual(base["sha256"], original)
        xml = self.work / "renamed.xml"
        prefix, sep, leaf = ch.symbolic_path.rpartition(".")
        self.assertTrue(sep and leaf)
        replacement = "TestScalar"
        code = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import native_tool as native
import mcs_device_freetag as ft
raw = native.Export(sys.argv[2]).blob("WndDevice", "1", "lbObjects")
doc = ft.WndDeviceArchive.parse(raw)
text = ft.export_symbolconfiguration_xml(doc.type_tree)
leaf, replacement = sys.argv[4:6]
assert text.count(leaf) == 1 and replacement not in text
Path(sys.argv[3]).write_text(text.replace(leaf, replacement), encoding="utf-8")
"""
        subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(SKILL / "scripts"),
                        base["export_directory"], str(xml), leaf, replacement], cwd=self.work, check=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        new_path = prefix + "." + replacement
        new_tag = CanonicalTagIR(platform="inovance_ifa", canonical_key="ifa::" + new_path,
                                 symbolic_path=new_path, mcgs_kind=2, canonical_type="Float32", access="RW",
                                 external_accessible=True, external_visible=True, external_writable=True)
        snapshot = self.backup()
        changed = self.bridge.rebind_channel_path(b, ch, var, new_tag, reference_map=inv.reference_map,
                                                  expected_sha256=original, xml_path=xml, backup=snapshot,
                                                  dry_run=False, rename_mode="keep_hmi_alias")
        self._proof(changed, (1264, 1813), {("WndDevice", "lbObjects")})
        self.assertEqual(changed["objdata_sha256"], inv.receipt["objdata_sha256"])
        current = self.bridge.read_offline(b)
        new = next(c for c in current.channels if c.symbolic_path == new_path)
        self.assertEqual((new.hmi_var_id, new.hmi_var_name), (var.var_id, var.var_name))
        changed.update(preserved_var_id=var.var_id, preserved_alias=var.var_name,
                       symbol_origin="detached XML re-exported from same FreeTag device", xml_sha256=_sha(xml))
        evidence["ft_rebind"] = changed
        self._rollback(b, snapshot, changed)

    def test_isolated_s7_and_freetag_transactions(self):
        sources = {"s7": S7_SOURCE, "ft": FT_SOURCE}
        before = {k: _sha(v) for k, v in sources.items()}
        evidence = dict(source_before_sha256=before, native_compile_verified=False, gui_launched=False,
                        source_unchanged=False, sidecar="created on isolated copy", live_online_tested=False)
        try:
            self._s7(evidence)
            self._ft(evidence)
        finally:
            evidence["source_after_sha256"] = {k: _sha(v) for k, v in sources.items()}
            self.assertEqual(evidence["source_after_sha256"], before)
        evidence.update(source_unchanged=True, ok=True, checked_at=utc_now())
        pending = self.work / "done.json"
        pending.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(pending, WORK / "trackm_reconcile_evidence.json")


class CleanupGuardTests(CleanupCase):
    def setUp(self):
        super().setUp()
        self.project.write_bytes(b"fixture")
        self.ch, self.var = _bound(_plc("Old"), 15)
        self.ref = {self.var.var_name.casefold(): _report(self.var)}
        self.args = dict(reference_map=self.ref, expected_sha256=_sha(self.project))
        self.bridge._stage = Mock(side_effect=AssertionError("unexpected transaction"))

    def test_adoption_persists_real_alias_and_next_diff_only_updates_comment(self):
        tag = _plc("Old", comment="PLC 侧更新")
        ch = replace(self.ch, comment="现有注释", alias_locked=True)
        var = replace(self.var, comment=ch.comment)
        plan = reconcile([tag], [ch], [var])
        db = RegistryDB(self.work / "registry.sqlite")
        self.addCleanup(db.close)
        binding = db.save_binding(self.binding)
        db.save_mappings(binding.binding_id, build_adopted_mappings(plan))
        baseline = db.list_mappings(binding.binding_id)
        self.assertEqual((baseline[0].hmi_var_name, baseline[0].hmi_var_id, baseline[0].alias_locked),
                         (var.var_name, var.var_id, True))
        self.assertEqual([i.action for i in build_plan(baseline, [tag], [ch]).items], ["UPDATE_METADATA"])

    def test_revocation_versus_filtered_and_generic_spare_comment(self):
        old = _plc("Old", comment="备用")
        ch = replace(self.ch, comment=old.comment)
        revoked, = reconcile([replace(old, external_visible=False)], [ch], [self.var], self.ref).items
        self.assertEqual(revoked.cleanup_mode, "delete_channel_and_variable")
        filtered, = reconcile([replace(old, eligibility="excluded")], [ch], [self.var], self.ref).items
        self.assertEqual(filtered.action, ReconcileAction.TYPE_OR_ACCESS_MISMATCH)
        plan = reconcile([_plc("New", comment="备用")], [ch], [self.var], self.ref)
        self.assertNotIn("PLC_RENAMED_IN_HMI", plan.summary["by_action"])
        self.assertTrue(all(i.execution_tier == "require_confirm" for i in plan.items))
        self.assertEqual(plan.items[0].cleanup_mode, "review_only")

    def test_unverified_or_referenced_deletion_never_reaches_ace(self):
        for record in [None, _report(self.var, scan_complete=False),
                       _report(self.var, uncovered_areas=["脚本"]), _report(self.var, is_system=True),
                       _report(self.var, external_references=["报警记录"]),
                       _report(self.var, project_sha256="different"),
                       _report(self.var, device_channels=["other"])]:
            self.ref[self.var.var_name.casefold()] = record
            with self.assertRaises(ValueError):
                self.bridge.delete_channel_and_variable(self.binding, self.ch, self.var, **self.args)
        self.bridge._stage.assert_not_called()

    def test_no_missing_or_corrupt_backup(self):
        self.sidecar.write_bytes(b"sidecar")
        snap = self.backup()
        Path(snap["bak_path"]).write_bytes(b"invalid")
        for backup in (None, snap):
            with self.assertRaises(ValueError):
                self.bridge.delete_channel_and_variable(self.binding, self.ch, self.var,
                                                        **self.args, dry_run=False, backup=backup)
        self.bridge._stage.assert_not_called()

    def test_orphan_with_links_requires_verified_project_hash(self):
        with self.assertRaises(ValueError):
            self.bridge.delete_orphan_variable(self.binding, self.var, **self.args)
        with self.assertRaises(ValueError):
            self.bridge.delete_channel_and_variable(self.binding, replace(self.ch, hmi_var_id=23),
                                                    self.var, **self.args)
        with self.assertRaises(ValueError):
            self.bridge.delete_channel_and_variable(self.binding, self.ch, self.var,
                                                    reference_map=self.ref, expected_sha256="stale")

    def test_default_and_explicit_cascade_require_digest_bound_reference_evidence(self):
        ch = replace(self.ch, comment="温度")
        [item] = reconcile([_plc("New", comment="温度")], [ch], [self.var], self.ref).items
        self.assertEqual(item.action, ReconcileAction.PLC_RENAMED_IN_HMI)
        for modes in (None, {item.item_id: "cascade_rename"}):
            with self.assertRaises(ValueError):
                self.bridge.execute_offline(self.binding, [item], rename_modes=modes, **self.args)
        self.bridge._stage.assert_not_called()

    def test_no_duplicate_plan_or_invalid_execution_tier(self):
        [item] = reconcile([], [self.ch], [self.var], self.ref).items
        for selection in ([], [item, item], [replace(item, blocked_by_references=True)],
                          [replace(item, execution_tier="unknown")], [replace(item, cleanup_mode="review_only")]):
            with self.assertRaises(ValueError):
                self.bridge.execute_offline(self.binding, selection, **self.args)

    def test_invalid_proof_or_drifted_tables_rejected(self):
        info = dict(preflight_passed=True, committed=True, all_unlisted_fields_unchanged=True,
                    all_original_rows_preserved=True, all_written_values_reread_equal=True,
                    input_sha256="before", output_sha256="after")
        delta = dict(left_sha256="before", right_sha256="after", count=1,
                     changes=[dict(action="field_changed", table="System", key="ObjData", field="lbContext",
                                   before="one", after="two")])
        expected = {("System", "ObjData", "lbContext"): ("one", "two")}
        _verify_delta(info, delta, expected, "before", "after")
        for invalid in (dict(info, all_original_rows_preserved=False), dict(info, input_sha256="drift")):
            with self.assertRaises(ValueError):
                _verify_delta(invalid, delta, expected, "before", "after")
        delta["changes"][0]["table"] = "WndUser"
        with self.assertRaisesRegex(ValueError, "越界"):
            _verify_delta(info, delta, expected, "before", "after")

    def test_no_partial_four_proof(self):
        self.bridge._stage = Mock(return_value=dict(
            preflight_passed=True, references_rechecked=True, committed=False, dry_run=True,
            variable_ids_unchanged=True, peer_unchanged=True, proofs=dict.fromkeys(PROOFS[:-1], True)))
        with self.assertRaisesRegex(ValueError, "四重"):
            self.bridge.delete_channel_and_variable(self.binding, self.ch, self.var, **self.args)


class CascadeTests(CleanupCase):
    def setUp(self):
        super().setUp()
        self.project.write_bytes(b"initial")
        conn = self.work / "connection.json"
        conn.write_bytes(b"{}")
        self.binding = replace(self.binding, hmi_mode="online_stu", hmi_options={"connection": str(conn)})
        self.var = HmiVariableRecord("旧变量", 1813, 2)
        # The online rename phase receives the full alias from the approved
        # channel plan, including the device prefix and a >62-byte DB path.
        self.new = "设备0_PLC_Blocks_生产线_温区_0__实时设定温度_界面显示值"
        self.assertGreater(len(self.new.encode("utf-16-le")), 62)
        self.state = dict(target_linker="Obj.旧变量", first_reference_linker="", status=0)
        self.options = dict(expected_reference=self.state, expected_sha256=_sha(self.project),
                            dry_run=False, backup=self.backup())
        self.calls = []
        self.bridge.runner = self.reply
        self.fault = ""

    def reply(self, command, **kw):
        self.calls.append(command)
        response = dict(ok=True, op=StuBridge.NATIVE[command], engine_family="McgsStu",
                        process_id=100, thread_id=2, creation_filetime=31,
                        engine_sha256="a" * 64, engineering_delivery_scope_sha256="b" * 64,
                        project_path=str(self.project), application_project_path=str(self.project))
        spec = kw.get("spec")
        edges = ([dict(source=self.state["first_reference_linker"], target=self.state["target_linker"])]
                 if self.state["status"] else [])
        record = dict(name=self.new, native_id=self.var.var_id, native_type=2)
        if command == "data-reference-read":
            return dict(response, read_only=True, write_attempted=False,
                        before_reference=self.state, registered_incoming_edges=edges,
                        record=dict(record, name=self.var.var_name))
        if command == "compile":
            errors = int(self.fault == "compile" and self.calls.count(command) == 2)
            return dict(response, native_compile_verified=True, errors=errors)
        if command == "data-rename-referenced":
            self.assertEqual(spec["expected_reference"], self.state)
            if self.fault == "timeout":
                raise TimeoutError("missing receipt")
            return dict(response, read_only=False, write_attempted=True, status="applied_and_saved",
                        record=record, before_reference=self.state, registered_incoming_edges=edges,
                        after_reference=dict(self.state, target_linker="Obj." + self.new),
                        old_reference_after=dict(self.state, first_reference_linker="", status=0),
                        old_name=self.var.var_name, new_name=self.new, completed_count=1,
                        native_result_may_be_partial=False, complete_registered_graph_preserved=True,
                        data_module_saved=True, project_saved=True, root_save_verified=True,
                        unselected_native_records_verified=self.fault != "other_record",
                        original_active_view_preserved=True)
        if command == "project-save":
            self.assertEqual(spec, dict(save_device=True, save_data=True))
            self.project.write_bytes(b"saved-fixture")
            return dict(response, status="project_saved", project_saved=True, device_module_saved=True,
                        data_module_saved=True, device_dirty_after=False, data_dirty_after=False,
                        root_dirty_after=self.fault == "dirty")
        self.assertEqual(command, "data-catalog")
        if "data-rename-referenced" not in self.calls:
            record["name"] = self.var.var_name
            return dict(response, read_only=True, write_attempted=False, data_count=1,
                        data_module_dirty=0, offset=0, next_offset=None, records=[dict(record, index=0)])
        if self.fault == "renumber":
            record["native_id"] = 1820
        return dict(response, read_only=True, write_attempted=False, data_count=1, data_module_dirty=0,
                    offset=0, next_offset=None, records=[dict(record, index=0)])

    def run_rename(self, **overrides):
        return self.bridge.cascade_rename_online(self.binding, self.var, self.new,
                                                 **{**self.options, **overrides})

    def test_read_only_preview_no_write(self):
        result = self.run_rename(dry_run=True, backup=None)
        self.assertFalse(result["committed"])
        self.assertEqual(self.calls, ["data-reference-read"])

    def test_no_locked_or_changed_reference(self):
        with self.assertRaises(ValueError):
            self.run_rename(alias_locked=True)
        with self.assertRaises(ValueError):
            self.run_rename(expected_reference=dict(self.state, status=2))
        self.assertNotIn("data-rename-referenced", self.calls)

    def test_status_and_control_characters_are_rejected_before_native_request(self):
        original, name = self.var, self.new
        for variable, alias in [(replace(original, var_name="$状态"), name),
                                (original, name + "\n标签")]:
            self.var, self.new = variable, alias
            with self.assertRaisesRegex(ValueError, "新变量名无效"):
                self.run_rename(dry_run=True)
        self.assertEqual(self.calls, [])

    def test_cascade_preserves_id_and_checks_native_graph_then_saves(self):
        self.state.update(status=1, first_reference_linker="Prog.单策略")
        consumer = dict(block_id=7, block_name="单策略", row_index=2, source_sha256_utf16le="c" * 64)
        result = self.run_rename(expected_consumer=consumer)
        self.assertTrue(result["committed"] and result["mocked"])
        self.assertFalse(result["native_compile_verified"] or result["simulated"])
        self.assertEqual((result["var_id"], result["errors"]), (1813, 0))
        self.assertEqual(self.calls, ["data-reference-read", "data-catalog", "data-reference-read", "compile",
                                      "data-rename-referenced", "compile", "project-save", "data-catalog"])

    def test_uncertain_rename_never_replayed(self):
        self.fault = "timeout"
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            self.run_rename()
        with self.assertRaisesRegex(ValueError, "禁止重放"):
            self.run_rename()
        self.assertEqual(self.calls.count("data-rename-referenced"), 1)
        self.assertFalse(self.bridge.last_receipt["automatic_retry"])

    def test_no_save_if_post_rename_f4_failed(self):
        self.fault = "compile"
        with self.assertRaises(RuntimeError):
            self.run_rename()
        self.assertNotIn("project-save", self.calls)

    def test_no_ledger_update_if_id_changed_after_save(self):
        self.fault = "renumber"
        with self.assertRaisesRegex(RuntimeError, "身份"):
            self.run_rename()
        self.assertFalse(self.bridge.last_receipt["committed"])

    @unittest.skipUnless((SKILL / "scripts/stu_native_client.py").is_file(), "需要只读 Stu CLI 解析器")
    def test_local_cli_parse_no_connection_no_gui(self):
        session = StuBridge.from_binding(self.binding, runner=self.reply, work_dir=self.work)
        commands = []
        for op in ("data-reference-read", "data-rename-referenced", "compile", "project-save", "data-catalog"):
            cmd = session.build_command(op, self.work, spec=None if op == "compile" else {"name": "旧变量"})
            self.assertEqual(cmd[cmd.index("--family") + 1], "stu")
            commands.append(cmd[cmd.index("--connection"):] + ["--id", "mock-request"])
        # Stop at the parser boundary, before Connection.read, bind or queue.submit.
        script = """
import argparse, json, sys
sys.path.insert(0, sys.argv[1])
import stu_native_client as client
class Parsed(Exception): pass
orig = argparse.ArgumentParser.parse_args
def capture(self, argv):
    args = orig(self, argv)
    raise Parsed(args.command)
argparse.ArgumentParser.parse_args = capture
for cmd in json.load(sys.stdin):
    try:
        client.main(cmd)
    except Parsed as e:
        assert str(e) in cmd
    else:
        raise AssertionError("missing argparse interception")
"""
        proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", script, str(SKILL / "scripts")],
                              input=json.dumps(commands), cwd=self.work, capture_output=True,
                              encoding="utf-8", errors="replace",
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.calls)


if __name__ == "__main__":
    unittest.main()
