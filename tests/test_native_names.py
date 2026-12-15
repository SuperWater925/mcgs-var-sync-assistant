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
from engine.adapters.hmi.native_aliases import check_selection, check_online_budget
from engine.core.diff_engine import build_plan
from engine.core.naming import native_name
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
        engine_sha = "e71adbb8104367a487e963ad05721738e10456dea0702f374c4647a6cab4ba83"
        self.assertEqual(pointer["packaged_engine_sha256"], engine_sha)
        self.check_budget(engine_sha)

    def test_pro_bridge_utf16_budget_with_private_fixture(self):
        self.check_budget(fake_pro_delivery(self)["packaged_engine_sha256"])

    def check_budget(self, engine_sha):
        for size in (62, 64, 136, 270, 512, 514):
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
                with self.assertRaisesRegex(ValueError, "旧版 Pro.*62 字节.*offline_mcp"):
                    check_online_budget("mcgs_pro", [small, long])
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
            old.update(release="1212pros7plus", bundle_root=str(Path(old["bundle_root"]).with_name("1212pros7plus")))
            location.write_text(json.dumps(old), encoding="utf-8")
            legacy()  # Even a copied new pointer contract cannot bless an old release.
            old["source_contract"]["source_manifest_sha256"] = "771aa1fa9e91f023c64ec493cee4a582e28679f85f7f5497d877bb4168e79f54"
            old["packaged_engine_sha256"] = "c31ccd6e86a25c30ca2613b9db7a6c64971c4e31f4978827f43d37e620724e5d"
            location.write_text(json.dumps(old), encoding="utf-8")
            legacy()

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
        with self.assertRaisesRegex(ValueError, "unverified"):
            native_name("mcgs_stu", "unknown", "主站", "X.Y")

    def test_tree_folders_quotes_and_existing_root(self):
        tag = point("DB.X")
        suffix = 'Blocks.工艺组."DB.1".X'
        binding = BindingConfig(plc_cpu="CPU", hmi_device="主站",
                                hmi_options={"native_paths": {"DB.X": "CPU." + suffix}})
        for channels, root in (([], "PLC"), ([HmiChannelSnapshot(
                hmi_channel_path="Line2.Tags.Table.Y", hmi_var_name="别的", canonical_key="tia::Y")], "Line2")):
            item, = build_plan([], [tag], channels, binding=binding).items
            self.assertEqual(item.native_channel_path, root + "." + suffix)
            self.assertEqual(_add_name(binding, item, item.new_tag), "主站_" + root + "_Blocks_工艺组__DB_1__X")
            with self.assertRaisesRegex(ValueError, "原厂通道路径"):
                check_selection("mcgs_stu", "主站", "Other." + suffix, item.hmi_var_name, False,
                                item.native_channel_path)

    def test_casefold_occupancy_and_batch_collision_block_without_hash(self):
        binding = BindingConfig()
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
            item, = build_plan([], [tag], binding=BindingConfig()).items
            self.assertEqual(item.hmi_var_name, expected + extra)
            if size <= 512:
                check_online_budget("mcgs_stu", [item])
            else:
                with self.assertRaisesRegex(ValueError, "512.*offline_mcs"):
                    check_online_budget("mcgs_stu", [item])

    def test_missing_native_symbol_cannot_be_guessed_from_display_name(self):
        binding = BindingConfig(hmi_options={"native_paths_file": "verified", "native_paths": {}})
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
            binding = BindingConfig(plc_platform="tabular_plc", hmi_platform="mcgs_pro",
                                    hmi_driver=driver, hmi_options={"observed_ui_module": module})
            item, = build_plan([], [tag], binding=binding).items
            self.assertEqual(item.hmi_var_name, expected)
            self.assertIn("unverified", item.reason)

    def test_freetag_multidimensional_channel_spelling(self):
        tag = point("Application.混料.阵列[1,2,3]")
        binding = BindingConfig(plc_platform="inovance_ifa")
        item, = build_plan([], [tag], binding=binding).items
        self.assertEqual(item.native_channel_path, "Application.混料.阵列[1][2][3]")
        self.assertEqual(item.hmi_var_name, "设备0_Application_混料_阵列_1__2__3_")
