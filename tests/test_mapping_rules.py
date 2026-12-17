"""Synthetic mapping and alias checks with in-memory or temporary SQLite ledgers."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engine.core.diff_engine import build_plan
from engine.core.mapping_rules import (
    AliasImportPlan, AliasLockTableIO, FilterResult, HmiRouteRule, MultiHmiRouter,
    NamingRuleSet, RoutingReport, TagFilterRuleSet, apply_naming_rules, filter_tags,
    name_plan_additions,
)
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, HmiChannelSnapshot


def point(path, **kwargs):
    data = dict(canonical_key="tia::" + path, symbolic_path=path,
                container_name=path.split(".")[0], canonical_type="Float32", mcgs_kind=2,
                external_visible=True, external_accessible=True, access="RW")
    return CanonicalTagIR(**(data | kwargs))


def prefix(before, after):
    return dict(kind="prefix", pattern=before, replacement=after)


def regex(pattern, replacement):
    return dict(kind="regex", pattern=pattern, replacement=replacement)


def row(tag, name, locked=True):
    return dict(canonical_key=tag.canonical_key, hmi_var_name=name, alias_locked=locked)


class NamingTests(unittest.TestCase):
    def test_ordered_prefix_regex_and_trimming(self):
        rules = NamingRuleSet(steps=[
            prefix("DB_工艺.", "GY_"), regex(r"^GY_Zone(\d+)\.", r"Z\1_"),
            prefix("Application.触摸屏保持.", "HMI_"), prefix("PLC.Tags.默认变量表.", ""),
        ])
        tags = [point("DB_工艺.Zone12.Axis[3].Temp"), point("Application.触摸屏保持.温度"),
                point("PLC.Tags.默认变量表.计数[2]"), point("Other.DB_工艺.X"), point("[A].B[1].")]
        result = apply_naming_rules(tags, rules)
        self.assertEqual([t.hmi_var_name for t in result],
                         ["Z12_Axis_3_Temp", "HMI_温度", "计数_2", "Other_DB_工艺_X", "A_B_1"])
        self.assertTrue(all(not t.hmi_var_name for t in tags))
        self.assertEqual([t.content_hash for t in tags], [t.content_hash for t in result])
        self.assertEqual(NamingRuleSet.from_json(rules.to_json()), rules)

    def test_custom_separator_keyword_and_absolute_fallback(self):
        rules = NamingRuleSet([prefix("db.", "")], separator="__", ignore_case=True)
        tags = [point("DB.A[5].B"), point("DB.end"), point("DB.3axis"),
                point("", canonical_key="modbus::40001", logical_address="40001", addressing_mode="absolute")]
        self.assertEqual([t.hmi_var_name for t in apply_naming_rules(tags, rules.to_dict(), allow_hash_fallback=True)],
                         ["A__5__B", "PLC_end", "PLC_3axis", "PLC_40001"])

    def test_digest_and_casefold_are_deterministic(self):
        tags = [point("DB1.Temp"), point("DB2.TEMP"), point("双" * 19 + "𠀀" * 10)]
        rules = NamingRuleSet([regex(r"^DB[12]\.", "")])
        with self.assertRaisesRegex(ValueError, "重名"):
            apply_naming_rules(tags[:2], rules)
        first = apply_naming_rules(tags, rules, allow_hash_fallback=True)
        second = apply_naming_rules(reversed(tags), rules, allow_hash_fallback=True)
        self.assertEqual(first, list(reversed(second)))
        self.assertEqual(first[0].hmi_var_name, "Temp")
        self.assertRegex(first[1].hmi_var_name, r"^TEMP_[a-f0-9]{10}$")
        self.assertEqual(first[2].hmi_var_name, tags[2].symbolic_path)
        self.assertTrue(all(len(t.hmi_var_name.encode("utf-16-le")) <= 512 for t in first))

    def test_locked_names_reserved_before_unlocked_and_out_of_scope(self):
        baseline = [point("DB.B", hmi_var_name="custom", alias_locked=True),
                    point("DB.C", hmi_var_name="DB_A", alias_locked=True)]
        tags = [point("DB.A"), point("DB.B"), point("Custom"), point("Other", hmi_var_name="手工", alias_locked=True)]
        with self.assertRaisesRegex(ValueError, "锁定别名"):
            apply_naming_rules(tags, existing=baseline)
        planned = apply_naming_rules(tags, existing=baseline, allow_hash_fallback=True)
        self.assertEqual((planned[1].hmi_var_name, planned[1].alias_locked), ("custom", True))
        self.assertEqual(planned[-1].hmi_var_name, "手工")
        self.assertRegex(planned[0].hmi_var_name, r"^DB_A_[a-f0-9]{10}$")
        self.assertRegex(planned[2].hmi_var_name, r"^Custom_[a-f0-9]{10}$")

    def test_locks_or_invalid_keys_never_silently_overwritten(self):
        for tags in ([point("a", alias_locked=True)],
                     [point("a"), point("A")]):
            with self.subTest(tags=tags), self.assertRaises(ValueError):
                apply_naming_rules(tags)

    def test_regex_groups_lookahead_and_repetition(self):
        for pattern in (r".*.*X", r"(a+)(a+)b", r"a*b*c*d*e*", r"(xy|xyz)+$",
                        r"^(\w+)\.(\w+)\.(\w+)$", r"[A-Za-z]+\d+", r"^(?!Temp_)", r"(\w+\.)+end"):
            with self.subTest(pattern=pattern):
                self.assertTrue(TagFilterRuleSet(include_regex=[pattern]).include_regex)
                self.assertEqual(NamingRuleSet([{**regex(pattern, ""), "comment": "label"}]).steps[0]["pattern"],
                                 pattern)
        self.assertEqual(len(TagFilterRuleSet(include_prefixes=[str(n) for n in range(1000)]).include_prefixes), 1000)

    def test_deliberate_shared_aliases_keep_channel_identity(self):
        locked = point("DB.Name", hmi_var_name="Custom", alias_locked=True)
        self.assertEqual(apply_naming_rules([locked], reserved=["CUSTOM"])[0], locked)
        other = point("Other", hmi_var_name="custom", alias_locked=True)
        self.assertEqual(apply_naming_rules([locked], existing=[other]), [locked])
        self.assertEqual(apply_naming_rules([locked, other]), [locked, other])

    def test_invalid_regex_and_backreferences_fail_at_configuration(self):
        for step in [regex("[", ""), regex("abc", r"\2"), regex("x", r"\g<missing>"),
                     regex("(x+)+$", ""), regex("(a|aa)*b", ""), regex(r"(\w+ ?)+$", ""), prefix("", "x")]:
            with self.subTest(step=step), self.assertRaises(ValueError):
                NamingRuleSet([step])
        with self.assertRaises(ValueError):
            TagFilterRuleSet(exclude_regex=["("])

    def test_plan_uses_new_names_and_retains_review_decisions(self):
        existing = [point("DB.Past", hmi_var_name="GY_TEMP", alias_locked=True)]
        added = [point("DB.Temp"), point("DB.Power")]
        plan = build_plan(existing, existing + added)
        self.assertEqual(plan.summary["auto_apply_count"], 2)
        rules = NamingRuleSet([prefix("DB.", "GY_")])
        adjusted = name_plan_additions(plan, rules, existing=existing)
        self.assertEqual(adjusted.summary["require_confirm_count"], 1)
        self.assertEqual(plan.summary["auto_apply_count"], 2)
        items = {i.symbolic_path: i for i in adjusted.items}
        self.assertEqual(items["DB.Power"].hmi_var_name, "GY_Power")
        self.assertEqual(items["DB.Temp"].execution_tier, "require_confirm")
        self.assertEqual(items["DB.Temp"].hmi_var_name, "")
        self.assertEqual(items["DB.Temp"].cleanup_mode, "name_conflict")
        self.assertIn("锁定别名", items["DB.Temp"].reason)
        self.assertEqual(items["DB.Temp"].new_tag.hmi_var_name, items["DB.Temp"].hmi_var_name)
        legacy = name_plan_additions(plan, rules, existing=existing, allow_hash_fallback=True)
        self.assertRegex(legacy.items[-1].hmi_var_name, "^GY_Temp_[0-9a-f]{10}$")
        strict = build_plan([], added, policy="option_b")
        self.assertEqual(name_plan_additions(strict, rules).summary["auto_apply_count"], 0)

    def test_channel_collision_and_non_add(self):
        old = point("DB.Current", hmi_var_name="手工", alias_locked=True)
        current = replace(old, comment="说明", content_hash="")
        channel = HmiChannelSnapshot(hmi_var_name="NEW_X", alias_locked=True)
        plan = build_plan([old], [current, point("DB.X")])
        updated = name_plan_additions(plan, NamingRuleSet([prefix("DB.", "New_")]),
                                      existing=[old], hmi_channels=[channel])
        self.assertEqual(updated.items[0], plan.items[0])
        self.assertEqual(updated.items[0].hmi_var_name, "手工")
        self.assertEqual(updated.items[1].execution_tier, "require_confirm")

    def test_strict_rules_after_inventory_preserve_source_and_resolve_long_path(self):
        head = "工" * 32 + "."
        tags = [point(head + "温度"), point("A.轴[0].位置"), point("_Keep_")]
        raw = build_plan([], tags, defer_naming=True)
        strict = name_plan_additions(raw, {}, preserve_source=True)
        self.assertTrue(all(i.execution_tier == "auto_apply" and not i.cleanup_mode for i in strict.items))
        self.assertEqual({i.hmi_var_name for i in strict.items}, {"工" * 32 + "_温度", "A_轴_0_位置", "_Keep_"})
        custom = name_plan_additions(raw, NamingRuleSet([prefix(head, "GY_")]), preserve_source=True)
        self.assertTrue(all(i.execution_tier == "auto_apply" for i in custom.items))
        self.assertTrue(all(not i.new_tag.hmi_var_name for i in custom.items))
        self.assertIn("GY_温度", [i.hmi_var_name for i in custom.items])

    def test_shared_addition_keeps_explicit_alias(self):
        locked = point("Pressure", alias_locked=True, hmi_var_name="现场锁定")
        free, = build_plan([], [locked]).items
        self.assertEqual((free.hmi_var_name, free.alias_locked), ("现场锁定", True))
        conflict, = build_plan([], [locked], [HmiChannelSnapshot(hmi_var_name="现场锁定")]).items
        self.assertEqual((conflict.execution_tier, conflict.cleanup_mode, conflict.hmi_var_name),
                         ("require_confirm", "", "现场锁定"))
        dup = point("Pressure2", alias_locked=True, hmi_var_name="现场锁定")
        pair = build_plan([], [locked, dup])
        self.assertGreater(pair.summary["require_confirm_count"], 0)
        self.assertTrue(all(i.hmi_var_name == "现场锁定" and not i.cleanup_mode for i in pair.items))


class FilterTests(unittest.TestCase):
    def test_patterns_and_counts(self):
        rules = TagFilterRuleSet(include_containers=["db"], include_regex=[r"^DB\.T"],
                                 exclude_regex=[r".*_(Test|Tmp|Debug)$", r".*备用.*"])
        tags = [point("DB.Temp"), point("DB.T_Test"), point("DB.T_TMP"), point("DB.T_Debug"),
                point("DB.T备用点"), point("Other.T")]
        result = filter_tags(tags, rules)
        self.assertEqual(result.kept, tags[:1])
        self.assertEqual(result.filtered_out, tags[1:])
        self.assertEqual(result.reason_counts["exclude_regex:.*_(Test|Tmp|Debug)$"], 3)
        self.assertEqual(result.reasons_by_key["tia::Other.T"], ["include_containers", "include_regex"])
        self.assertEqual(FilterResult.from_json(result.to_json()), result)
        self.assertEqual(TagFilterRuleSet.from_json(rules.to_json()), rules)

    def test_all_dimensions_and_case(self):
        rules = TagFilterRuleSet(exclude_containers=["Aux"], include_prefixes=["DB."],
                                 exclude_prefixes=["DB.Private"], canonical_types=["float32"],
                                 mcgs_kinds=[2], access=["rw"])
        tags = [point("db.Public"), point("DB.Private"), point("Aux.Value"),
                point("DB.Enabled", canonical_type="Bool", mcgs_kind=1, access="RO")]
        result = filter_tags(tags, rules.to_dict())
        self.assertEqual(result.kept, tags[:1])
        self.assertEqual(result.reasons_by_key["tia::DB.Enabled"], ["canonical_type", "mcgs_kind", "access"])
        self.assertEqual(result.reasons_by_key["tia::DB.Private"], ["exclude_prefixes"])
        self.assertFalse(filter_tags(tags, replace(rules, ignore_case=False)).kept)

    def test_revoked_and_out_of_scope_keys_are_not_deletes(self):
        old = [point("DB.Temp", hmi_var_id=37, hmi_var_name="温度", alias_locked=True),
               point("DB.Backup"), point("DB.Deleted")]
        new = [point("DB.Temp", external_visible=False), point("DB.Backup"), point("DB.Backup2")]
        selection = filter_tags(new, TagFilterRuleSet(exclude_prefixes=["DB.Backup"]), existing=old)
        self.assertFalse(selection.kept)
        self.assertEqual(len(selection.retained), 2)
        self.assertEqual(selection.retained[0].hmi_var_id, 37)
        self.assertEqual(selection.retained[0].hmi_var_name, "温度")
        self.assertIn("external_visibility_revoked", selection.retained[0].exclusion_reasons)
        self.assertTrue(selection.retained[1].external_visible)
        self.assertEqual(new[1].eligibility, "eligible")
        plan = build_plan(old, selection.diff_tags)
        self.assertEqual(plan.summary["by_action"], {"VISIBILITY_REVOKED": 2, "DELETE": 1})
        self.assertTrue(all(i.requires_reference_check and i.execution_tier == "require_confirm" for i in plan.items))
        self.assertEqual([i.symbolic_path for i in plan.items if i.action == DiffAction.DELETE], ["DB.Deleted"])
        self.assertFalse(filter_tags(new[:1], existing=old, retain_revoked=False).diff_tags)

    def test_pending_and_access_narrowing_are_distinct(self):
        old = [point("A"), point("B")]
        new = [point("A", eligibility="pending_validation"), point("B", access="RO")]
        selection = filter_tags(new, existing=old)
        self.assertEqual(selection.kept, new[1:])
        plan = build_plan(old, selection.diff_tags)
        self.assertEqual(plan.summary["by_action"], {"CONFLICT_HMI_DRIFT": 1, "UPDATE_ACCESS": 1})
        self.assertEqual(plan.summary["auto_apply_count"], 0)
        observed = [HmiChannelSnapshot(canonical_key=t.canonical_key, symbolic_path=t.symbolic_path,
                                       hmi_var_name=t.symbolic_path, hmi_var_id=i, mcgs_kind=2,
                                       canonical_type="Float32", access="RW") for i, t in enumerate(old, 1)]
        verified = build_plan(old, selection.diff_tags, observed)
        auto, = [i for i in verified.items if i.execution_tier == "auto_apply"]
        self.assertEqual((auto.action, auto.symbolic_path), (DiffAction.UPDATE_ACCESS, "B"))

    def test_blank_filters_do_not_accidentally_hide_everything(self):
        rules = TagFilterRuleSet(include_regex=[""], exclude_regex=[" "], include_containers="",
                                 canonical_types=["", "Float32"])
        self.assertEqual(filter_tags([point("Line-A.Temp")], rules).kept, [point("Line-A.Temp")])
        self.assertEqual(rules.canonical_types, ["Float32"])

    def test_invalid_filters(self):
        for kwargs in [dict(mcgs_kinds=[True]), dict(mcgs_kinds=[4]), dict(access=["no"]),
                       dict(include_regex=[None]), dict(ignore_case="false")]:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                TagFilterRuleSet(**kwargs)


class RoutingTests(unittest.TestCase):
    def test_three_targets_shared_and_unmatched(self):
        router = MultiHmiRouter([
            HmiRouteRule("主控屏", TagFilterRuleSet(include_containers=["公用", "主控"]),
                         NamingRuleSet([prefix("公用.", "MAIN_")])),
            HmiRouteRule("炉前操作屏", TagFilterRuleSet(include_containers=["公用", "炉前"]),
                         NamingRuleSet([prefix("公用.", "LOCAL_")])),
            HmiRouteRule("数据采集屏", TagFilterRuleSet(canonical_types=["Float32"], exclude_containers=["调试"])),
        ])
        tags = [point("公用.温度"), point("主控.运行", canonical_type="Bool", mcgs_kind=1),
                point("炉前.压力"), point("调试.备用")]
        baseline = {"炉前操作屏": [point("公用.温度", alias_locked=True, hmi_var_name="炉温手工名")]}
        report = router.route(iter(tags), existing_by_hmi=baseline)
        self.assertEqual([len(rows) for rows in report.by_hmi.values()], [2, 2, 2])
        self.assertEqual(report.by_hmi["主控屏"][0].hmi_var_name, "MAIN_温度")
        self.assertEqual(report.by_hmi["炉前操作屏"][0].hmi_var_name, "炉温手工名")
        self.assertEqual(report.by_hmi["数据采集屏"][0].hmi_var_name, "公用_温度")
        self.assertEqual(report.shared, {"tia::公用.温度": ["主控屏", "炉前操作屏", "数据采集屏"],
                                         "tia::炉前.压力": ["炉前操作屏", "数据采集屏"]})
        self.assertEqual(report.unmatched, tags[-1:])
        self.assertIn("tia::调试.备用", report.reasons_by_hmi["主控屏"])
        self.assertEqual(MultiHmiRouter.from_json(router.to_json()), router)
        self.assertEqual(RoutingReport.from_json(report.to_json()), report)
        self.assertFalse(tags[0].alias_locked)

    def test_existing_keys_and_reservations_are_per_target(self):
        router = MultiHmiRouter([HmiRouteRule("A"), HmiRouteRule("B")])
        old = point("Gone", hmi_var_name="Legacy", alias_locked=True)
        result = router.route([point("Gone", external_accessible=False), point("Ready")],
                              existing_by_hmi={"A": [old]}, reserved_by_hmi={"B": ["READY"]},
                              allow_hash_fallback=True)
        self.assertEqual(len(result.diff_tags("A")), 2)
        self.assertEqual(len(result.diff_tags("B")), 1)
        self.assertEqual(result.by_hmi["A"][0].hmi_var_name, "Ready")
        self.assertNotEqual(result.by_hmi["B"][0].hmi_var_name, "Ready")
        self.assertEqual(list(result.shared), ["tia::Ready"])

    def test_rules_round_trip_inside_binding_then_plan(self):
        router = MultiHmiRouter([HmiRouteRule(
            "炉前", TagFilterRuleSet(exclude_regex=[r".*_Test$"]),
            NamingRuleSet([prefix("DB_工艺.", "GY_")]))])
        db = RegistryDB(":memory:")
        self.addCleanup(db.close)
        binding = BindingConfig(plc_filter={"mapping_filters": router.routes[0].filters.to_dict()},
                                hmi_options={"router": router.to_dict()})
        db.save_binding(binding)
        restored = db.get_binding(binding.binding_id)
        self.assertEqual(TagFilterRuleSet.from_dict(restored.plc_filter["mapping_filters"]), router.routes[0].filters)
        loaded = MultiHmiRouter.from_dict(restored.hmi_options["router"])
        self.assertEqual(loaded, router)
        before = [point("DB_工艺.旧点_Test", hmi_var_name="历史别名", alias_locked=True)]
        current = [point("DB_工艺.旧点_Test"), point("DB_工艺.温度[0]")]
        result = loaded.route(current, existing_by_hmi={"炉前": before})
        plan = build_plan(before, result.diff_tags("炉前"), binding_id=restored.binding_id)
        updated = name_plan_additions(plan, loaded.routes[0].naming, existing=before)
        self.assertEqual(updated.summary["by_action"], {"VISIBILITY_REVOKED": 1, "ADD": 1})
        self.assertEqual([item.hmi_var_name for item in updated.items], ["历史别名", "GY_温度_0"])
        self.assertEqual(updated.summary["auto_apply_count"], 1)

    def test_target_ids_and_unlocked_existing_names_do_not_leak(self):
        router = MultiHmiRouter([HmiRouteRule("A"), HmiRouteRule("B")])
        plc = [point("Z", alias_locked=True, hmi_var_name="来自其他屏", hmi_var_id=99, rw_dir=2),
               point("Ready")]
        baseline = [point("Z", hmi_var_name="Ready", hmi_var_id=11)]
        report = router.route(plc, existing_by_hmi={"A": baseline}, allow_hash_fallback=True)
        a, b = report.by_hmi["A"], report.by_hmi["B"]
        self.assertEqual((a[0].hmi_var_name, a[0].hmi_var_id), ("Ready", 11))
        self.assertEqual((b[0].hmi_var_name, b[0].hmi_var_id, b[0].rw_dir), ("Z", None, None))
        self.assertFalse(b[0].alias_locked)
        self.assertEqual(b[1].hmi_var_name, "Ready")
        plan = name_plan_additions(build_plan(baseline, report.diff_tags("A"), defer_naming=True), {},
                                   existing=baseline, allow_hash_fallback=True)
        self.assertEqual(plan.items[0].hmi_var_name, a[1].hmi_var_name)
        self.assertRegex(a[1].hmi_var_name, r"^Ready_[a-f0-9]{10}$")

    def test_duplicate_routes_or_tags_fail_before_planning(self):
        with self.assertRaises(ValueError):
            MultiHmiRouter([HmiRouteRule("Main"), HmiRouteRule("main")])
        with self.assertRaises(ValueError):
            MultiHmiRouter([HmiRouteRule("A")]).route([point("A"), point("a")])
        with self.assertRaises(ValueError):
            MultiHmiRouter([HmiRouteRule("A")]).route([], existing_by_hmi={"B": []})


class AliasTableTests(unittest.TestCase):
    def setUp(self):
        self.db = RegistryDB(":memory:")
        self.addCleanup(self.db.close)
        self.binding = BindingConfig(binding_id="screen")
        self.db.save_binding(self.binding)
        self.tags = [point("DB.Temp", hmi_var_name="温度", hmi_var_id=11, comment="实际,温度\n读数"),
                     point("DB.Power", hmi_var_name="Power", hmi_var_id=12, alias_locked=True, comment="=1+2"),
                     point("DB.Fan", hmi_var_name="Fan", hmi_var_id=13)]
        self.db.save_mappings("screen", self.tags)
        self.io = AliasLockTableIO

    def test_utf8_bom_roundtrip_and_chinese_gbk(self):
        english = self.io.export_csv(self.tags)
        self.assertTrue(english.startswith(b"\xef\xbb\xbfcanonical_key,symbolic_path,hmi_var_name,alias_locked,comment"))
        self.assertIn(b"'=1+2", english)
        first = self.io.preview_csv(english, self.tags)
        self.assertTrue(first.ok, first.errors)
        self.assertEqual(first.unchanged, [t.canonical_key for t in self.tags])
        cn = self.io.export_csv(self.tags, chinese_headers=True).decode("utf-8-sig")
        self.assertTrue(cn.startswith("规范键,符号路径,HMI变量名,别名锁定,注释"))
        changed = cn.replace("温度,False", "现场温度,是")
        preview = self.io.preview_csv(changed.encode("gbk"), self.tags, binding_id="screen")
        self.assertTrue(preview.ok, preview.errors)
        self.assertEqual(preview.updates, [row(self.tags[0], "现场温度")])
        self.assertEqual(len(preview.unchanged), 2)
        self.assertEqual(AliasImportPlan.from_json(preview.to_json()), preview)

    def test_json_export_and_locked_edit(self):
        raw = self.io.export_json([t.to_dict() for t in self.tags])
        self.assertEqual(len(self.io.preview_json(raw, self.tags).unchanged), 3)
        data = json.loads(raw)
        data[1].update(hmi_var_name="炉功率", alias_locked=False, comment="不应覆盖 PLC 注释")
        plan = self.io.preview_json(json.dumps(data).encode("utf-8"), self.tags, binding_id="screen")
        self.assertTrue(plan.ok)
        self.assertEqual(self.io.apply(self.db, "screen", plan), 1)
        changed = self.db.list_mappings("screen")[1]
        self.assertEqual((changed.hmi_var_name, changed.alias_locked), ("炉功率", False))
        self.assertEqual(changed.comment, "=1+2")

    def test_file_path_interface_without_disk_writes(self):
        for ext in ("csv", "json"):
            path = Path("内存对表." + ext)
            with patch.object(Path, "write_bytes") as writer:
                getattr(self.io, "export_" + ext)(self.tags, path)
                data = writer.call_args.args[0]
            with patch.object(Path, "read_bytes", return_value=data):
                result = self.io.preview_file(path, self.tags)
                self.assertTrue(result.ok)
                self.assertEqual(len(result.unchanged), 3)

    def test_invalid_aliases_and_lock_values(self):
        for alias, code in [("", "empty_alias"), ("  ", "empty_alias"), ("x\n", "control_character"),
                            ("\0a", "control_character"), ("x\u200d", "control_character")]:
            with self.subTest(alias=alias):
                plan = self.io.preview([row(self.tags[0], alias)], self.tags)
                self.assertEqual(plan.errors[0]["code"], code)
        for name in ("𠀀" * 16, "温" * 32):
            self.assertTrue(self.io.preview([row(self.tags[0], name)], self.tags).ok)
        for flag in ["", 2, None, "maybe"]:
            self.assertFalse(self.io.preview([row(self.tags[0], "OK", flag)], self.tags).ok)

    def test_conflict_against_untouched_row_and_duplicate_input(self):
        for rows, reason in [
            ([row(self.tags[0], "A"), row(self.tags[0], "B") | {"canonical_key": "TIA::DB.TEMP"}], "duplicate_key"),
            ([row(self.tags[0], "A") | {"symbolic_path": "Other"}], "path_mismatch"),
        ]:
            with self.subTest(reason=reason):
                preview = self.io.preview(rows, self.tags, binding_id="screen")
                self.assertIn(reason, [e["code"] for e in preview.errors])
                with self.assertRaises(ValueError):
                    self.io.apply(self.db, "screen", preview)
        self.assertEqual(self.db.list_mappings("screen"), self.tags)

    def test_new_alias_is_stored_without_inventing_synced_object(self):
        new = point("Missing")
        plan = self.io.preview([row(self.tags[1], "OK"), row(new, "New")], self.tags, binding_id="screen")
        self.assertTrue(plan.ok)
        self.assertEqual(len(plan.updates), 2)
        self.assertEqual(self.io.apply(self.db, "screen", plan), 2)
        after = self.db.list_mappings("screen")
        self.assertEqual([t.canonical_key for t in after], [t.canonical_key for t in self.tags])
        self.assertEqual(after[1].hmi_var_name, "OK")
        exported = json.loads(self.io.export_json(after))
        self.assertEqual(exported[-1]["canonical_key"], new.canonical_key)
        self.assertEqual(exported[-1]["hmi_var_name"], "New")
        binding = self.db.get_binding("screen")
        item, = build_plan([], [new], binding=binding).items
        self.assertTrue(item.alias_locked and item.new_tag.alias_locked)
        self.assertEqual(item.new_tag.content_hash, new.content_hash)
        self.assertEqual(item.hmi_var_name, "New")
        self.db.save_mappings("screen", [replace(item.new_tag, hmi_var_id=8)])
        self.assertNotIn("pending_aliases", self.db.get_binding("screen").hmi_options)
        self.assertEqual(len(json.loads(self.io.export_json(self.db.list_mappings("screen")))), 4)

    def test_pending_alias_atomic_refresh_and_stale_form(self):
        self.db.set_alias("screen", "tia::Extra", "München")
        rows = self.db.list_mappings("screen")
        form = self.db.get_binding("screen")
        self.assertEqual(len(rows), 3)
        unchanged = self.io.preview_csv(self.io.export_csv(rows), rows, binding_id="screen")
        self.assertEqual(len(unchanged.unchanged), 4)
        self.assertEqual(self.io.apply(self.db, "screen", unchanged), 0)
        stale = self.io.preview([row(self.tags[0], "B")], rows, binding_id="screen")
        self.db.set_alias("screen", "TIA::extra", "Δοκιμή")
        self.db.save_binding(form)
        self.assertEqual(self.db.pending_aliases("screen")["tia::extra"]["hmi_var_name"], "Δοκιμή")
        with self.assertRaisesRegex(ValueError, "台账已变化"):
            self.io.apply(self.db, "screen", stale)
        self.assertEqual(self.db.list_mappings("screen")[0], self.tags[0])
        self.db.save_mappings("screen", [point("Extra", hmi_var_name="Δοκιμή", hmi_var_id=2)])
        tag = self.db.list_mappings("screen")[-1]
        self.assertTrue(tag.alias_locked)
        self.assertEqual((tag.hmi_var_name, tag.hmi_var_id), ("Δοκιμή", 2))
        self.assertFalse(self.db.pending_aliases("screen"))
        self.assertNotIn("pending_aliases", self.db.save_binding(form).hmi_options)

    def test_reopen_keeps_pending_names_across_partial_commits_and_restore(self):
        tags = [point("DB.A"), point("DB.B")]
        bid = "工位.2"
        with TemporaryDirectory() as td:
            path = Path(td) / "ledger.sqlite"
            with closing(RegistryDB(path)) as db:
                db.save_binding(BindingConfig(binding_id=bid, hmi_device="Dev2", plc_cpu="A.1"))
                preview = self.io.preview([row(t, "共同温度") for t in tags],
                                          db.list_mappings(bid), binding_id=bid)
                self.assertEqual(self.io.apply(db, bid, preview), 2)
            with closing(RegistryDB(path)) as db:
                first, = db.list_bindings()
                self.assertEqual(set(first.hmi_options["pending_aliases"]), {t.normalized_key for t in tags})
                self.assertFalse(db.list_mappings(bid))
                committed = replace(tags[0], hmi_var_name="共同温度", hmi_var_id=3)
                db.save_mappings(bid, [committed])
                self.assertTrue(db.list_mappings(bid)[0].alias_locked)
            with closing(RegistryDB(path)) as db:
                rows = db.list_mappings(bid)
                self.assertEqual(list(rows.pending_aliases), [tags[1].normalized_key])
                self.assertEqual(len(rows), 1)
                partial = build_plan([], tags[1:], defer_naming=True)
                addition, = name_plan_additions(partial, {}, existing=rows, preserve_source=True).items
                self.assertEqual((addition.hmi_var_name, addition.execution_tier), ("共同温度", "require_confirm"))
                self.assertTrue(addition.new_tag.alias_locked)
                prior = replace(tags[1], hmi_var_name="备份内旧名", hmi_var_id=4)
                db.save_mappings(bid, [rows[0], prior], replace_all=True)
            with closing(RegistryDB(path)) as db:
                rows = db.list_mappings(bid)
                self.assertEqual(rows[1], prior)
                self.assertEqual(list(rows.pending_aliases), [tags[1].normalized_key])
                exported = json.loads(self.io.export_json(rows))
                self.assertEqual([r["hmi_var_name"] for r in exported], ["共同温度", "共同温度"])
                self.assertEqual(len(self.io.preview(exported, rows).unchanged), 2)
                edit = self.io.preview([row(tags[1], "其他")], rows, binding_id=bid)
                with closing(RegistryDB(path)) as concurrent:
                    concurrent.save_mappings(bid, [replace(prior, hmi_var_name="临时名")])
                with self.assertRaisesRegex(ValueError, "台账已变化"):
                    self.io.apply(db, bid, edit)
                db.save_mappings(bid, [replace(tags[1], hmi_var_name="共同温度", hmi_var_id=3)])
            with closing(RegistryDB(path)) as db:
                self.assertNotIn("pending_aliases", db.get_binding(bid).hmi_options)
                aliases = db.list_mappings(bid)
                self.assertEqual({t.normalized_key for t in aliases}, {t.normalized_key for t in tags})
                self.assertEqual([(t.hmi_var_id, t.hmi_var_name, t.alias_locked) for t in aliases],
                                 [(3, "共同温度", True)] * 2)
            with closing(sqlite3.connect(path)) as raw:
                self.assertEqual(raw.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertFalse(raw.execute("SELECT 1 FROM pending_aliases").fetchall())

    def test_pending_alias_edit_does_not_silently_relabel_a_restored_channel(self):
        tag = point("Loop")
        self.db.set_alias("screen", tag.canonical_key, "待选名")
        restored = replace(tag, hmi_var_name="原名", hmi_var_id=6)
        self.db.save_mappings("screen", [restored])
        self.db.set_alias("screen", tag.canonical_key, "目标", locked=False)
        rows = self.db.list_mappings("screen")
        self.assertEqual(rows[-1], restored)
        self.assertEqual(rows.pending_aliases[tag.normalized_key]["hmi_var_name"], "目标")
        self.db.set_alias("screen", tag.canonical_key, "原名")
        rows = self.db.list_mappings("screen")
        self.assertFalse(rows.pending_aliases)
        self.assertEqual(rows[-1], replace(restored, alias_locked=True))

    def test_future_aliases_are_hmi_specific_during_routing(self):
        tag = point("DB.New")
        self.db.set_alias("screen", tag.canonical_key, "本地_新变量")
        router = MultiHmiRouter([HmiRouteRule("screen"), HmiRouteRule("second")])
        targets = router.route([tag], existing_by_hmi={"screen": self.db.list_mappings("screen")})
        first, = targets.by_hmi["screen"]
        second, = targets.by_hmi["second"]
        self.assertEqual((first.hmi_var_name, first.alias_locked), ("本地_新变量", True))
        self.assertEqual((second.hmi_var_name, second.alias_locked), ("DB_New", False))
        self.assertEqual(first.content_hash, second.content_hash)

    def test_pending_aliases_rollback_and_cascade(self):
        raw = ('[{"canonical_key":"tia::Loop","hmi_var_name":"@通信状态",'
               '"symbolic_path":"Loop","metadata":{}}]').encode("utf-16")
        plan = self.io.preview_csv(raw, self.tags, binding_id="screen")
        self.assertTrue(plan.ok, plan.errors)
        with self.assertRaisesRegex(RuntimeError, "cancel"):
            with self.db.transaction():
                self.io.apply(self.db, "screen", plan)
                raise RuntimeError("cancel")
        self.assertFalse(self.db.pending_aliases("screen"))
        self.io.apply(self.db, "screen", plan)
        self.assertEqual(self.db.pending_aliases("screen")["tia::loop"]["symbolic_path"], "Loop")
        self.db.delete_binding("screen")
        self.assertFalse(self.db.pending_aliases("screen"))

    def test_shared_names_and_spreadsheet_import(self):
        for encoding in ("utf-16", "utf-16-le", "utf-16-be", "utf-8-sig", "gb18030"):
            for delimiter in (";", "\t", ","):
                with self.subTest(encoding=encoding, delimiter=delimiter):
                    lines = [delimiter.join(["canonical_key", "备注列", "hmi_var_name", "排序"]),
                             delimiter.join(["tia::DB.Temp", "中文", "POWER", "2"]),
                             delimiter.join(["tia::New", "新", "POWER", "3"])]
                    plan = self.io.preview_csv("\r\n".join(lines).encode(encoding), self.tags, binding_id="screen")
                    self.assertTrue(plan.ok, plan.errors)
                    self.assertEqual([u["alias_locked"] for u in plan.updates], [True, True])
        self.assertEqual(self.io.apply(self.db, "screen", plan), 2)
        updated = self.db.list_mappings("screen")
        self.assertEqual(updated[0].hmi_var_name.casefold(), updated[1].hmi_var_name.casefold())
        self.assertEqual(updated[0].hmi_var_id, 11)
        self.assertEqual(updated[1].hmi_var_id, 12)
        self.assertFalse(self.io.preview([row(self.tags[0], "$clock")], updated).ok)

    def test_optional_lock_omitted_or_blank_cells_and_unknown_columns(self):
        plan = self.io.preview_csv("规范键;变量别名;锁定;备注;描述;格式;格式\nA;x\nB;y;;1;2\nC;z;否", self.tags)
        self.assertTrue(plan.ok, plan.errors)
        self.assertEqual([(r["hmi_var_name"], r["alias_locked"]) for r in plan.updates],
                         [("x", True), ("y", True), ("z", False)])

    def test_invalid_files_produce_preview_errors(self):
        for content in ["", "canonical_key,hmi_var_name,别名,锁定\nx,alias,a,yes\n",
                        "规范键,变量别名,锁定\nA\n", "Key,Name\nfoo,x\n"]:
            self.assertFalse(self.io.preview_csv(content, self.tags).ok)
        for content in ['{}', '{', '[{"canonical_key":"x","canonical_key":"y"}]', '[1]']:
            self.assertFalse(self.io.preview_json(content, self.tags).ok)

    def test_swap_is_atomic_and_invalidates_only_changed_binding(self):
        self.db.begin_run(self.binding, "current", "manual")
        preview = self.io.preview([row(self.tags[0], "Power"), row(self.tags[1], "温度")], self.tags,
                                  binding_id="screen")
        self.assertTrue(preview.ok, preview.errors)
        self.assertEqual(self.db.list_mappings("screen"), self.tags)
        self.assertEqual(self.io.apply(self.db, "screen", AliasImportPlan.from_json(preview.to_json())), 2)
        after = self.db.list_mappings("screen")
        self.assertEqual([t.hmi_var_name for t in after], ["Power", "温度", "Fan"])
        self.assertTrue(after[0].alias_locked and after[1].alias_locked)
        self.assertEqual([t.hmi_var_id for t in after], [11, 12, 13])
        self.assertEqual([t.content_hash for t in after], [t.content_hash for t in self.tags])
        self.assertEqual(self.db.get_run("screen", "current")["status"], "superseded")
        with self.db.transaction() as conn:
            stored = conn.execute("SELECT hmi_var_name, alias_locked FROM tag_mappings WHERE hmi_var_id=11").fetchone()
        self.assertEqual(tuple(stored), ("Power", 1))

    def test_unchanged_preview_does_not_invalidate(self):
        self.db.begin_run(self.binding, "current", "manual")
        preview = self.io.preview_json(self.io.export_json(self.tags), self.tags, binding_id="screen")
        self.assertEqual(self.io.apply(self.db, "screen", preview), 0)
        self.db.assert_current("screen", "current")

    def test_stale_mismatched_and_tampered_plans(self):
        plan = self.io.preview([row(self.tags[0], "新温度")], self.tags, binding_id="screen")
        with self.assertRaises(ValueError):
            self.io.apply(self.db, "other", plan)
        tampered = AliasImportPlan.from_json(plan.to_json())
        tampered.updates[0]["hmi_var_name"] = "FAN"
        with self.assertRaises(ValueError):
            self.io.apply(self.db, "screen", tampered)
        self.db.set_alias("screen", self.tags[0].canonical_key, "手动修改")
        with self.assertRaisesRegex(ValueError, "重新预演"):
            self.io.apply(self.db, "screen", plan)
        aliases = {t.canonical_key: t.hmi_var_name for t in self.db.list_mappings("screen")}
        self.assertEqual(aliases[self.tags[0].canonical_key], "手动修改")

    def test_identical_bindings_and_edited_preview_cannot_cross_apply(self):
        self.db.save_binding(BindingConfig(binding_id="other"))
        self.db.save_mappings("other", self.tags)
        rows = [row(self.tags[0], "Changed")]
        unbound = self.io.preview(rows, self.tags)
        plan = self.io.preview(rows, self.tags, binding_id="screen")
        for wrong in (unbound, plan, replace(plan, binding_id="other")):
            with self.assertRaises(ValueError):
                self.io.apply(self.db, "other", wrong)
        for updated in ([], [row(self.tags[0], "Different")]):
            with self.assertRaisesRegex(ValueError, "重新预演"):
                self.io.apply(self.db, "screen", replace(plan, updates=updated))
        self.assertEqual(self.db.list_mappings("other"), self.tags)
        self.assertEqual(self.db.list_mappings("screen"), self.tags)

    def test_batch_preserves_sync_status_and_original_time(self):
        with self.db.transaction() as conn:
            conn.execute("UPDATE tag_mappings SET status='pending', last_synced_at='old' WHERE hmi_var_id=11")
        plan = self.io.preview_csv("规范键,别名,是否锁定\ntia::db.temp,现场温度,1\n", self.tags, binding_id="screen")
        self.assertTrue(plan.ok)
        self.assertEqual(self.io.apply(self.db, "screen", plan), 1)
        with self.db.transaction() as conn:
            stored = conn.execute("SELECT status,last_synced_at,hmi_var_name,alias_locked "
                                  "FROM tag_mappings WHERE hmi_var_id=11").fetchone()
        self.assertEqual(tuple(stored), ("pending", "old", "现场温度", 1))

    def test_sqlite_failure_rolls_back_first_update(self):
        self.db.begin_run(self.binding, "current", "manual")
        with self.db.transaction() as conn:
            conn.execute("""CREATE TRIGGER abort_second BEFORE UPDATE ON tag_mappings
                            WHEN old.hmi_var_id=12 BEGIN SELECT RAISE(ABORT, 'rollback'); END""")
        plan = self.io.preview([row(self.tags[0], "NewTemp"), row(self.tags[1], "NewPower")], self.tags,
                               binding_id="screen")
        with self.assertRaises(sqlite3.IntegrityError):
            self.io.apply(self.db, "screen", plan)
        self.assertEqual(self.db.list_mappings("screen"), self.tags)
        self.db.assert_current("screen", "current")


if __name__ == "__main__":
    unittest.main()
