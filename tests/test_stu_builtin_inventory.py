"""Online Stu inventory fixtures. No queue, project files or editor calls."""
from unittest import TestCase
from unittest.mock import call, patch

from engine.adapters.hmi import stu_inventory
from engine.ir.models import BindingConfig, CanonicalTagIR, HmiChannelSnapshot


class StuBuiltinInventoryTests(TestCase):
    def setUp(self):
        self.enterContext(patch("subprocess.run", side_effect=AssertionError("No native calls")))
        self.bridge = self.enterContext(patch.object(stu_inventory.StuBridge, "from_binding"))
        self.catalog = self.enterContext(patch.object(stu_inventory.mcgs_stu_bridge, "read_online"))
        self.catalog.side_effect = self._read
        self.builtins = ("$InputSTime", "$InputETime", "$InputUser1", "$InputUser2")
        self.rows = [dict(name=name, native_id=i, native_type=3, comment="系统内建数据对象")
                     for i, name in enumerate(self.builtins)]
        self.channels = []

    def _read(self, binding, *, records, **kwargs):
        records.extend(self.rows)
        return self.channels

    def _snapshot(self, *, scan_all=False, platform="tia_portal"):
        binding = BindingConfig(hmi_mode="online_stu", plc_platform=platform,
                                hmi_options={"scan_references": scan_all})
        return stu_inventory.snapshot_full(binding, None, [CanonicalTagIR(canonical_key="tia::Live")],
                                           "fixture", None)

    def test_blank_device_preserves_all_four_system_ids_without_reference_calls(self):
        for scan_all in (False, True):
            with self.subTest(scan_all=scan_all):
                channels, variables, refs = self._snapshot(scan_all=scan_all)
                self.assertEqual((channels, refs), ([], {}))
                self.assertEqual([(v.var_id, v.var_name) for v in variables], list(enumerate(self.builtins)))
                self.assertTrue(all(v.is_system and v.comment == "系统内建数据对象" for v in variables))
        self.bridge.assert_not_called()

    def test_ordinary_or_removed_objects_still_require_reference_evidence(self):
        self.rows.extend([dict(name="InputUser10", native_id=4, native_type=3, comment="系统内建数据对象"),
                          dict(name="旧温度", native_id=5, native_type=2),
                          dict(name="主轴", native_id=6, native_type=1)])
        self.channels = [HmiChannelSnapshot(canonical_key="tia::Removed", hmi_var_id=5),
                         HmiChannelSnapshot(canonical_key="tia::Live", hmi_var_id=6)]
        references = self.bridge.return_value.references
        references.return_value = {"registered_incoming_edges": [{"source": "画面1.温度"}]}
        expected = [call(var_id=4, native_type=3, name="InputUser10"),
                    call(var_id=5, native_type=2, name="旧温度")]
        _, variables, refs = self._snapshot()
        self.assertEqual(references.call_args_list, expected)
        self.assertEqual(set(refs), {"inputuser10", "旧温度"})
        self.assertEqual(refs["旧温度"].external_references, ("画面1.温度",))
        self.assertTrue(all(not v.is_system for v in variables[4:]))
        self.assertTrue(all(not r.scan_complete and not r.safe_to_delete_variable for r in refs.values()))
        references.reset_mock()
        self._snapshot(scan_all=True)
        self.assertEqual(references.call_args_list, expected + [call(var_id=6, native_type=1, name="主轴")])

    def test_native_stu_status_not_an_orphan_among_pending_imports(self):
        self.rows.extend([dict(name="旧设备状态", native_id=8, native_type=1, is_system=True),
                          dict(name="设备0_PLC_Blocks_数据块_1_Static_1", native_id=9, native_type=2)])
        self.channels = [HmiChannelSnapshot(canonical_key="tia::Live", hmi_var_id=9)]
        _, variables, refs = self._snapshot()
        self.assertTrue(variables[-2].is_system)
        self.assertFalse(variables[-1].is_system)
        self.assertEqual(refs, {})
        self.bridge.assert_not_called()

    def test_freetag_uses_same_protected_names_and_native_flag(self):
        for name in ("$时钟", "inputstime", "@参数", "!系统", "设备0通信状态", "设备0通讯状态"):
            self.rows.append(dict(name=name, native_id=len(self.rows), native_type=1))
        self.rows.append(dict(name="保留项", native_id=len(self.rows), native_type=2, is_system=True))
        with patch.object(stu_inventory, "McgsStuFreeTagBridge") as driver:
            driver.return_value.read_online.side_effect = self._read
            _, variables, refs = self._snapshot(scan_all=True, platform="inovance_ifa")
        self.catalog.assert_not_called()
        self.assertEqual(len(variables), len(self.rows))
        users = {"inputstime", "@参数", "!系统", "设备0通信状态", "设备0通讯状态"}
        self.assertEqual({v.var_name for v in variables if not v.is_system}, users)
        self.assertEqual(set(refs), users)
        self.assertEqual(self.bridge.return_value.references.call_count, len(users))
