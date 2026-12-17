"""Factory spelling and write-boundary regression cases, without opening any editor."""
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engine.adapters.hmi.mcgs_stu import _add_name
from engine.adapters.hmi.mcgs_stu_bridge import _skill_root
from engine.adapters.hmi.native_aliases import _installed_pro_bridge, check_selection, check_online_budget
from engine.core.diff_engine import build_plan
from engine.core.naming import (channel_root, make_alias, native_name, native_path, planned_name, pro_paths,
                                strict_tag_name)
from engine.core.registry_db import RegistryDB
from engine.core.reconciler import HmiVariableRecord
from engine.core.unified import plan_inventory
from engine.ir.models import BindingConfig, CanonicalTagIR, HmiChannelSnapshot
from tests.external_samples import fake_pro_delivery, native_enabled


def point(name):
    return CanonicalTagIR(canonical_key="tia::" + name, symbolic_path=name, mcgs_kind=2, access="RW")


class FactoryNames(unittest.TestCase):
    @unittest.skipUnless(native_enabled() and (_skill_root() / "turnkey-location.json").is_file(),
                         "需要显式启用原生 Pro 桥并安装发布指针")
    def test_installed_pro_bridge_full_utf16_budget_including_surrogate_pairs(self):
        pointer = json.loads((_skill_root() / "turnkey-location.json").read_bytes())
        engine_sha = pointer["packaged_engine_sha256"]
        self.assertTrue(_installed_pro_bridge(engine_sha))
        self.check_budget(engine_sha)

    def test_pro_bridge_utf16_budget_with_private_fixture(self):
        self.check_budget(fake_pro_delivery(self)["packaged_engine_sha256"])

    def check_budget(self, engine_sha):
        for size in (60, 62, 64, 136, 270, 512, 514):
            name = "𠮷" + "甲" * (size // 2 - 2)
            item = point("DB.A")
            item.hmi_var_name = name
            with self.subTest(size=size):
                self.assertEqual(len(name.encode("utf-16-le")), size)
                if size <= 512:
                    check_online_budget("mcgs_pro", [item])
                    check_online_budget("mcgs_pro", [item], engine_sha256=engine_sha)
                else:
                    with self.assertRaisesRegex(ValueError, "512.*514.*offline_mcp"):
                        check_online_budget("mcgs_pro", [item], engine_sha256=engine_sha)
                self.assertEqual(item.hmi_var_name, name)

    def test_pro_pointer_each_missing_or_changed_digest_reverts_without_caching(self):
        active = json.dumps(fake_pro_delivery(self)).encode()
        small, long = {"var_name": "甲" * 31}, {"var_name": "乙" * 32}
        with TemporaryDirectory() as td, patch.dict(os.environ, {"MCGS_ENGINEERING_ROOT": td}):
            location = Path(td) / "turnkey-location.json"

            def legacy():
                check_online_budget("mcgs_pro", [small])
                self.assertFalse(_installed_pro_bridge())
                self.assertTrue(check_online_budget("mcgs_pro", [small, long]))
                with self.assertRaisesRegex(ValueError, "旧版 Pro.*62 字节.*offline_mcp"):
                    check_online_budget("mcgs_pro", [small, long], capabilities={})
                check_online_budget("mcgs_stu", [long])

            legacy()
            location.write_bytes(b"invalid")
            legacy()
            for key in ("source_manifest_sha256", "source_catalog_sha256", "packaged_engine_sha256"):
                for changed in (True, False):
                    location.write_bytes(active)
                    check_online_budget("mcgs_pro", [long])
                    data = json.loads(active)
                    part = data if key == "packaged_engine_sha256" else data["source_contract"]
                    if changed:
                        part[key] = "0" * 64
                    else:
                        del part[key]
                    location.write_text(json.dumps(data), encoding="utf-8")
                    with self.subTest(key=key, changed=changed):
                        legacy()
            old = json.loads(active)
            old.update(release="old-release", bundle_root=str(Path(old["bundle_root"]).with_name("old-release")))
            location.write_text(json.dumps(old), encoding="utf-8")
            legacy()  # Even a copied new pointer contract cannot bless an old release.
            old["source_contract"]["source_manifest_sha256"] = "b" * 64
            old["packaged_engine_sha256"] = "b" * 64
            location.write_text(json.dumps(old), encoding="utf-8")
            legacy()

    def test_pro_bridge_checks_the_selected_sources_on_disk(self):
        pointer = fake_pro_delivery(self)
        root = Path(pointer["bundle_root"]).parent
        self.assertTrue(_installed_pro_bridge(pointer["packaged_engine_sha256"].upper()))
        for record in root.glob("assets/**/*.json"):
            data = record.read_bytes()
            with self.subTest(source=record.name):
                record.unlink()
                self.assertFalse(_installed_pro_bridge())
                record.write_bytes(data + b"changed")
                self.assertFalse(_installed_pro_bridge())
                record.write_bytes(data)
                self.assertTrue(_installed_pro_bridge())

    def test_pro_feature_negotiation_independent_of_digest(self):
        row = {"var_name": "X" * 256}
        capability = "pro-s7plus-name-512/v1"
        for feature in (True, dict(state="located", registered=True), dict(supported=True), dict(available=True)):
            self.assertTrue(check_online_budget("mcgs_pro", [row], engine_sha256="a" * 64,
                capabilities={"features": {capability: feature}}))
        for feature in (False, {}, dict(registered=False), dict(state="unavailable"), dict(available=False),
                        dict(unrelated=True), dict(state="located", supported=False)):
            with self.assertRaises(ValueError):
                check_online_budget("mcgs_pro", [row], capabilities={"features": {capability: feature}})

    def test_archive_spellings_per_driver(self):
        for family, driver, path, tail in (
            ("stu", "siemens_s7plus", 'PLC.Blocks."2.触摸屏".X[0].Y/Z[1]',
             "PLC_Blocks__2_触摸屏__X_0__Y_Z_1_"),
            ("stu", "inovance_freetag", "Application.GVL.X[1][2].Y__Z[3]",
             "Application_GVL_X_1__2__Y__Z_3_"),
            ("pro", "siemens_s7plus", "PLC.Blocks.DB__A.X[1][2].Y__Z[3]",
             "PLC_Blocks_DB_A_X_1_2_Y_Z_3_"),
            ("pro", "siemens_smart200", "V100.0", "V100_0"),
            ("pro", "h5u_modbustcp", "D100", "D100"),
        ):
            with self.subTest(driver=driver, family=family):
                self.assertEqual(native_name("mcgs_" + family, driver, "主站_1", path), "主站_1_" + tail)
        self.assertEqual(native_name("mcgs_stu", "unknown", "主站", "X.Y"), "X_Y")

    def test_tree_folders_quotes_and_existing_root(self):
        tag = point("DB.X")
        suffix = 'Blocks.工艺组."DB.1".X'
        binding = BindingConfig(plc_cpu="CPU", hmi_device="主站",
                                hmi_options={"native_paths": {"DB.X": "CPU." + suffix}})
        for channels, root in (([], "CPU"), ([HmiChannelSnapshot(
                hmi_channel_path="Line2.Tags.Table.Y", hmi_var_name="别的", canonical_key="tia::Y")], "Line2")):
            item, = build_plan([], [tag], channels, binding=binding).items
            self.assertEqual(item.native_channel_path, root + "." + suffix)
            self.assertEqual(_add_name(binding, item, item.new_tag), "主站_" + root + "_Blocks_工艺组__DB_1__X")
            with self.assertRaisesRegex(ValueError, "原厂通道路径"):
                check_selection("mcgs_stu", "主站", "Other." + suffix, item.hmi_var_name, False,
                                item.native_channel_path)

    def test_station_specific_roots_and_native_marker_case(self):
        binding = BindingConfig(plc_cpu="工位A/Line-A", hmi_device="Dev2",
                                hmi_options={"root_aliases": {"工位B/Line-A": "B", "工位A/LINE-A": "A.1",
                                                              "CPU-02": "Δοκιμή"},
                                             "saved_root_alias": "Old",
                                             "native_paths": {"Temp": "Line-A.tAgS.Tabelle.Temp",
                                                              "Speed": "cpu-02.bLoCkS.DB.Speed"}})
        channels = [HmiChannelSnapshot(hmi_channel_path=s) for s in ("A.1.TAGS.Tabelle.Temp", "B.blocks.DB.X")]
        self.assertIsNone(channel_root(channels))
        self.assertEqual(channel_root(channels[:1]), "A.1")
        self.assertEqual(native_path(binding, point("Temp")), "A.1.tAgS.Tabelle.Temp")
        self.assertEqual(native_path(binding, point("Speed"), "A.1"), "Δοκιμή.bLoCkS.DB.Speed")
        self.assertEqual(strict_tag_name(point("A.1.tAgS.Tabelle.Σ-温度")), "Σ_温度")
        for kind in ("TAGTABLE", "tag_table", "PLc_TaG_tAbLe"):
            tag = replace(point("Tabelle.Drehzahl"), container_kind=kind, container_name="Tabelle")
            self.assertEqual(native_path(binding, tag), "A.1.Tags.Tabelle.Drehzahl")
            self.assertEqual(strict_tag_name(tag), "Drehzahl")
        direct = replace(binding, hmi_options={"native_paths": {"Temp": "Line-A.Blocks.DB.Temp"}})
        self.assertEqual(native_path(direct, point("Temp")), "Line-A.Blocks.DB.Temp")
        self.assertEqual(native_path(direct, point("tAgS.T.X")), "Line-A.tAgS.T.X")
        auto = BindingConfig(hmi_options={"root_aliases": {"Line-A": "工位.1"}})
        self.assertEqual(native_path(auto, point("DB.X")), "工位.1.Blocks.DB.X")
        check_selection("mcgs_pro", "Dev2", "工位.1.Blocks.DB.X", "位置_X", False, "工位.1.bLOCKS.DB.X")
        with self.assertRaisesRegex(ValueError, "通道路径"):
            check_selection("mcgs_pro", "Dev2", "工位.1.Blocks.DB.Y", "位置_X", True, "工位.1.bLOCKS.DB.X")
        check_selection("mcgs_pro", "Dev2", "工位.1.Blocks.DB.Y", "用户别名", False)
        with self.assertRaisesRegex(ValueError, "通道路径"):
            check_selection("mcgs_pro", "Dev2", "", "用户别名", True)

    def test_pro_groups_are_scoped_by_cpu_and_observed_table(self):
        raw = {"DB.A": "北.1.bLocKs.Folder.DB.A", "DB.B": "北.1.Blocks.Folder.DB.B",
               "DB.Z": "南.Blocks.Folder.DB.Z", "X": "北.1.tags.Table123.X",
               "Y": "北.1.Tags.Table123.Y", "Z": "南.Tags.Table123.Z"}
        existing = [HmiChannelSnapshot(symbolic_path="DB.A", hmi_channel_path="North.Blocks.DB.A"),
                    HmiChannelSnapshot(symbolic_path="X", hmi_channel_path="North.TAGS.汇总.X")]
        mapped = pro_paths(raw, existing)
        self.assertEqual(mapped["DB.B"], "北.1.Blocks.DB.B")
        self.assertEqual(mapped["Y"], "北.1.Tags.汇总.Y")
        self.assertEqual((mapped["Z"], mapped["DB.Z"]), (raw["Z"], raw["DB.Z"]))
        other = HmiChannelSnapshot(symbolic_path="Y", hmi_channel_path="North.Tags.其他.Y")
        with self.assertRaisesRegex(ValueError, "不唯一"):
            pro_paths(raw, existing + [other])

    def test_dotted_root_rechecked_for_native_locked_and_rule_names(self):
        observed = HmiChannelSnapshot(hmi_channel_path="实际.工位.2.tAgS.表.甲.Y", hmi_var_name="Y")
        for platform in ("mcgs_stu", "mcgs_pro"):
            for mode in ("factory", "rule", "locked"):
                with self.subTest(platform=platform, mode=mode):
                    options = {"native_paths": {"DB.X": "CPU.02.Blocks.DB.X"}}
                    if mode != "factory":
                        options["naming_rules"] = {"steps": [
                            {"kind": "prefix", "pattern": "DB.", "replacement": "温度_"}]}
                    binding = BindingConfig(hmi_platform=platform, hmi_driver="siemens_s7plus",
                                            plc_cpu="站点/CPU.02", hmi_device="Dev2", hmi_options=options)
                    tag = point("DB.X")
                    if mode == "locked":
                        tag = replace(tag, alias_locked=True, hmi_var_name="@现场通信状态")
                    item, = build_plan([], [tag], [observed], binding=binding).items
                    self.assertEqual(item.native_channel_path, "实际.工位.2.Blocks.DB.X")
                    expected = {"factory": "Dev2_实际_工位_2_Blocks_DB_X",
                                "rule": "温度_X", "locked": "@现场通信状态"}[mode]
                    self.assertEqual(_add_name(binding, item, item.new_tag), expected)
                    check_selection(platform, "Dev2", "实际.工位.2.bLoCkS.DB.X", expected,
                                    item.alias_locked, item.native_channel_path)
                    with self.assertRaisesRegex(ValueError, "原厂通道"):
                        _add_name(binding, replace(item, native_channel_path="实际.工位.2.Blocks.DB.Y"), item.new_tag)
                    with self.assertRaisesRegex(ValueError, "通道路径"):
                        check_selection(platform, "Dev2", "实际.工位.3.Blocks.DB.X", expected,
                                        item.alias_locked, item.native_channel_path)
                    with self.assertRaises(ValueError):
                        _add_name(binding, replace(item, hmi_var_name="其他"), item.new_tag)

    def test_root_equal_to_cpu_with_dotted_or_reserved_table_literal(self):
        b = BindingConfig(plc_cpu="A.1", hmi_driver="siemens_s7plus", hmi_device="Dev")
        for table in ("过程 1.β", "A.1", "Table", "Blocks", "Tags", "温度-表", "工段.Tags.1"):
            raw = table + ".Motor.Speed"
            qualified = "A.1.Tags." + raw
            for text in (raw, qualified):
                tag = replace(point(text), container_kind="TAG_TABLE", container_name=table)
                with self.subTest(table=table, symbol=text):
                    self.assertEqual(strict_tag_name(tag), "Motor_Speed")
                    self.assertEqual(native_path(b, tag), qualified)
                    item, = build_plan([], [tag], binding=b).items
                    self.assertEqual(item.native_channel_path, qualified)
                    self.assertEqual(_add_name(b, item, item.new_tag), item.hmi_var_name)
        self.assertEqual(strict_tag_name(point('A.1.tAGS."工段.1".Motor.Speed')), "Motor_Speed")

    def test_dotted_table_projection_uses_complete_member_on_the_selected_cpu(self):
        paths = {"X": "A.1.Tags.设备.位号.X", "Motor.Speed": "A.1.Tags.设备.位号.Motor.Speed",
                 "Y": "B.2.Tags.设备.位号.Y", "Z": "A.1.Tags.设备.位号2.Z"}
        old = HmiChannelSnapshot(symbolic_path="Motor.Speed",
                                 hmi_channel_path="甲.1.tAgS.历史.表.Motor.Speed")
        projected = pro_paths(paths, [old])
        self.assertEqual(projected["X"], "A.1.Tags.历史.表.X")
        self.assertEqual(projected["Motor.Speed"], "A.1.Tags.历史.表.Motor.Speed")
        self.assertEqual((projected["Y"], projected["Z"]), (paths["Y"], paths["Z"]))

    def test_detached_pro_projection_survives_review_and_live_path_check(self):
        for branch, old_table, prefix in (("Tags", "归档表.1.", ""), ("Blocks", "", "DB.")):
            for naming in ("native", "locked", "custom"):
                symbols = [prefix + letter for letter in ("X", "Y")]
                opts = {"native_paths_file": "synthetic", "native_paths": {
                    s: f"A.1.{branch}.Group.1.{s}" for s in symbols}}
                if naming == "custom":
                    opts["naming_rules"] = {"steps": [
                        {"kind": "regex", "pattern": "^", "replacement": "成员_"}]}
                b = BindingConfig(hmi_device="Dev", plc_cpu="A.1", hmi_driver="siemens_s7plus",
                                  hmi_platform="mcgs_pro", hmi_options=opts)
                tags = [replace(point(s), canonical_type="Float32") for s in symbols]
                if naming == "locked":
                    tags[1] = replace(tags[1], hmi_var_name="自选名", alias_locked=True)
                saved = f"北.2.{branch}.{old_table}"
                seen = HmiChannelSnapshot(canonical_key=tags[0].canonical_key, symbolic_path=symbols[0],
                                          hmi_channel_path=saved + symbols[0], hmi_var_name="旧名",
                                          hmi_var_id=3, mcgs_kind=2, access="RW", canonical_type="Float32")
                with self.subTest(branch=branch, naming=naming):
                    plan, _ = plan_inventory(b, "run", [], tags, [seen], [HmiVariableRecord("旧名", 3, 2)], {})
                    item, = [i for i in plan.items if i.action == "ADD"]
                    self.assertEqual(item.native_channel_path, saved + symbols[1])
                    name = _add_name(b, item, item.new_tag)
                    self.assertEqual(name, item.hmi_var_name)
                    check_selection("mcgs_pro", "Dev", saved + symbols[1], name, item.alias_locked,
                                    item.native_channel_path)
                    with self.assertRaisesRegex(ValueError, "原厂通道"):
                        _add_name(b, replace(item, native_channel_path=saved + symbols[0]), item.new_tag)
                    with self.assertRaisesRegex(ValueError, "通道路径"):
                        check_selection("mcgs_pro", "Dev", "其他.1." + branch + "." + old_table + symbols[1],
                                        name, item.alias_locked, item.native_channel_path)

    def test_auto_follows_observed_driver_not_the_plc_source(self):
        tag = point("DB.X")
        for platform, module, path in (("tia_portal", "AM600_FreeTag.2.ui", "DB.X"),
                                        ("tabular_plc", "S7Plus.3.ui", "Line-A.Blocks.DB.X")):
            binding = BindingConfig(plc_platform=platform, plc_cpu="Line-A", hmi_device="Dev2",
                                    hmi_options={"observed_ui_module": module})
            with self.subTest(module=module):
                self.assertEqual(native_path(binding, tag), path)
                self.assertEqual(planned_name(binding, tag), "Dev2_" + path.replace("-", "_").replace(".", "_"))
        unknown = replace(binding, hmi_options={"observed_ui_module": "Unknown.ui"})
        self.assertEqual(planned_name(unknown, tag), "DB_X")

    def test_native_rule_uses_channel_independent_spelling(self):
        rule = {"steps": [{"kind": "prefix", "pattern": "DB.", "replacement": "位置_", "comment": "中文"}]}
        for driver, expected in (("siemens_s7plus", "CPU-02.Blocks.DB.X"),
                                 ("inovance_freetag", "DB.X")):
            binding = BindingConfig(hmi_driver=driver, hmi_device="Dev2", plc_cpu="CPU-02",
                                    hmi_options={"naming_rules": rule})
            tag = point("DB.X")
            plan, _ = plan_inventory(binding, "run", [], [tag], [], [], {})
            item, = plan.items
            self.assertEqual(item.native_channel_path, expected)
            self.assertEqual(planned_name(binding, tag), "位置_X")
            self.assertEqual(_add_name(binding, item, item.new_tag), "位置_X")
            if driver == "siemens_s7plus":
                check_selection("mcgs_stu", "Dev2", expected, item.hmi_var_name, False, expected)
                with self.assertRaisesRegex(ValueError, "系统保护"):
                    check_selection("mcgs_stu", "Dev2", expected, "$clock", True, expected)

    def test_imported_aliases_precede_native_rules_without_changing_keys(self):
        db = RegistryDB(":memory:")
        self.addCleanup(db.close)
        rules = {"steps": [{"kind": "prefix", "pattern": "DB.", "replacement": "Other_"}]}
        for driver in ("siemens_s7plus", "inovance_freetag"):
            db.save_binding(BindingConfig(binding_id=driver, hmi_driver=driver, hmi_device="-Dev",
                                          plc_cpu="站点/CPU-02", hmi_options={"naming_rules": rules}))
            tags = [point("DB.X"), point("DB.Y")]
            for tag in tags:
                db.set_alias(driver, tag.canonical_key.upper(), "共享变量")
            binding = db.get_binding(driver)
            plan, _ = plan_inventory(binding, "run", db.list_mappings(driver), tags, [], [], {})
            self.assertEqual(len({item.native_channel_path for item in plan.items}), 2)
            self.assertEqual({item.canonical_key for item in plan.items}, {t.canonical_key for t in tags})
            for item in plan.items:
                self.assertFalse(item.cleanup_mode, item.reason)
                self.assertTrue(item.alias_locked)
                self.assertEqual(item.execution_tier, "require_confirm")
                self.assertEqual(_add_name(binding, item, item.new_tag), "共享变量")

    def test_unlocked_imported_spelling_wins_over_rule_until_first_bind(self):
        db = RegistryDB(":memory:")
        self.addCleanup(db.close)
        rule = {"steps": [{"kind": "prefix", "pattern": "DB.", "replacement": "Other_"}]}
        db.save_binding(BindingConfig(binding_id="local", hmi_driver="inovance_freetag",
                                      hmi_device="Dev2", hmi_options={"naming_rules": rule}))
        tag = point("DB.X")
        db.set_alias("local", tag.canonical_key, "用户_选择", locked=False)
        binding = db.get_binding("local")
        plan, _ = plan_inventory(binding, "run", [], [tag], [], [], {})
        item, = plan.items
        self.assertFalse(item.alias_locked)
        self.assertEqual(_add_name(binding, item, item.new_tag), "用户_选择")
        self.assertEqual(item.native_channel_path, tag.symbolic_path)

    def test_imported_lock_change_is_rechecked_even_when_alias_matches(self):
        db = RegistryDB(":memory:")
        self.addCleanup(db.close)
        tag = point("DB.New")
        binding = BindingConfig(binding_id="key", plc_cpu="A.1", hmi_device="Dev2")
        db.save_binding(binding)
        db.set_alias("key", tag.canonical_key, "设备状态")
        binding = db.get_binding("key")
        item, = build_plan([], [tag], binding=binding).items
        self.assertEqual(_add_name(binding, item, item.new_tag), "设备状态")
        db.set_alias("key", tag.canonical_key, "设备状态", locked=False)
        with self.assertRaisesRegex(ValueError, "锁定状态已变化"):
            _add_name(db.get_binding("key"), item, item.new_tag)
        binding = db.get_binding("key")
        item, = build_plan([], [tag], binding=binding).items
        self.assertFalse(item.alias_locked)
        self.assertEqual(_add_name(binding, item, item.new_tag), "设备状态")
        db.set_alias("key", tag.canonical_key, "别的名", locked=False)
        with self.assertRaisesRegex(ValueError, "已变化"):
            _add_name(db.get_binding("key"), item, item.new_tag)

    def test_unicode_keywords_and_utf16_capacity(self):
        for text, result in (("München.Δοκιμή-한글_日本", "München_Δοκιμή_한글_日本"),
                             ("if", "PLC_if"), ("3mA", "PLC_3mA"), ("。-", "PLC_Tag")):
            self.assertEqual(make_alias(text), result)
        self.assertEqual(native_name("mcgs_stu", "inovance_freetag", "隔离-一", "Δ.한글-A"), "隔离_一_Δ_한글_A")
        longest = "𠮷" * 128
        self.assertEqual(make_alias(longest, allow_hash_fallback=True), longest)
        longer = longest + "X"
        self.assertEqual(make_alias(longer), longer)
        compact = make_alias(longer, allow_hash_fallback=True)
        self.assertLessEqual(len(compact.encode("utf-16-le")), 512)
        self.assertNotIn("\ufffd", compact)
        self.assertEqual(compact, make_alias(longer, allow_hash_fallback=True))

    def test_casefold_occupancy_and_batch_collision_block_without_hash(self):
        binding = BindingConfig(hmi_device="设备0", plc_cpu="PLC")
        plan, _ = plan_inventory(binding, "run", [], [point("DB.X")], [],
                                 [HmiVariableRecord("设备0_plc_blocks_db_x", 17, 2)], {})
        item, = plan.items
        self.assertEqual((item.cleanup_mode, item.execution_tier, item.hmi_var_name),
                         ("name_conflict", "require_confirm", ""))
        plan = build_plan([], [point("DB.A.B"), point("DB.A_B")], binding=binding)
        self.assertEqual(len(plan.items), 2)
        self.assertTrue(all(i.cleanup_mode == "name_conflict" and not i.hmi_var_name for i in plan.items))

    def test_stu_online_limit_is_separate_from_storage(self):
        for size in (70, 512, 514):
            tag = point("DB.X")
            expected = "设备0_PLC_Blocks_DB_X"
            extra = "甲" * (size // 2 - len(expected))
            tag = replace(tag, symbolic_path=tag.symbolic_path + extra)
            item, = build_plan([], [tag], binding=BindingConfig(hmi_device="设备0", plc_cpu="PLC")).items
            self.assertEqual(item.hmi_var_name, expected + extra)
            if size <= 512:
                check_online_budget("mcgs_stu", [item])
            else:
                with self.assertRaisesRegex(ValueError, "512.*offline_mcs"):
                    check_online_budget("mcgs_stu", [item])

    def test_missing_native_symbol_cannot_be_guessed_from_display_name(self):
        binding = BindingConfig(hmi_device="设备0", hmi_options={"native_paths_file": "verified", "native_paths": {}})
        item, = build_plan([], [point("DB.X")], binding=binding).items
        self.assertEqual((item.execution_tier, item.hmi_var_name), ("require_confirm", ""))
        self.assertIn("未唯一匹配", item.reason)

    def test_read_only_family_does_not_invent_a_factory_prefix(self):
        binding = BindingConfig(plc_platform="tabular_plc", hmi_driver="modbus_tcp")
        item, = build_plan([], [point("Bus.Temperature")], binding=binding).items
        self.assertIn("unverified", item.reason)
        self.assertEqual(item.hmi_var_name, "Bus_Temperature")

    def test_pro_subtype_evidence_does_not_extend_to_other_modules(self):
        tag = replace(point("Bus.Temp"), logical_address="D100.5")
        for driver, module, expected in (
            ("modbus_tcp", "h5u_modbustcp.ui", "设备0_D100.5"),
            ("modbus_tcp", "modbustcp.ui", "Bus_Temp"),
            ("siemens_smart200", "smart200_ex.ui", "设备0_D100_5"),
            ("siemens_smart200", "s7_200ppi.ui", "Bus_Temp"),
        ):
            binding = BindingConfig(hmi_device="设备0", plc_platform="tabular_plc", hmi_platform="mcgs_pro",
                                    hmi_driver=driver, hmi_options={"observed_ui_module": module})
            item, = build_plan([], [tag], binding=binding).items
            self.assertEqual(item.hmi_var_name, expected)
            self.assertIn("unverified", item.reason)

    def test_freetag_multidimensional_channel_spelling(self):
        tag = point("Application.混料.阵列[1,2,3]")
        binding = BindingConfig(plc_platform="inovance_ifa", hmi_device="设备0")
        item, = build_plan([], [tag], binding=binding).items
        self.assertEqual(item.native_channel_path, "Application.混料.阵列[1][2][3]")
        self.assertEqual(item.hmi_var_name, "设备0_Application_混料_阵列_1__2__3_")
