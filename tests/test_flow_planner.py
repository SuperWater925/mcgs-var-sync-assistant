"""§6.8 planning from complete PLC, channel, ObjData and usage snapshots."""
from dataclasses import replace
import unittest

from engine.core.reconciler import (HmiVariableRecord, business_scanned, linked_channel_paths,
                                    validate_cleanup_references)
from engine.core.unified import plan_inventory
from engine.ir.models import BindingConfig, CanonicalTagIR, HmiChannelSnapshot


def point(name, **changes):
    path = "DB." + name
    return CanonicalTagIR(canonical_key="tia::" + path, symbolic_path=path, container_name="DB",
                          container_kind="global_db", mcgs_kind=2, canonical_type="Int16",
                          access="RW", external_visible=True, external_accessible=True,
                          external_writable=True, **changes)


def channel(tag, ident=10, name="旧名"):
    return HmiChannelSnapshot(canonical_key=tag.canonical_key, symbolic_path=tag.symbolic_path,
                              hmi_channel_path="PLC.Blocks." + tag.symbolic_path, hmi_var_name=name,
                              hmi_var_id=ident, mcgs_kind=tag.mcgs_kind, canonical_type=tag.canonical_type,
                              comment=tag.comment, rw_dir=2, access=tag.access, references=None)


def report(var, **changes):
    return dict(var_name=var.var_name, var_id=var.var_id, is_system=False,
                scan_complete=False, uncovered_areas=["SecurityGroup:protected", "SecurityUser:protected"],
                device_channels=list(var.bound_channels), external_references=[]) | changes


class FlowPlannerTests(unittest.TestCase):
    def setUp(self):
        self.b = BindingConfig(hmi_device="设备0", hmi_mode="offline_mcs", plc_cpu="PLC")
        self.tag = point("原点", db_bit_offset=32)
        self.ch = channel(self.tag)
        self.var = HmiVariableRecord("旧名", 10, 2, bound_channels=(self.ch.hmi_channel_path,))
        self.old = replace(self.tag, hmi_var_name="旧名", hmi_var_id=10,
                           hmi_channel_path=self.ch.hmi_channel_path)

    def test_live_device_edits_override_the_entire_historical_target(self):
        for expected, tags, change in (
                ("DELETE", [], dict(comment="测试注释_温度设定", mcgs_kind=1, canonical_type="Bool", access="RO", rw_dir=0)),
                ("UPDATE_METADATA", [self.tag], dict(comment="测试注释_温度设定")),
                ("UPDATE_TYPE", [self.tag], dict(canonical_type="Float32")),
                ("UPDATE_TYPE", [self.tag], dict(mcgs_kind=1, canonical_type="Bool")),
                ("UPDATE_ACCESS", [self.tag], dict(access="RO", rw_dir=0)),
                ("RENAME_CANDIDATE", [point("新点", db_bit_offset=32)], {}),
                (None, [self.tag], {})):
            with self.subTest(change=change, expected=expected):
                ch = replace(self.ch, hmi_var_id=21, hmi_var_name="手动改名", **change)
                var = replace(self.var, var_name=ch.hmi_var_name, var_id=21,
                              mcgs_kind=ch.mcgs_kind, comment=ch.comment)
                refresh = []
                plan, _ = plan_inventory(self.b, "live", [self.old], tags, [ch], [var],
                                         {var.var_name: report(var)}, refresh=refresh)
                saved, = refresh
                self.assertEqual((saved.hmi_var_id, saved.hmi_var_name, saved.comment, saved.canonical_type,
                                  saved.mcgs_kind, saved.access, saved.rw_dir),
                                 (21, "手动改名", ch.comment, ch.canonical_type, ch.mcgs_kind, ch.access, ch.rw_dir))
                if expected:
                    item, = plan.items
                    self.assertEqual((item.action, item.execution_tier, item.hmi_var_id, item.hmi_var_name),
                                     (expected, "auto_apply", 21, "手动改名"))
                    self.assertEqual(item.old_tag.comment, ch.comment)
                else:
                    self.assertFalse(plan.items)

    def test_swapped_native_ids_do_not_transfer_locks_or_references(self):
        a, b = self.tag, point("另一个点")
        other = channel(b, 11, "另一个名字")
        old = [replace(self.old, alias_locked=True),
               replace(b, hmi_var_name=other.hmi_var_name, hmi_channel_path=other.hmi_channel_path, hmi_var_id=11)]
        channels = [replace(other, hmi_var_id=10), replace(self.ch, hmi_var_id=11)]
        variables = [HmiVariableRecord(c.hmi_var_name, c.hmi_var_id, 2, bound_channels=(c.hmi_channel_path,))
                     for c in channels]
        refs = {v.var_name: report(v, external_references=["画面1"] if v.var_id == 11 else [])
                for v in variables}
        refresh = []
        plan, _ = plan_inventory(self.b, "swap", old, [], channels, variables, refs, refresh=refresh)
        self.assertEqual({t.canonical_key: (t.hmi_var_id, t.alias_locked) for t in refresh},
                         {a.canonical_key: (11, True), b.canonical_key: (10, False)})
        self.assertEqual({i.hmi_var_id: (i.action, i.execution_tier, i.hmi_references) for i in plan.items},
                         {11: ("DELETE", "require_confirm", ["画面1"]), 10: ("DELETE", "auto_apply", [])})

    def test_whole_option_a_change_set_and_option_b(self):
        old = [point("删除"), point("撤权"), self.tag, point("改类型"), point("权限"), point("改注释")]
        tags = [replace(old[1], external_visible=False), point("新点", db_bit_offset=32),
                replace(old[3], canonical_type="Bool", mcgs_kind=1),
                replace(old[4], access="RO", external_writable=False),
                replace(old[5], comment="新注释"), point("增加")]
        channels = [channel(t, n, "旧名" + str(n)) for n, t in enumerate(old, 10)]
        variables = [HmiVariableRecord(c.hmi_var_name, c.hmi_var_id, 2, bound_channels=(c.hmi_channel_path,))
                     for c in channels] + [HmiVariableRecord("孤儿", 98, 1)]
        baseline = [replace(t, hmi_var_name=c.hmi_var_name, hmi_var_id=c.hmi_var_id,
                            hmi_channel_path=c.hmi_channel_path, rw_dir=2) for t, c in zip(old, channels)]
        refs = {v.var_name: report(v) for v in variables}
        for policy, tier in (("option_a", "auto_apply"), ("option_b", "require_confirm")):
            with self.subTest(policy=policy):
                plan, _ = plan_inventory(replace(self.b, sync_policy=policy), "r", baseline,
                                         tags, channels, variables, refs)
                self.assertEqual(plan.summary["total_items"], 8)
                self.assertEqual(set(plan.summary["by_action"]), {
                    "ADD", "DELETE", "VISIBILITY_REVOKED", "RENAME_CANDIDATE", "UPDATE_TYPE",
                    "UPDATE_ACCESS", "UPDATE_METADATA", "ORPHAN_HMI_VARIABLE"})
                for i in plan.items:
                    self.assertEqual(i.execution_tier, tier, i.reason)
                    self.assertEqual(i.hmi_references, [])
                rename, = [i for i in plan.items if i.action == "RENAME_CANDIDATE"]
                self.assertEqual((rename.hmi_var_id, rename.hmi_var_name), (12, "旧名12"))
                self.assertIn("设备0_PLC_Blocks_DB_新点", rename.reason)

    def test_rename_chain_requires_the_other_owner_to_vacate_its_name(self):
        from engine.core.naming import planned_name
        b = replace(self.b, hmi_mode="online_stu")
        before = [point("OldAA", db_bit_offset=8), point("OldBB", db_bit_offset=32)]
        after = [point("NextAA", db_bit_offset=8), point("NextBB", db_bit_offset=32)]
        channels = [channel(before[0], 5, "old"), channel(before[1], 6, planned_name(b, after[0]))]
        variables = [HmiVariableRecord(c.hmi_var_name, c.hmi_var_id, 2, bound_channels=(c.hmi_channel_path,))
                     for c in channels]
        tags = [replace(t, hmi_var_name=c.hmi_var_name, hmi_var_id=c.hmi_var_id, hmi_channel_path=c.hmi_channel_path)
                for t, c in zip(before, channels)]
        refs = {v.var_name.casefold(): report(v) for v in variables}
        items = plan_inventory(b, "chain", tags, after, channels, variables, refs)[0].items
        self.assertEqual([(i.action.value, i.execution_tier) for i in items], [("RENAME_CANDIDATE", "auto_apply")] * 2)
        refs[variables[1].var_name.casefold()]["external_references"] = ["画面1"]
        blocked = plan_inventory(b, "ref", tags, after, channels, variables, refs)[0].items
        self.assertTrue(all(i.execution_tier == "require_confirm" for i in blocked))
        self.assertEqual(blocked[0].cleanup_mode, "cascade_conflict")

    def test_business_hits_block_removals_but_allow_identity_preserving_edits(self):
        for tags in ([], [point("新点", db_bit_offset=32)], [replace(self.tag, comment="新注释")],
                     [replace(self.tag, access="RO", external_writable=False)],
                     [replace(self.tag, external_accessible=False)],
                     [replace(self.tag, canonical_type="Bool", mcgs_kind=1)]):
            with self.subTest(tags=tags):
                ref = report(self.var, external_references=["画面/输入框"])
                plan, _ = plan_inventory(self.b, "r", [self.old], tags, [self.ch], [self.var], {"旧名": ref})
                item, = plan.items
                preserving = item.action.value in ("UPDATE_METADATA", "UPDATE_ACCESS")
                self.assertEqual(item.execution_tier, "auto_apply" if preserving else "require_confirm")
                self.assertEqual(item.hmi_references, ["画面/输入框"])
                self.assertEqual(item.blocked_by_references, not preserving)

    def test_manual_override_cannot_override_object_or_device_identity(self):
        ch = replace(self.ch, references=["策略/变量"])
        hit = report(self.var, uncovered_areas=["脚本"], external_references=["主画面"])
        with self.assertRaises(ValueError):
            validate_cleanup_references(self.var, ch, hit)
        paths = linked_channel_paths(self.var, [ch], manual=True)
        validate_cleanup_references(self.var, ch, hit, linked_paths=paths, manual=True)
        for bad in [dict(var_id=11), dict(var_name="同名"), dict(is_system=True),
                    dict(device_channels=[dict(path=paths[0], driver_id="unknown")]),
                    dict(device_channels=[dict(path=paths[0], editable=False)]),
                    dict(device_channels=["设备1:通讯状态"]), dict(device_channels=[*paths, "其他"])]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_cleanup_references(self.var, ch, hit | bad, linked_paths=paths, manual=True)
        for name in ("InputSTime", "InputETime", "InputUser1", "INPUTUSER2", "设备0_通讯状态"):
            var = HmiVariableRecord(name, 31, 2)
            with self.subTest(name=name):
                validate_cleanup_references(var, None, report(var), manual=True)
            with self.assertRaises(ValueError):
                validate_cleanup_references(replace(var, is_system=True), None, report(var), manual=True)

    def test_incomplete_or_missing_evidence_and_explicit_alias_lock(self):
        self.assertTrue(business_scanned(report(self.var)))
        for gaps in ([], ["SecurityUser:protected", "WndControl:decode"], ["WndDevice:missing"],
                     ["未核验全部设备通道"], None):
            bad = report(self.var, uncovered_areas=gaps)
            self.assertFalse(business_scanned(bad))
            for refs in ({"旧名": bad}, None):
                plan, _ = plan_inventory(self.b, "r", [self.old], [], [self.ch], [self.var], refs)
                item, = plan.items
                self.assertEqual(item.execution_tier, "require_confirm")
        plan, _ = plan_inventory(self.b, "r", [replace(self.old, alias_locked=True)],
                                 [point("新点", db_bit_offset=32)], [self.ch], [self.var],
                                 {"旧名": report(self.var)})
        item, = plan.items
        self.assertTrue(item.alias_locked)
        self.assertEqual(item.execution_tier, "auto_apply")

    def test_detached_historical_variable_is_distinct_from_a_pure_local_variable(self):
        orphan = replace(self.var, bound_channels=())
        local = HmiVariableRecord("本地变量", 13, 1)
        for hit in ([], ["画面/温控"]):
            refs = {v.var_name: report(v, external_references=hit, uncovered_areas=["策略"])
                    for v in (orphan, local)}
            plan, _ = plan_inventory(self.b, "r", [self.old], [], [], [orphan, local], refs)
            item, = plan.items
            self.assertEqual((item.action, item.hmi_var_id, item.execution_tier),
                             ("ORPHAN_HMI_VARIABLE", 10, "require_confirm"))
            self.assertEqual(item.hmi_references, hit or None)

    def test_verified_reimport_refreshes_identity_and_respects_locks(self):
        prior = replace(self.old, hmi_var_id=44, hmi_var_name="旧台账")
        for baseline in ([], [prior], [replace(self.old, hmi_var_id=11, alias_locked=True)]):
            plan, adopted = plan_inventory(self.b, "r", baseline, [self.tag], [self.ch], [self.var], {})
            self.assertEqual(plan.items, [])
            row, = adopted
            self.assertEqual((row.hmi_var_id, row.hmi_var_name), (10, "旧名"))
            self.assertEqual(row.alias_locked, bool(baseline and baseline[0].alias_locked))
            again, pending = plan_inventory(self.b, "r2", adopted, [self.tag], [self.ch], [self.var], {})
            self.assertFalse(again.items or pending)
        plan, adopted = plan_inventory(self.b, "r", [replace(prior, alias_locked=True)],
                                       [self.tag], [self.ch], [self.var], {})
        self.assertFalse(plan.items)
        self.assertEqual((adopted[0].hmi_var_name, adopted[0].alias_locked), ("旧名", True))

    def test_translation_and_export_completeness_do_not_cause_empty_archive_writes(self):
        new = replace(self.tag, comments_by_locale={"de": "nur DE"})
        plan, _ = plan_inventory(self.b, "r", [replace(self.old, external_writable=None)],
                                 [new], [self.ch], [self.var], {"旧名": report(self.var)})
        self.assertFalse(plan.items)

    def test_name_collision_cannot_silently_clear_an_unbound_object(self):
        var = HmiVariableRecord("设备0_plc_blocks_DB_新点", 77, 2)
        new = point("新点", db_bit_offset=32)
        for prior, channels, variables in (([], [], [var]), ([self.old], [self.ch], [self.var, var])):
            refs = {v.var_name.casefold(): report(v) for v in variables}
            plan, _ = plan_inventory(self.b, "r", prior, [new], channels, variables, refs)
            item, = plan.items
            self.assertIn(item.cleanup_mode, ("name_conflict", "cascade_conflict"))
            self.assertEqual(item.execution_tier, "require_confirm")

    def test_missing_bound_channel_does_not_turn_live_plc_object_into_orphan(self):
        var = replace(self.var, bound_channels=())
        plan, _ = plan_inventory(self.b, "r", [self.old], [self.tag], [], [var], {"旧名": report(var)})
        item, = plan.items
        self.assertEqual((item.action, item.execution_tier), ("ADD", "auto_apply"))
        self.assertNotEqual(item.hmi_var_name, var.var_name)
