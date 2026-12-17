"""Final Stu checks. Only generated in-memory identities and isolated files."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from engine.adapters.hmi import driver_registry as drivers, mcgs_stu_freetag as ft
from engine.adapters.hmi import stu_inventory as inv, stu_delete, stu_delete_proof as proof
from engine.adapters.hmi.mcgs_stu import McgsStuAdapter
from engine.core.hmi_reference_scanner import VariableReferenceReport
from engine.core.sync_trace import scan_trace
from engine.core.unified import plan_inventory
from engine.ir.models import BindingConfig, DiffAction, HmiChannelSnapshot
from tests import test_stu_reimport as reimport, test_stu_hot_v013 as hot
from tests.test_stu_delete_proof import delete_receipt


class ReferenceIdentity(TestCase):
    def test_final_n_sibling_first_remains_visible_through_plan_and_selection(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = "CPU.Blocks.DB.X"
        binding = BindingConfig(hmi_device="PLC", plc_cpu="CPU", hmi_mode="online_stu",
                                hmi_project_path=str(root / "fake.MCS"),
                                hmi_options={"full_path": ["Bus-B", "PLC"]})
        ch = HmiChannelSnapshot(canonical_key="tia::DB.X", symbolic_path="DB.X", hmi_channel_path=path,
                                hmi_var_name="Point", hmi_var_id=37, mcgs_kind=1, rw_dir=2,
                                canonical_type="Bool", access="RW")
        reference = VariableReferenceReport("Point", 37, False, (path,), (), True)
        target = "MCGS.数据对象.Point"
        local, peer = ("MCGS.设备窗口." + b + ".PLC" for b in ("Bus-B", "Bus-A"))

        def catalog(*args, records, **kwargs):
            records.append(dict(name="Point", native_id=37, native_type=1))
            return [ch], None

        bridge = Mock()
        short = "MCGS.设备窗口.PLC"
        sibling = dict(name="PLC", full_path=["Bus-A", "PLC"], is_tag_device=False)
        collision = dict(name="Bus-B.PLC", full_path=["Bus-B.PLC"], is_tag_device=False)
        parent = dict(name="Bus-B", full_path=["Bus-B"], is_tag_device=False)
        with (patch.object(inv.mcgs_stu_bridge, "_verify_stu_project", side_effect=lambda b: b),
              patch.object(inv.mcgs_stu_bridge, "_online_catalog", side_effect=catalog),
              patch.object(inv, "_candidate_evidence", side_effect=lambda *a: {"point": reference}),
              patch.object(inv.StuBridge, "from_binding", return_value=bridge)):
            for other, sources, hits in (
                    (sibling, [peer], (peer,)), (sibling, [peer, local], (peer,)),
                    (sibling, [local, peer], (peer,)), (sibling, [local], ()),
                    (sibling, [short], (short,)), (parent, [short], ()), (parent, [peer], (peer,)),
                    (collision, [local], (local,)), (collision, [short], (short,))):
                with self.subTest(sources=sources, other=other):
                    rows = [dict(name="PLC", full_path=["Bus-B", "PLC"], is_tag_device=True), other]
                    bridge.catalogs.return_value = (
                        dict(devices=rows, device_count=2, total_device_count=2, device_doc_dirty=0),
                        dict(data_module_dirty=0))
                    bridge.references.return_value = dict(
                        before_reference=dict(status=1, first_reference_linker=sources[0], target_linker=target),
                        registered_incoming_edges=[dict(source=s, target=target) for s in sources])
                    rows, variables, refs = inv.snapshot_full(binding, None, [], "a"*64, root)
                    self.assertEqual(refs["point"].external_references, hits)
                    plan, adopted = plan_inventory(binding, "test", [], [], rows, variables, refs)
                    self.assertEqual(adopted, [])
                    item, = plan.items
                    self.assertEqual(item.hmi_var_id, 37)
                    auto = [i for i in plan.items if i.execution_tier == "auto_apply"]
                    stu_delete.check_selection(auto)
                    if hits:
                        self.assertFalse(auto or item.approved_channel_paths)
                        self.assertIn(hits[0], item.hmi_references)
                        with self.assertRaises(ValueError):
                            stu_delete.check_selection([item])
                    else:
                        self.assertEqual(auto, [item])
                        self.assertEqual((item.action, item.approved_channel_paths), (DiffAction.DELETE, (path,)))

    def test_final_n_exact_prefix_segments_and_literal_dots(self):
        for source, device, valid in (
                ("MCGS.设备窗口.Bus-B.PLC", ["Bus-B", "PLC"], True),
                ("Editor.Device_Window.bus-b.PLC", ["Bus-B", "plc"], True),
                ("設備窗口.PLC", ["PLC"], True),
                ("Editor.Devices.Bus-A.PLC", ["Bus-B", "PLC"], False),
                ("Editor.Screen.Bus-B.PLC", ["Bus-B", "PLC"], False),
                ("Editor.Devices.PLC", ["Bus-B", "PLC"], False),
                ("Editor.Devices.Bus-B.PLC", ["PLC"], False),
                ("Editor.Devices.Bus-B.PLC", ["Bus-B.PLC"], True),
                ("device.Devices.PLC", ["PLC"], False),
                ("device.Devices.PLC", ["Devices", "PLC"], True),
                ("Editor.X.Devices.PLC", ["PLC"], False),
                ("Editor.Devices.Bus-B.PLC", ["Bus-B/PLC"], False),
                ("Editor.Devices.Bus-B/PLC", ["Bus-B/PLC"], True),
                ("MCGS.设备窗口.TCP.Dev.2", ["TCP", "Dev.2"], True),
                ("MCGS.设备窗口.TCP.Dev.2", ["TCP.Dev", "2"], True),
                ("MCGS.设备窗口.TCP.Dev.2", ["TCP.Dev.2"], True)):
            with self.subTest(source=source, device=device):
                self.assertIs(proof.device_edge(source, device), valid)

    def test_final_n_dotted_leaf_requires_unique_flat_path_and_unique_short_name(self):
        paths = [["TCP", "Dev.2"], ["TCP.Dev", "2"], ["TCP.Dev.2"], ["TCP", "Dev", "2"]]
        for path in paths:
            target = dict(name=path[-1], full_path=path)
            catalog = dict(devices=[target], device_count=1, total_device_count=1)
            self.assertEqual(proof.reference_identity(catalog, target), (tuple(path), True))
            self.assertEqual(proof.reference_identity(dict(catalog, total_device_count=2), target), ((), False))
            for other in paths:
                if path == other:
                    continue
                with self.subTest(path=path, other=other):
                    catalog = dict(devices=[target, dict(name=other[-1], full_path=other, is_tag_device=False)],
                                   device_count=2, total_device_count=2)
                    self.assertEqual(proof.reference_identity(catalog, target), ((), False))
        self.assertFalse(proof.device_edge("设备窗口.Dev.2", paths[0]))
        self.assertTrue(proof.device_edge("设备窗口.Dev.2", paths[0], unique_leaf=True))
        self.assertFalse(proof.device_edge("设备窗口.Other.Dev.2", paths[0], unique_leaf=True))

    def test_final_n_delete_receipt_checks_same_path_as_preflight(self):
        variables = [dict(name="Point", native_id=37)]
        channels = [("CPU.Blocks.DB.X", "Point", 37, 1, 2)]
        receipt = delete_receipt(variables, channels, "PLC")
        for source, unique, allowed in (("Bus-B.PLC", False, True), ("Bus-A.PLC", True, False),
                                        ("PLC", False, False), ("PLC", True, True)):
            with self.subTest(source=source, unique=unique):
                receipt["registered_incoming_edges"] = [dict(source="设备窗口." + source, target="数据对象.Point")]
                args = dict(full_path=["Bus-B", "PLC"], unique_leaf=unique)
                if allowed:
                    proof.validate_delete(receipt, variables, channels, "PLC", **args)
                else:
                    with self.assertRaisesRegex(ValueError, "未授权"):
                        proof.validate_delete(receipt, variables, channels, "PLC", **args)

    def test_final_n_nested_sibling_blocks_before_detach_even_if_first(self):
        f = hot.SharedPreflight()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.duplicate_leaf()
        source = "MCGS.设备窗口.COM1.PLC"
        target = "MCGS.数据对象.Shared"
        f.bridge.references.return_value = dict(
            before_reference=dict(status=1, first_reference_linker=source, target_linker=target),
            registered_incoming_edges=[dict(source=source, target=target)])
        paths = (f.a.native_channel_path, f.b.native_channel_path)
        deletion = replace(f.a, action=DiffAction.DELETE, new_tag=None, bound_channels=paths,
                           approved_channel_paths=paths, cleanup_mode="delete_channel_and_variable")
        submit = f.executor(deletion)
        f.reader.return_value.reference_map["shared"].update(scan_complete=True, uncovered_areas=[])
        with self.assertRaisesRegex(ValueError, "COM1"):
            submit(dry_run=True)
        with self.assertRaisesRegex(ValueError, "只读预检"):
            submit(dry_run=False)
        f.factory.assert_not_called()
        self.assertEqual([c.args[0] for c in f.bridge._call.call_args_list], ["device-catalog"])
        self.assertEqual(f.project.read_bytes(), b"untouched")


class FreeTagWindows(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.project = self.root / "synthetic.MCS"
        self.project.write_bytes(b"isolated")
        self.sha = ft._sha(self.project)
        self.path = ["Bus-B", "PLC"]
        self.binding = BindingConfig(hmi_device="PLC", hmi_mode="offline_mcs", plc_platform="inovance_ifa",
                                     hmi_project_path=str(self.project), hmi_options=dict(device_row=2))
        self.rows = [dict(window="7", name="PLC", full_path=[bus, "PLC"], count=1,
                          ui_path="Inovance_EVOs_Ethernet_FreeTag.ui") for bus in ("Bus-A", "Bus-B")]
        self.enterContext(patch.object(drivers, "_worker", return_value=dict(family="Stu", rows=self.rows)))
        self.enterContext(patch.object(ft, "assert_offline_available"))
        self.enterContext(patch("engine.adapters.hmi.auto_route.assert_offline_available"))
        self.worker = self.enterContext(patch.object(ft.McgsStuFreeTagBridge, "_worker", side_effect=self.response))
        self.receipt_changes = {}

    def response(self, work, **request):
        self.assertEqual((work / "source.MCS").read_bytes(), b"isolated")
        self.assertEqual((request["row"], request["full_path"], request["device"]),
                         (self.rows[1]["window"], self.path, "PLC"))
        self.assertEqual(request["changes"], [])
        self.assertIs(request["dry_run"], True)
        receipt = dict(device_name="PLC", driver=ft.DRIVER, device_row=request["row"], full_path=list(self.path),
                       source_sha256=self.sha, roundtrip_equal=True, channel_count=1, table_count=2)
        receipt.update(self.receipt_changes)
        return dict(rows=[dict(path="Application.GVL.Live", var_id=37, name="Live", rw_dir=2, tcode=0, kind=1)],
                    receipt=receipt)

    def test_final_t_standalone_snapshot_resolves_physical_window_and_parent(self):
        for key in ("7", "0"):
            with self.subTest(window=key):
                self.rows[1]["window"] = key
                row, = McgsStuAdapter(self.root).snapshot(self.binding)
                self.assertEqual((row.hmi_var_id, row.hmi_var_name), (37, "Live"))
                self.assertEqual(self.binding.hmi_options, dict(device_row=2))

    def fast(self):
        with scan_trace(None) as trace:
            trace.fast = True
            live = drivers.verify_project_driver(replace(self.binding, hmi_mode="online_stu"),
                                                 expected_sha256=self.sha)
        self.assertEqual(live.hmi_options["device_row"], "2")
        return replace(live, hmi_mode="offline_mcs")

    def test_final_t_fast_snapshot_switch_and_parent_receipt(self):
        disk = self.fast()
        bridge = ft.McgsStuFreeTagBridge(work_root=self.root)
        row, = bridge.read_offline(disk)
        self.assertEqual(row.hmi_var_id, 37)
        self.assertEqual((bridge.last_receipt["device_row"], bridge.last_receipt["full_path"]), ("7", self.path))
        self.assertEqual(disk.hmi_options["device_row"], "2")
        for change in (dict(device_row="2"), dict(full_path=["Bus-A", "PLC"]),
                       dict(full_path=["Bus-B/PLC"]), dict(full_path=None)):
            self.receipt_changes = change
            with self.subTest(change=change), self.assertRaises(ValueError):
                bridge.read_offline(disk)
            self.assertEqual(bridge.last_receipt, {})

    def test_final_t_full_snapshot_resolves_physical_key_before_inventory(self):
        with patch.object(inv, "snapshot_full", return_value=([], [], {})) as read:
            for binding in (self.binding, self.fast()):
                McgsStuAdapter(self.root).snapshot_full(binding)
                selected, _, _, sha, _ = read.call_args.args
                self.assertEqual((selected.hmi_options["device_row"], selected.hmi_options["full_path"], sha),
                                 ("7", self.path, self.sha))
        self.assertEqual(read.call_count, 2)

    def test_final_t_live_parent_must_match_in_segments_on_each_read(self):
        binding = replace(self.fast(), hmi_mode="online_stu")
        dev = dict(name="PLC", ui_path=ft.DRIVER + ".ui", is_tag_device=True, channels=[],
                   channel_count=0, full_path=self.path, parent_name="Bus-B", depth=1)
        catalog = dict(read_only=True, devices=[dev], device_count=1, total_device_count=1)
        session = SimpleNamespace(binding=binding, device="PLC", xml={}, _call=Mock(return_value=catalog),
                                  _verify_ui=Mock(), data_catalog=Mock(return_value=dict(records=[])))
        self.assertEqual(ft._FreeTagSession.snapshot(session)[0], [])
        self.assertEqual(session._target_path, tuple(self.path))
        for change in (dict(full_path=["Bus-A", "PLC"]), dict(full_path=None),
                       dict(full_path=["Bus-B/PLC"]), dict(parent_name="Bus-A"), dict(depth=2)):
            with self.subTest(change=change), patch.dict(dev, change), self.assertRaises(ValueError):
                ft._FreeTagSession.snapshot(session)
        session.data_catalog.assert_called_once()

    def test_final_t_missing_physical_key_or_changed_parent_stops_before_worker(self):
        disk = self.fast()
        bridge = ft.McgsStuFreeTagBridge(work_root=self.root)
        for change in (dict(window_key=None), dict(window_key="8"), dict(full_path=["Bus-A", "PLC"])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                bridge.read_offline(replace(disk, hmi_options=dict(disk.hmi_options, **change)))
            self.worker.assert_not_called()
        self.assertEqual(self.project.read_bytes(), b"isolated")


class PublicationRelease(TestCase):
    def test_final_l_planned_same_path_ro_to_rw_requires_release(self):
        for change in ({}, {"publish_detached_released": False, "publish_detached_release_error": "failure"},
                       {"publish_detached_released": False}, {"publish_cache_release_error": "failure"},
                       {"publish_detached_release_error": "failure"}, {"publish_detached_released": 1},
                       {"publish_detached_released": None}):
            with self.subTest(change=change):
                f = reimport.ReplacementProjection()
                self.addCleanup(f.doCleanups)
                f.setUp()
                f.select("DB.A", previous="DB.A", keep=True)
                path, = f.old
                f.old[path] = (*f.old[path][:3], 2, 0)

                def planned(plan):
                    plan.update(status="planned", operation_phase="complete", naming_conflicts=[],
                                apply_available=True)
                    plan.pop("replacement_apply_available")
                    plan.update(change)
                    return plan

                f.wrong = planned
                if change:
                    with self.assertRaisesRegex(ValueError, "释放"):
                        f.preview()
                else:
                    self.assertTrue(f.preview().receipt["preflight_passed"])
                self.assertEqual(f.calls, ["device-catalog", "data-catalog", "device-s7plus-plan"])
                self.assertEqual(f.project.read_bytes(), b"fixture")
