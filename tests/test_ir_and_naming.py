import hashlib
import json
import unittest
from dataclasses import replace

from engine.core.naming import HMI_NAME_BYTES, allocate_hmi_name, make_alias, strict_tag_name
from engine.ir.models import (
    BindingConfig, CanonicalTagIR, DiffAction, DiffItem, HmiChannelSnapshot, SyncPlan,
)


class ModelTests(unittest.TestCase):
    def test_hybrid_and_absolute_roundtrip(self):
        tags = [
            CanonicalTagIR(canonical_key="tia::DB10.温度[3]", symbolic_path="DB10.温度[3]",
                           symbol_parts=["DB10", "温度", [3]], addressing_mode="hybrid",
                           array_dimensions=[{"lower": 1, "upper": 3}], db_number=10,
                           db_bit_offset=32, logical_address="%DB10.DBW4",
                           iec_type="Int", canonical_type="Int16", mcgs_kind=2,
                           comments_by_locale={"zh-CN": "炉温", "en-US": "Temperature"}),
            CanonicalTagIR(platform="modbus", canonical_key="modbus::40001",
                           addressing_mode="absolute", register_type="holding",
                           address_area="4x", byte_offset=2, bit_offset=7, byte_order="BE"),
        ]
        for tag in tags:
            with self.subTest(platform=tag.platform):
                self.assertEqual(tag.schema_version, 2)
                self.assertEqual(tag.normalized_key, tag.canonical_key.casefold())
                self.assertEqual(CanonicalTagIR.from_json(tag.to_json()), tag)
                self.assertEqual(tag.content_hash,
                                 replace(tag, hmi_var_name="人工别名", alias_locked=True,
                                         source_file="other.xml", content_hash="").content_hash)
                self.assertNotEqual(tag.content_hash, replace(tag, comment="changed", content_hash="").content_hash)

    def test_persisted_plan_and_public_contract(self):
        tag = CanonicalTagIR(canonical_key="tia::炉温", symbolic_path="炉温")
        item = DiffItem(action=DiffAction.ADD, new_tag=tag, execution_tier="auto_apply")
        plan = SyncPlan(binding_id="demo", items=[item])
        copy = SyncPlan.from_json(plan.to_json())
        self.assertEqual(copy, plan)
        self.assertIsInstance(copy.items[0].new_tag, CanonicalTagIR)
        public = json.loads(json.dumps(copy.public_dict()))
        self.assertEqual(public["summary"], {"total_items": 1, "auto_apply_count": 1,
                                            "require_confirm_count": 0, "by_action": {"ADD": 1}})
        self.assertEqual(public["items"][0]["action"], "ADD")
        self.assertNotIn("new_tag", public["items"][0])
        self.assertNotIn("old_tag", public["items"][0])

    def test_binding_and_snapshot(self):
        binding = BindingConfig(name="测试", plc_filter={"include": ["工艺"]})
        channel = HmiChannelSnapshot(hmi_var_id=2, references=["画面 1", "报警"])
        for model in (binding, channel):
            self.assertEqual(type(model).from_json(model.to_json()), model)
        self.assertEqual(binding.sync_policy, "option_a")
        self.assertEqual(binding.s7plus_direction_policy, "native")
        for kwargs in ({"binding_id": "../x"}, {"sync_policy": "auto"}, {"auto_watch_enabled": "false"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                BindingConfig(**kwargs)


class NamingTests(unittest.TestCase):
    def test_budget_and_supplementary_han_boundary(self):
        self.assertEqual(HMI_NAME_BYTES, 62)
        exact = "炉" * 31
        self.assertEqual(make_alias(exact), exact)
        long = "炉" * 19 + "𠀀" * 7  # 20 UTF-16 units would cut a surrogate pair
        self.assertEqual(make_alias(long), long)
        name = make_alias(long, allow_hash_fallback=True)
        self.assertLessEqual(len(name.encode("utf-16-le")), 62)
        self.assertRegex(name, r"^炉{19}_[0-9a-f]{10}$")
        self.assertEqual(make_alias(long, allow_hash_fallback=True), name)

    def test_strict_plc_table_names_and_structured_paths(self):
        for path, expected in (("急停", "急停"), ("Q13_7", "Q13_7"), ("_Status_", "_Status_"),
                               ("PLC.Tags.默认变量表.Q13_7", "Q13_7"),
                               ("默认变量表.急停", "急停")):
            tag = CanonicalTagIR(symbolic_path=path, container_kind="plc_tag_table",
                                 container_name="默认变量表", hmi_channel_path="设备0.错误前缀")
            self.assertEqual(strict_tag_name(tag), expected)
        for path, expected in (("DB1.轴[0].位置", "DB1_轴_0_位置"),
                               ("数据块_1.温度设定", "数据块_1_温度设定"),
                               ("DB_2.位置[2,3]", "DB_2_位置_2_3")):
            tag = CanonicalTagIR(symbolic_path=path, container_kind="global_db")
            self.assertEqual(strict_tag_name(tag), expected)
        self.assertEqual(strict_tag_name(CanonicalTagIR(symbolic_path="𠀀" * 16)), "𠀀" * 16)
        for invalid in ("if", "20mA", "._-"):
            with self.assertRaisesRegex(ValueError, "别名"):
                make_alias(invalid)

    def test_casefold_and_stable_native_digest_retries(self):
        self.assertEqual(make_alias("DB_工艺.温度设定"), "DB_工艺_温度设定")
        self.assertEqual(make_alias("if", allow_hash_fallback=True), "PLC_if")
        self.assertEqual(make_alias("20mA", allow_hash_fallback=True), "PLC_20mA")
        self.assertEqual(make_alias("._-", allow_hash_fallback=True), "PLC_Tag")
        path = "db.Temp"
        first = "db_Temp_" + hashlib.sha256(b"db.Temp\x000").hexdigest()[:10]
        second = "db_Temp_" + hashlib.sha256(b"db.Temp\x001").hexdigest()[:10]
        with self.assertRaisesRegex(ValueError, "重名"):
            make_alias(path, ["DB_TEMP"])
        self.assertEqual(make_alias(path, ["DB_TEMP"], allow_hash_fallback=True), first)
        reserved = {"db_temp"}
        with self.assertRaisesRegex(ValueError, "重名"):
            allocate_hmi_name(path, path, reserved)
        self.assertEqual(reserved, {"db_temp"})
        self.assertEqual(allocate_hmi_name(path, path, reserved, allow_hash_fallback=True), first)
        self.assertEqual(allocate_hmi_name(path, path, reserved, allow_hash_fallback=True), second)
        self.assertEqual(reserved, {"db_temp", first.casefold(), second.casefold()})

    def test_locked_alias_is_not_regenerated(self):
        self.assertEqual(make_alias("DB.X", ["旧设定"], alias_locked=True,
                                    hmi_var_name="旧设定"), "旧设定")
        with self.assertRaises(ValueError):
            make_alias("DB.X", alias_locked=True)
        self.assertEqual(make_alias("DB.X", alias_locked=True, hmi_var_name="甲" * 32), "甲" * 32)
