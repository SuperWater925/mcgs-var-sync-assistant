from dataclasses import replace
import unittest

from engine.core.diff_engine import build_plan
from engine.ir.models import CanonicalTagIR, HmiChannelSnapshot


def tag(name="Temp", container="DB", **kwargs):
    path = f"{container}.{name}"
    data = dict(canonical_key="tia::" + path, symbolic_path=path, container_name=container,
                container_kind="global_db", iec_type="Int", canonical_type="Int16", mcgs_kind=2,
                access="RW", external_accessible=True, external_visible=True, external_writable=True)
    return CanonicalTagIR(**{**data, **kwargs})


def snapshot(t, **changes):
    data = {field: getattr(t, field) for field in vars(t) if field in HmiChannelSnapshot.__dataclass_fields__}
    return HmiChannelSnapshot(**{**data, **changes})


class DiffTests(unittest.TestCase):
    def test_mixed_option_a_splits_every_item_once(self):
        old = [
            tag("备注", alias_locked=True, hmi_var_name="自定", hmi_var_id=9),
            tag("类型"), tag("旧", db_bit_offset=0, comment="给定"),
            tag("移除"), tag("撤权"), tag("收紧"),
            tag("放宽", access="RO", external_writable=False),
        ]
        plc = [
            tag("备注", comment="新内容"), tag("类型", canonical_type="Float32"),
            tag("新", db_bit_offset=0, comment="给定"), tag("新增"),
            tag("撤权", eligibility="excluded", external_visible=False),
            tag("收紧", access="RO", external_writable=False), tag("放宽"),
        ]
        channels = [snapshot(t, references=["报警页"] if t.symbolic_path == "DB.移除" else [])
                    for t in old]
        plan = build_plan(old, plc, channels, binding_id="b", run_id="r")
        self.assertEqual((plan.binding_id, plan.run_id), ("b", "r"))
        self.assertEqual(plan.summary, {
            "total_items": 8, "auto_apply_count": 7, "require_confirm_count": 1,
            "by_action": {"ADD": 1, "UPDATE_METADATA": 1, "UPDATE_ACCESS": 2,
                          "RENAME_CANDIDATE": 1, "UPDATE_TYPE": 1, "DELETE": 1,
                          "VISIBILITY_REVOKED": 1}})
        items = {item.symbolic_path: item for item in plan.items}
        self.assertEqual({path for path, i in items.items() if i.execution_tier == "auto_apply"},
                         {"DB.备注", "DB.新增", "DB.放宽", "DB.类型", "DB.收紧", "DB.撤权", "DB.新"})
        self.assertEqual({path for path, i in items.items() if i.requires_reference_check},
                         {"DB.移除", "DB.撤权", "DB.新"})
        self.assertEqual(items["DB.移除"].hmi_references, ["报警页"])
        self.assertTrue(items["DB.移除"].blocked_by_references)
        self.assertEqual(items["DB.新"].old_symbolic_path, "DB.旧")
        self.assertGreaterEqual(items["DB.新"].confidence, 0.65)
        self.assertTrue(items["DB.备注"].alias_locked)
        self.assertEqual(items["DB.备注"].hmi_var_name, "自定")
        self.assertEqual(items["DB.备注"].old_tag.hmi_var_id, 9)
        self.assertEqual(len({item.item_id for item in plan.items}), 8)

    def test_option_b_and_noop(self):
        old = tag()
        self.assertFalse(build_plan([old], [old], [snapshot(old)]).items)
        plan = build_plan([old], [tag(comment="变更"), tag("X")], policy="option_b")
        self.assertEqual(plan.summary["auto_apply_count"], 0)
        self.assertEqual(plan.summary["require_confirm_count"], 2)
        with self.assertRaises(ValueError):
            build_plan([], [old], policy="typo")
        with self.assertRaises(ValueError):
            build_plan([], [old], s7plus_direction_policy="typo")

    def test_visibility_and_initial_filtering(self):
        plc = [tag("A", eligibility="pending_validation"), tag("B", eligibility="excluded"),
               tag("C", external_accessible=False), tag("D", external_visible=False)]
        self.assertEqual(build_plan([], plc).items, [])
        item, = build_plan([tag("C")], plc).items
        self.assertEqual(item.action, "VISIBILITY_REVOKED")
        self.assertTrue(item.requires_reference_check)
        self.assertEqual(item.execution_tier, "require_confirm")

    def test_hmi_manual_edit_deletion_and_untracked_existing(self):
        old = tag(hmi_var_id=4, hmi_var_name="原名称", hmi_channel_path="PLC.DB.Temp", comment="原注")
        self.assertFalse(build_plan([old], [old]).items)
        add, = build_plan([old], [old], []).items
        self.assertEqual(add.action, "ADD")
        self.assertFalse(build_plan([old], [], []).items)
        self.assertFalse(build_plan([], [old], [snapshot(old)]).items)
        for ch in (snapshot(old, hmi_var_id=9), snapshot(old, hmi_var_name="改名"),
                   snapshot(old, hmi_channel_path="PLC.DB.X"), snapshot(old, comment="")):
            with self.subTest(ch=ch):
                item, = build_plan([old], [tag(comment="PLC新注")], [ch]).items
                self.assertEqual((item.action, item.execution_tier), ("UPDATE_METADATA", "auto_apply"))
                self.assertEqual((item.hmi_var_name, item.hmi_var_id, item.old_comment),
                                 (ch.hmi_var_name, ch.hmi_var_id, ch.comment))
        changed, = build_plan([old], [old], [snapshot(old, mcgs_kind=1, canonical_type="Bool")]).items
        self.assertEqual(changed.action, "UPDATE_TYPE")
        for ch in (snapshot(old, hmi_var_id=None), snapshot(old, hmi_var_name=""),
                   snapshot(old, symbolic_path="Other")):
            item, = build_plan([old], [tag(comment="PLC新注")], [ch]).items
            self.assertEqual(item.action, "CONFLICT_HMI_DRIFT")
            self.assertEqual(item.execution_tier, "require_confirm")

    def test_missing_reference_scan_is_not_an_empty_result(self):
        old = tag(hmi_var_id=8, hmi_var_name="A")
        for channels in (None, [snapshot(old, references=None)]):
            item, = build_plan([old], [], channels).items
            self.assertTrue(item.requires_reference_check)
            self.assertIsNone(item.hmi_references)
        item, = build_plan([old], [], [snapshot(old, references=[])]).items
        self.assertEqual(item.hmi_references, [])

    def test_unverified_inputs_never_trigger_unattended_changes(self):
        old = tag()
        for change in ({"external_writable": None}, {"eligibility": "pending_validation"}):
            with self.subTest(change=change):
                item, = build_plan([old], [replace(old, **change, comment="说明")]).items
                self.assertEqual(item.execution_tier, "require_confirm")
                self.assertFalse(item.requires_reference_check)

    def test_unknown_write_or_access_flag_cannot_elevate_a_known_read_only_channel(self):
        old = tag(access="RO", external_writable=False, rw_dir=0)
        for uncertain in (tag(external_writable=None), tag(external_accessible=None)):
            for policy in ("native", "tia"):
                item, = build_plan([old], [uncertain], [snapshot(old, rw_dir=0)],
                                   s7plus_direction_policy=policy).items
                self.assertEqual(item.execution_tier, "require_confirm")
                self.assertIn("保留只读", item.reason)

    def test_direction_policy_cannot_mask_real_plc_permission_change(self):
        old = tag(access="RO", external_writable=False, rw_dir=0)
        cold = [snapshot(old, rw_dir=2, access="RW")]
        self.assertFalse(build_plan([old], [old], cold).items)
        item, = build_plan([old], [old], cold, s7plus_direction_policy="tia").items
        self.assertEqual((item.action, item.execution_tier), ("UPDATE_ACCESS", "auto_apply"))
        self.assertFalse(build_plan([old], [replace(old, rw_dir=2)]).items)
        item, = build_plan([tag(rw_dir=2)], [old], [snapshot(tag(), rw_dir=2)]).items
        self.assertEqual((item.action, item.execution_tier), ("UPDATE_ACCESS", "auto_apply"))
        item, = build_plan([tag()], [tag(external_writable=False)]).items
        self.assertEqual(item.execution_tier, "require_confirm")
        item, = build_plan([old], [tag()], cold).items
        self.assertEqual((item.action, item.execution_tier), ("UPDATE_ACCESS", "auto_apply"))
        persisted = replace(old, rw_dir=2)
        self.assertFalse(build_plan([persisted], [replace(old, rw_dir=None)], cold).items)
        item, = build_plan([persisted], [persisted], cold, s7plus_direction_policy="tia").items
        self.assertEqual((item.action, item.execution_tier), ("UPDATE_ACCESS", "auto_apply"))
        other = replace(old, platform="inovance_ifa")
        item, = build_plan([other], [other], cold).items
        self.assertEqual((item.action, item.execution_tier), ("UPDATE_ACCESS", "auto_apply"))

    def test_type_and_length_change_override_comment(self):
        old = tag(canonical_type="String", string_length=20, mcgs_kind=3)
        for change in ({"canonical_type": "WString"}, {"string_length": 40}, {"mcgs_kind": 2}):
            with self.subTest(change=change):
                item, = build_plan([old], [replace(old, **change, comment="改注")]).items
                self.assertEqual((item.action, item.execution_tier), ("UPDATE_TYPE", "require_confirm"))
        pending = replace(old, string_length=40, eligibility="pending_validation")
        item, = build_plan([old], [pending]).items
        self.assertEqual((item.action, item.execution_tier), ("UPDATE_TYPE", "require_confirm"))

    def test_rename_same_container_only_and_name_without_evidence(self):
        old = tag("Before", logical_address="%M0.0", hmi_var_name="工艺", alias_locked=True)
        new = tag("After", logical_address="%M0.0")
        item, = build_plan([old], [new]).items
        self.assertEqual((item.action, item.hmi_var_name, item.alias_locked),
                         ("RENAME_CANDIDATE", "工艺", True))
        for unrelated in (tag("After", "Other", logical_address="%M0.0"), tag("Unknown"),
                          replace(new, canonical_type="Bool", mcgs_kind=1)):
            self.assertEqual(build_plan([old], [unrelated]).summary["by_action"], {"DELETE": 1, "ADD": 1})

    def test_ambiguous_rename_is_not_arbitrarily_paired_or_auto_added(self):
        old = [tag("A", db_bit_offset=0), tag("B", db_bit_offset=0)]
        plan = build_plan(old, [tag("Z", db_bit_offset=0)], [snapshot(t) for t in old])
        self.assertEqual(plan.summary["by_action"], {"DELETE": 2, "ADD": 1})
        self.assertEqual(plan.summary["auto_apply_count"], 0)

    def test_rename_without_offsets_uses_order_comment_and_similarity(self):
        old = tag("TempSet", member_order=7, comment="温度")
        new = tag("TempSetting", member_order=8, comment="温度")
        item, = build_plan([old], [new]).items
        self.assertEqual(item.action, "RENAME_CANDIDATE")
        self.assertEqual(item.execution_tier, "require_confirm")
        self.assertGreater(item.confidence, 0.65)

    def test_locked_name_collision_and_casefold(self):
        old = tag("Kept", hmi_var_name="db_NEW", alias_locked=True)
        item, = build_plan([old], [tag("Kept"), tag("New")]).items
        self.assertEqual(item.execution_tier, "require_confirm")
        self.assertEqual((item.cleanup_mode, item.hmi_var_name), ("name_conflict", ""))
        self.assertIn("锁定别名", item.reason)
        item, = build_plan([old], [tag("Kept"), tag("New")], allow_hash_fallback=True).items
        self.assertRegex(item.hmi_var_name, "^DB_New_[0-9a-f]{10}$")
        # Same input set, different original order, stable allocations.
        names = [tag("A-B"), tag("A.B")]
        first, second = [build_plan([], tags).items for tags in (names, reversed(names))]
        self.assertEqual(first, second)
        for blocked in first:
            self.assertEqual((blocked.execution_tier, blocked.cleanup_mode, blocked.hmi_var_name),
                             ("require_confirm", "name_conflict", ""))
            self.assertIn("重名", blocked.reason)
        first, second = [build_plan([], tags, allow_hash_fallback=True).items for tags in (names, reversed(names))]
        self.assertEqual(first, second)
        self.assertEqual(len({i.hmi_var_name.casefold() for i in first}), 2)
        with self.assertRaises(ValueError):
            build_plan([], [tag("Same"), tag("same")])

    def test_long_alias_preserved_and_collision_blocks_only_affected_addition(self):
        source = [tag("温" * 32), tag("Temp"), tag("Ready")]
        plan = build_plan([], source, [HmiChannelSnapshot(hmi_var_name="db_TEMP")])
        self.assertEqual(plan.summary["auto_apply_count"], 2)
        items = {i["symbolic_path"]: i for i in plan.public_dict()["items"]}
        self.assertEqual(items["DB.Ready"]["hmi_var_name"], "DB_Ready")
        self.assertEqual(items["DB." + "温" * 32]["hmi_var_name"], "DB_" + "温" * 32)
        item = items["DB.Temp"]
        self.assertEqual((item["action"], item["execution_tier"], item["cleanup_mode"], item["hmi_var_name"]),
                         ("ADD", "require_confirm", "name_conflict", ""))
        self.assertIn("重名", item["reason"])
