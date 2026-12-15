"""Online Stu type and reference evidence. No real client or editor access."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from engine.adapters.hmi import stu_inventory as inventory
from engine.adapters.hmi.mcgs_stu import McgsStuAdapter
from engine.adapters.hmi.mcgs_stu_freetag import _channel
from engine.core.hmi_reference_scanner import VariableReferenceReport
from engine.core.reconciler import HmiVariableRecord
from engine.core.unified import _observed
from engine.ir.models import BindingConfig


class LiveTypeEvidence(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.binding = BindingConfig(hmi_mode="online_stu", hmi_project_path=str(self.root / "隔离.MCS"))
        name = "设备0_PLC_Blocks_数据块_1_工艺区_设定温度"
        channel = dict(tag_name="PLC.Blocks.数据块_1.工艺区.设定温度", var_name=name,
                       var_type=2, data_type=1, rw_dir=2)
        self.record = dict(name=name, native_type=2, native_id=8, comment="当前温度")
        device = dict(name="设备0", channels=[channel], channel_count=1)
        self.live, = McgsStuAdapter.from_catalogs({"devices": [device]}, {"records": [self.record]}, "设备0")
        self.saved = replace(self.live, canonical_type="Float32", access="RW")
        self.old = replace(_observed(self.binding, self.saved), canonical_type="Int16")
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("No external tools")))
        self.jet = self.enterContext(patch.object(inventory, "McgsStuCleanupBridge"))
        self.client = self.enterContext(patch.object(inventory.StuBridge, "from_binding"))
        self.read = self.jet.return_value.read_offline
        self.prove(self.saved)

    def prove(self, *channels, sha="a"):
        self.read.return_value = SimpleNamespace(channels=channels,
            receipt={"project_sha256": sha * 64, "table_count": 12, "roundtrip_equal": True})

    def resolve(self, *channels, sha="a", binding=None):
        return inventory._typed_online(binding or self.binding, channels, [self.old], self.root, sha * 64)

    def candidates(self, current, *, tag=None, old=None, binding=None):
        var = HmiVariableRecord(current.hmi_var_name, current.hmi_var_id, current.mcgs_kind)
        return inventory._candidates(binding or self.binding, [tag or self.old], [current], [var], [old or self.old])

    def test_subtype_is_read_from_saved_device_even_with_same_name_id_and_class(self):
        self.assertEqual(self.live.canonical_type, "")
        ch, = self.resolve(self.live)
        self.assertEqual(ch.canonical_type, "Float32")
        self.assertEqual([v.var_id for v in self.candidates(ch)], [8])
        # A hot scan can reuse the type proof but never the previous note or direction.
        hot, = self.resolve(replace(self.live, comment=" 新\r\n注释 ", rw_dir=0))
        self.assertEqual((hot.canonical_type, hot.comment, hot.access), ("Float32", "新\n注释", "RO"))
        self.read.assert_called_once()
        self.prove(replace(self.saved, canonical_type="Int16"), sha="b")
        changed, = self.resolve(self.live, sha="b")
        self.assertEqual(changed.canonical_type, "Int16")
        self.assertEqual(self.candidates(changed), [])
        self.assertEqual(self.read.call_count, 2)

    def test_type_proof_is_device_specific_and_requires_exact_identity(self):
        self.resolve(self.live)
        for key, value in (("hmi_var_id", 9), ("hmi_var_name", "另一变量"), ("mcgs_kind", 3)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "请先保存工程"):
                self.resolve(replace(self.live, **{key: value}))
        other = replace(self.binding, hmi_device="设备1", hmi_options={"device_row": 2})
        self.prove(replace(self.saved, canonical_type="Time"))
        ch, = self.resolve(self.live, binding=other)
        self.assertEqual(ch.canonical_type, "Time")
        with self.assertRaisesRegex(ValueError, "工程已改变"):
            self.resolve(self.live, sha="c")
        self.assertEqual(self.read.call_count, 3)

    def test_freetag_native_type_or_saved_ambiguous_code_and_string_capacity(self):
        binding = replace(self.binding, plc_platform="inovance_ifa")
        def point(symbol, tc, kind=2):
            return _channel(dict(path="Application.GVL." + symbol, tcode=tc, rw_dir=2, name=symbol,
                                 kind=kind, var_id=tc + 5))
        integer, real = self.resolve(point("I", 3), point("R", 9), binding=binding)
        self.assertEqual((integer.canonical_type, real.canonical_type), ("Int16", "Float32"))
        self.jet.assert_not_called()
        timer, note = point("T", 6), point("S", 11, 3)
        self.prove(replace(timer, canonical_type="Time"), replace(note, string_length=27))
        timer, note = self.resolve(timer, note, binding=binding)
        self.assertEqual((timer.canonical_type, note.canonical_type, note.string_length), ("Time", "String", 27))
        self.read.assert_called_once()
        self.prove(replace(note, canonical_type="WString"), sha="d")
        with self.assertRaisesRegex(ValueError, "请先保存工程"):
            self.resolve(point("S", 11, 3), binding=binding, sha="d")

    def test_blank_device_and_tracked_bool_add_need_neither_jet_nor_references(self):
        self.assertEqual(self.resolve(), [])
        self.old = replace(self.old, canonical_type="Bool", mcgs_kind=1)
        ch, = self.resolve(replace(self.live, mcgs_kind=1))
        self.assertEqual((ch.canonical_type, ch.access), ("Bool", "RW"))
        self.assertEqual(self.candidates(ch), [])
        self.jet.assert_not_called()
        self.client.assert_not_called()

    def test_cold_open_is_distinct_from_an_actual_permission_change(self):
        tag = replace(self.old, canonical_type="Float32", rw_dir=0, access="RO", external_writable=False)
        self.assertEqual(self.candidates(self.saved, old=tag, tag=tag), [])
        strict = replace(self.binding, s7plus_direction_policy="tia")
        self.assertTrue(self.candidates(self.saved, tag=tag, old=tag, binding=strict))
        self.assertTrue(self.candidates(self.saved, tag=replace(tag, access="RW", external_writable=True), old=tag))
        ft = replace(self.binding, plc_platform="inovance_ifa")
        old = replace(tag, platform="inovance_ifa", rw_dir=2)
        self.assertEqual(self.candidates(self.saved, old=old, tag=old, binding=ft), [])
        self.assertTrue(self.candidates(self.saved, old=replace(old, rw_dir=0), tag=old, binding=ft))
        with self.assertRaisesRegex(ValueError, "读写方向"):
            self.resolve(replace(self.live, rw_dir=9))

    def test_reference_scan_uses_current_identity_comment_type_and_direction(self):
        self.old = _observed(self.binding, self.saved)
        self.assertFalse(self.candidates(replace(self.saved, comment=" 当前温度\r\n")))
        for change in (dict(hmi_var_id=12), dict(hmi_var_name="改名后的对象"),
                       dict(hmi_channel_path="PLC.Blocks.数据块_1.新通道"), dict(comment="手工修改"),
                       dict(canonical_type="Int16"), dict(access="RO", rw_dir=0)):
            with self.subTest(change=change):
                current = replace(self.saved, **change)
                variable, = self.candidates(current)
                self.assertEqual((variable.var_id, variable.var_name), (current.hmi_var_id, current.hmi_var_name))

    def test_same_identity_type_change_runs_both_reference_checks(self):
        def read(binding, *, raw_root, records):
            records.append(self.record)
            return [self.live]
        name = self.live.hmi_var_name
        static = VariableReferenceReport(name, 8, False, (self.live.hmi_channel_path,), ("画面1",), True)
        self.client.return_value.references.return_value = {"registered_incoming_edges": [{"source": "策略1"}]}
        with (patch.object(inventory.mcgs_stu_bridge, "read_online", side_effect=read),
              patch.object(inventory, "_references", return_value={name.casefold(): static}) as scan):
            rows, _, refs = inventory.snapshot_full(self.binding, None, [self.old], "a"*64, self.root,
                                                   baseline=[self.old])
        self.assertEqual(rows[0].canonical_type, "Float32")
        scan.assert_called_once()
        self.client.return_value.references.assert_called_once_with(var_id=8, name=name, native_type=2)
        self.assertEqual(refs[name.casefold()].external_references, ("画面1", "策略1"))
