"""Check compiled channel IDs independently of the online catalog's name joins."""
from dataclasses import replace
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Record
import unittest
from unittest.mock import patch

from engine.adapters.hmi.mcgs_stu_bridge import _sha
from engine.adapters.hmi.mcgs_stu_cleanup import McgsStuCleanupBridge, _Archive
from engine.ir.models import BindingConfig
from tests.external_samples import native_enabled, sample
from tests.stu_samples import four_point_sample


def fake_archive():
    def alias(name):
        return Record(value=name)

    archive = _Archive.__new__(_Archive)
    archive.name = "设备0"
    archive.names = {"设备0_通讯状态": Record(name=alias("设备0_通讯状态"), kind=1, id=4),
                     "温度": Record(name=alias("温度"), kind=2, id=12)}
    archive.status = Record(ch_index=-2, hmi_name=alias("设备0_通讯状态"), obj_kind=1, obj_id=4, bound_flag=-1)
    archive.channels = [Record(plc_tag=alias("PLC.Blocks.DB.T"), hmi_name=alias("温度"),
                               ch_index=0, obj_id=12, obj_kind=2, bound_flag=-1)]
    archive.other_windows = {}
    return archive


class CompiledIds(unittest.TestCase):
    def test_no_fallback_to_name_for_uncompiled_or_stale_user_slots(self):
        ar = fake_archive()
        self.assertTrue(ar.verify_compiled_ids()["channel_obj_ids_verified"])
        channel, = ar.channels
        for ident, flag in ((0, 0), (0, -1), (12, 0), (13, -1), (0xffffffff, -1)):
            with self.subTest(ident=ident, flag=flag), self.assertRaisesRegex(ValueError, "原始变量编号"):
                channel.obj_id, channel.bound_flag = ident, flag
                ar.verify_compiled_ids()

    def test_status_sentinel_and_sibling_device(self):
        ar = fake_archive()
        peer = fake_archive()
        peer.name = "设备1"
        ar.other_windows = {"2": peer}
        ar.status.obj_id = peer.status.obj_id = 0xffffffff
        peer.status.hmi_name.value = ""
        self.assertEqual(ar.verify_compiled_ids()["compiled_channel_count"], 2)
        peer.channels[0].obj_id = 13
        with self.assertRaisesRegex(ValueError, "设备1"):
            ar.verify_compiled_ids()
        ar.other_windows.clear()
        ar.status.obj_id = 5
        with self.assertRaisesRegex(ValueError, "通讯状态"):
            ar.verify_compiled_ids()
        ar.status.obj_id = ar.status.bound_flag = 0
        with self.assertRaisesRegex(ValueError, "通讯状态"):
            ar.verify_compiled_ids()

    def test_old_worker_receipt_cannot_attest_compiled_ids(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        mcs = work / "fixture.MCS"
        mcs.write_bytes(b"local")
        binding = BindingConfig(hmi_device="设备0", hmi_mode="offline_mcs", hmi_project_path=str(mcs))
        bridge = McgsStuCleanupBridge(work_root=work)
        old = dict(channels=[], variables=[], reference_map={}, receipt={"table_count": 3})
        with patch.object(bridge, "_stage", return_value=old):
            bridge.read_offline(binding)
            with self.assertRaisesRegex(ValueError, "独立核验"):
                bridge.read_offline(binding, require_compiled_ids=True)


class IsolatedCompiledIds(unittest.TestCase):
    def isolate(self, source, binding):
        source = Path(source)
        digest = _sha(source)
        self.addCleanup(lambda: self.assertEqual(_sha(source), digest))
        work = Path(self.enterContext(TemporaryDirectory(prefix="stu-id-check-")))
        staged = Path(shutil.copyfile(source, work / "private.MCS"))
        self.assertFalse(source.samefile(staged))
        self.addCleanup(lambda: self.assertEqual(_sha(staged), digest))
        return McgsStuCleanupBridge(work_root=work), replace(binding, hmi_project_path=str(staged))

    def check_bound(self, source, binding, count):
        bridge, b = self.isolate(source, binding)
        inventory = bridge.read_offline(b, require_compiled_ids=True)
        from engine.adapters.hmi.jet_inventory import _tables
        from engine.core.hmi_reference_scanner import _Jet
        self.assertEqual(inventory.receipt["table_count"], len(_tables(_Jet(Path(b.hmi_project_path).read_bytes()))))
        self.assertTrue(inventory.receipt["channel_obj_ids_verified"])
        self.assertEqual(inventory.receipt["compiled_channel_count"], count)
        self.assertEqual(len(inventory.channels), count)
        self.assertEqual(inventory.receipt["dangling_channel_count"], 0)
        self.assertFalse(inventory.receipt["native_compile_verified"])

    @unittest.skipUnless(native_enabled() and four_point_sample().is_file(), "需要原厂隔离样本")
    def test_uncompiled_g2_still_readable_for_planning_only(self):
        b = BindingConfig(hmi_device="设备0", hmi_mode="offline_mcs", plc_cpu="G2_PLC_1")
        reader, b = self.isolate(four_point_sample(), b)
        self.assertEqual(len(reader.read_offline(b).channels), 4)
        with self.assertRaisesRegex(RuntimeError, "原始变量编号"):
            reader.read_offline(b, require_compiled_ids=True)

    @unittest.skipUnless(native_enabled() and sample("R8_PROJECT").is_file(), "需要 R8 隔离样本")
    def test_s7plus_with_unbound_status(self):
        self.check_bound(sample("R8_PROJECT"),
                         BindingConfig(hmi_device="设备0", hmi_mode="offline_mcs"), 7329)

    @unittest.skipUnless(native_enabled() and sample("FREETAG_PROJECT").is_file(), "需要 FreeTag 隔离样本")
    def test_freetag_wire_ids(self):
        self.check_bound(sample("FREETAG_PROJECT"),
                         BindingConfig(hmi_device="设备0", plc_platform="inovance_ifa", hmi_mode="offline_mcs"), 1264)
