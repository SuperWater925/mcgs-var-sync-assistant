"""Stu hot replacement and wire identity checks with in-memory catalogs only."""
from contextlib import chdir
from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from engine.adapters.hmi import mcgs_stu_bridge as s7, stu_delete as hot, stu_python
from engine.adapters.hmi.mcgs_stu_cleanup import CleanupInventory
from engine.core.diff_engine import build_plan
from engine.core.naming import native_path, planned_name
from engine.core.reconciler import HmiVariableRecord
from engine.core.unified import plan_inventory
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem, HmiChannelSnapshot
from tests import test_stu_reimport as projection
from tests.test_stu_inplace_native import detach_receipt

BRIDGE = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering"


def edit(symbol, name="Shared", locked=False):
    plc = CanonicalTagIR(canonical_key="tia::" + symbol, symbolic_path=symbol, access="RW",
                         container_kind="global_db", mcgs_kind=2, canonical_type="Float32")
    old = replace(plc, canonical_type="Int16", hmi_channel_path="PLC.Blocks." + symbol,
                  hmi_var_name=name, hmi_var_id=17, alias_locked=locked, rw_dir=2, content_hash="")
    return DiffItem(item_id=symbol, action=DiffAction.UPDATE_TYPE, canonical_key=plc.canonical_key,
                    symbolic_path=symbol, hmi_var_name=name, hmi_var_id=17, alias_locked=locked,
                    old_tag=old, new_tag=plc, native_channel_path=old.hmi_channel_path)


def snapshot(tag):
    return HmiChannelSnapshot(canonical_key=tag.canonical_key, symbolic_path=tag.symbolic_path,
                              hmi_channel_path=tag.hmi_channel_path, hmi_var_id=tag.hmi_var_id,
                              hmi_var_name=tag.hmi_var_name, mcgs_kind=tag.mcgs_kind, rw_dir=tag.rw_dir,
                              canonical_type=tag.canonical_type, comment=tag.comment, alias_locked=tag.alias_locked)


class SharedPreflight(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.project = self.root / "synthetic.MCS"
        self.project.write_bytes(b"untouched")
        self.binding = BindingConfig(hmi_device="PLC", plc_cpu="PLC", hmi_mode="online_stu",
                                     hmi_project_path=str(self.project))
        self.a, self.b = edit("DB.A"), edit("DB.B")
        self.records = [dict(index=0, native_id=17, name="Shared", native_type=2)]
        self.channels = [dict(tag_name=i.native_channel_path, var_name="Shared", var_type=2,
                              vector_index=n, ch_index=n, rw_dir=2) for n, i in enumerate((self.a, self.b))]
        self.devices = [dict(name="PLC", is_tag_device=True, modified=False, ui_path="synthetic.ui",
                             channels=self.channels, channel_count=2)]
        self.bridge = bridge = object.__new__(hot._Delete)
        bridge.binding, bridge.project, bridge.device = self.binding, self.project, "PLC"
        bridge._verify_ui, bridge.pin, bridge.ready = Mock(), Mock(), Mock()
        bridge.references = Mock(return_value=dict(registered_incoming_edges=[]))
        bridge.data_catalog = Mock(return_value=dict(data_module_dirty=0, records=self.records))
        bridge._call = Mock(side_effect=self.read_only)
        self.factory = Mock(side_effect=self.tail)
        self.enterContext(patch.object(hot, "is_verified_v2", return_value=True))
        self.reader = self.enterContext(patch.object(hot.McgsStuCleanupBridge, "read_offline"))

    def read_only(self, command, **kwargs):
        self.assertEqual(command, "device-catalog")
        return dict(devices=self.devices, device_doc_dirty=0, device_count=len(self.devices),
                    total_device_count=len(self.devices), read_only=True)

    def tail(self, binding, additions, row):
        self.retiring = row["retiring_channels"]
        def submit(*, dry_run):
            self.assertIs(dry_run, True)
            return s7.RealExecution([], [], [], [dict(item_id=i.item_id, accepted=True) for i in additions],
                                    dict(preflight_passed=True))
        return submit

    def executor(self, *selected):
        sha = s7._sha(self.project)
        rows = [snapshot(i.old_tag) for i in (self.a, self.b)][:len(self.channels)]
        paths = tuple(c.hmi_channel_path for c in rows)
        self.reader.return_value = CleanupInventory(
            rows, [HmiVariableRecord("Shared", 17, 2, bound_channels=paths)],
            {"shared": dict(var_id=17, var_name="Shared", project_sha256=sha, is_system=False,
                            device_channels=paths, external_references=[])},
            dict(project_sha256=sha, table_count=1, roundtrip_equal=True))
        row = dict(delete_bridge=self.bridge, snapshot_sha256=sha, run_id="test", delete_times={})
        return hot.deletion_executor(self.binding, selected, row, self.root, self.factory)

    def after_detach(self, *selected):
        devices = deepcopy(self.devices)
        paths = {i.old_tag.hmi_channel_path for i in selected}
        survivors = [ch for ch in devices[0]["channels"] if ch["tag_name"] not in paths]
        devices[0].update(channels=survivors, channel_count=len(survivors))
        stu_python.check_reuse({"Shared": (17, 0, 2)}, self.records, {"Shared": 2}, devices)

    def blocked(self, *selected):
        original = deepcopy(self.devices)
        submit = self.executor(*selected)
        with self.assertRaisesRegex(ValueError, "共享变量|其他设备|复用|设备目录"):
            submit(dry_run=True)
        with self.assertRaisesRegex(ValueError, "只读预检"):
            submit(dry_run=False)
        self.factory.assert_not_called()
        self.assertEqual([c.args[0] for c in self.bridge._call.call_args_list], ["device-catalog"])
        self.assertEqual(self.devices, original)
        self.assertEqual(self.project.read_bytes(), b"untouched")
        with self.assertRaisesRegex(RuntimeError, "复用"):
            self.after_detach(*selected)

    def test_one_of_two_same_device_bindings_never_reaches_tail(self):
        self.blocked(self.a)

    def test_all_selected_exact_paths_and_one_reusable_object(self):
        self.after_detach(self.a, self.b)
        result = self.executor(self.b, self.a)(dry_run=True)
        self.assertEqual(result.accepted_ids, {"DB.A", "DB.B"})
        self.assertEqual(result.receipt["reused_variable_count"], 1)
        self.assertEqual(self.retiring, (("PLC.Blocks.DB.A", "Shared", 17, 2, 2),
                                        ("PLC.Blocks.DB.B", "Shared", 17, 2, 2)))

    def test_same_path_on_sibling_does_not_retire(self):
        self.devices.append(dict(self.devices[0], name="Peer", channel_count=1,
                                 channels=[dict(self.channels[0], var_name="sHaReD")]))
        self.blocked(self.a, self.b)

    def test_n11_target_rw_on_native_ro_blocks_both_detach_and_save(self):
        self.channels.pop()
        self.channels[0]["rw_dir"] = 0
        self.devices[0]["channel_count"] = 1
        item = replace(self.a, old_tag=replace(self.a.old_tag, rw_dir=0),
                       new_tag=replace(self.a.new_tag, external_accessible=True, external_writable=True))
        self.a = item
        f = projection.ReplacementProjection()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.native_direction = 0
        f.old[item.native_channel_path] = (item.native_channel_path, "Shared", 17, 2, 0)

        def preflight(binding, additions, row):
            self.assertEqual(row["retiring_channels"], tuple(f.old.values()))
            f.items = additions
            return lambda *, dry_run: f.preview()
        self.factory.side_effect = preflight
        submit = self.executor(item)
        with self.assertRaisesRegex(ValueError, "方向"):
            submit(dry_run=True)
        with self.assertRaisesRegex(ValueError, "只读预检"):
            submit(dry_run=False)
        self.assertEqual(f.spec["tags"], [{"tag": item.native_channel_path, "rw_dir": 2}])
        self.assertEqual([c.args[0] for c in self.bridge._call.call_args_list], ["device-catalog"])
        self.assertEqual(self.project.read_bytes(), b"untouched")

    def test_f3_l_missing_persisted_owner_stops_before_detach_and_first_save(self):
        self.channels.pop()
        self.devices[0]["channel_count"] = 1
        f = projection.ReplacementProjection()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.old[self.a.native_channel_path] = (self.a.native_channel_path, "Shared", 17, 2, 2)
        f.wrong = lambda plan: plan.update(persisted_project_key=None, apply_available=False)

        def preflight(binding, additions, row):
            self.assertEqual(row["retiring_channels"], tuple(f.old.values()))
            f.items = additions
            return lambda *, dry_run: f.preview()
        self.factory.side_effect = preflight
        submit = self.executor(self.a)
        with self.assertRaisesRegex(ValueError, "工程键"):
            submit(dry_run=True)
        with self.assertRaisesRegex(ValueError, "只读预检"):
            submit(dry_run=False)
        self.assertEqual([c.args[0] for c in self.bridge._call.call_args_list], ["device-catalog"])
        self.assertEqual(self.project.read_bytes(), b"untouched")

    def test_f3_m_root_device_survives_detach_reimport_and_readbacks(self):
        self.duplicate_leaf()
        self.devices[0].update(full_path=["PLC"], parent_name="", depth=0)
        self.binding = self.bridge.binding = replace(self.binding, hmi_options=dict(full_path=["PLC"]))
        peer = deepcopy(self.devices[1])
        self.commit_shared(["PLC"])
        self.assertEqual(self.devices[1], peer)

    def duplicate_leaf(self):
        self.devices[0].update(full_path=["COM2", "PLC"], parent_name="COM2", depth=1)
        self.devices.append(dict(self.devices[0], full_path=["COM1", "PLC"], parent_name="COM1",
                                 channels=[], channel_count=0, channel_obj_ids=[]))
        self.binding = self.bridge.binding = replace(self.binding, hmi_options=dict(full_path=["COM2", "PLC"]))

    def test_n20_qualified_rebind_reloads_exact_sibling_and_preserves_peer(self):
        self.duplicate_leaf()
        peer = deepcopy(self.devices[1])
        self.commit_shared(["COM2", "PLC"])
        self.assertEqual(self.devices[1], peer)

    def test_n20_initial_qualified_name_survives_catalog_leaf_normalization(self):
        self.duplicate_leaf()
        self.binding = self.bridge.binding = replace(self.binding, hmi_device="COM2/PLC", hmi_options={})
        self.bridge.device = self.binding.hmi_device
        self.commit_shared(["COM2", "PLC"])

    def test_n20_wrong_removed_parent_stops_before_first_save(self):
        self.duplicate_leaf()
        with self.assertRaisesRegex(RuntimeError, "禁止重放.*设备父路径"):
            self.commit_shared(["COM2", "PLC"], wrong_parent=True)
        self.assertEqual([c.args[0] for c in self.bridge._call.call_args_list if c.args[0] != "device-catalog"],
                         [hot.DETACH])
        self.bridge.compile.assert_not_called()
        self.assertEqual(self.project.read_bytes(), b"untouched")

    def test_n20_catalog_parent_drift_after_preview_blocks_first_write(self):
        self.duplicate_leaf()
        submit = self.executor(self.a, self.b)
        self.assertEqual(submit(dry_run=True).accepted_ids, {"DB.A", "DB.B"})
        self.devices[0].pop("full_path")
        with patch.object(hot, "_check_backup"), self.assertRaisesRegex(ValueError, "设备完整路径"):
            submit(dry_run=False, backup={})
        self.assertEqual([c.args[0] for c in self.bridge._call.call_args_list], ["device-catalog"] * 2)
        self.assertEqual(self.project.read_bytes(), b"untouched")

    def test_complete_shared_rebind_saves_and_reloads_one_object(self):
        self.commit_shared()

    def commit_shared(self, target=None, *, wrong_parent=False):
        submit = self.executor(self.a, self.b)
        original = self.reader.return_value
        paths = [self.a.native_channel_path, self.b.native_channel_path]
        checked = []

        def disk(binding, *, reference_names, require_compiled_ids):
            if target:
                self.assertEqual(binding.hmi_device, "PLC")
                self.assertEqual(binding.hmi_options.get("full_path"), target)
            stage = self.project.read_bytes()
            checked.append(stage)
            if stage == b"untouched":
                return original
            self.assertTrue(require_compiled_ids)
            rows = [] if stage == b"detached" else [replace(c, canonical_type="Float32") for c in original.channels]
            var = replace(original.variables[0], bound_channels=tuple(c.hmi_channel_path for c in rows))
            return CleanupInventory(rows, [var], {}, dict(original.receipt, project_sha256=s7._sha(self.project),
                                                        channel_obj_ids_verified=True, zero_dangling_channels=True))

        def wire(command, *, spec):
            if command == "device-catalog":
                return self.read_only(command)
            if command == hot.DETACH:
                selector = dict(device="/".join(target), full_path=target) if target else dict(device="PLC")
                self.assertEqual(spec, dict(selector, channels=paths, save=False))
                edges = hot._identities(original.channels)
                self.devices[0].update(channels=[], channel_count=0, channel_obj_ids=[])
                receipt = detach_receipt("PLC", edges, self.bridge.indices, (edges, {}, []))
                if target:
                    receipt.update(device="PLC", full_path=target)
                    for ch in receipt["removed_channels"]:
                        ch["full_path"] = target
                    if wrong_parent:
                        receipt["removed_channels"][-1]["full_path"] = ["COM1", "PLC"]
                return receipt
            self.assertEqual(command, "project-save")
            self.assertEqual(spec, dict(save_device=True, save_data=False, force=False))
            self.project.write_bytes(b"detached")
            return dict(status="project_saved", project_saved=True, device_module_saved=True, data_module_saved=False,
                        device_dirty_after=False, data_dirty_after=False, root_dirty_after=False,
                        ids_reindexed=False, channel_obj_ids_verified=True)

        def importer(binding, additions, row):
            if target:
                self.assertEqual(binding.hmi_options["full_path"], target)
            if "retiring_channels" in row:
                return self.tail(binding, additions, row)
            reuse = row["rebind_targets"]
            self.assertEqual(reuse, {"Shared": (17, 0, 2)})

            def follow(*, dry_run, backup=None):
                self.assertEqual(self.project.read_bytes(), b"detached")
                stu_python.check_reuse(reuse, self.records, {"Shared": 2}, self.devices)
                details = [dict(item_id=i.item_id, accepted=True) for i in additions]
                if dry_run:
                    return s7.RealExecution([], [], [], details, dict(preflight_passed=True))
                self.assertEqual(backup["source_sha256"], s7._sha(self.project))
                self.project.write_bytes(b"rebound")
                tags = [replace(i.new_tag, hmi_channel_path=i.native_channel_path, hmi_var_id=17, rw_dir=2)
                        for i in additions]
                return s7.RealExecution([snapshot(t) for t in tags], tags, [], details,
                                        dict(project_sha256=s7._sha(self.project), channel_obj_ids_verified=True,
                                             ids_reindexed=False, native_compile_verified=True, committed=True, errors=0))
            return follow

        self.devices[0]["channel_obj_ids"] = [17, 17]
        self.reader.side_effect = disk
        self.bridge._call.side_effect = wire
        self.bridge.compile = Mock()
        self.bridge.last_evidence = None
        self.factory.side_effect = importer
        self.assertEqual(submit(dry_run=True).accepted_ids, {"DB.A", "DB.B"})
        result = submit(dry_run=False, backup=hot.create_backup(self.project, self.root / "backups"))
        self.assertEqual(checked, [b"untouched", b"detached", b"rebound"])
        self.assertEqual([c.args[0] for c in self.bridge._call.call_args_list if c.args[0] != "device-catalog"],
                         [hot.DETACH, "project-save"])
        self.assertEqual(result.receipt["removed_paths"], paths)
        self.assertEqual(result.receipt["deleted_variable_count"], 0)
        self.assertEqual(result.receipt["variable_count"], 1)
        self.assertEqual([(t.hmi_channel_path, t.hmi_var_name, t.hmi_var_id, t.alias_locked) for t in result.upserts],
                         [(p, "Shared", 17, False) for p in paths])
        self.assertEqual(build_plan(result.upserts, [self.a.new_tag, self.b.new_tag], result.channels,
                                    binding=self.binding).items, [])

    def test_incomplete_sibling_catalog_is_not_an_empty_device(self):
        self.devices.append(dict(self.devices[0], name="Peer", channel_count=1, channels=[]))
        self.blocked(self.a, self.b)

    def test_non_tag_parent_with_binding_evidence_is_not_empty(self):
        self.devices.append(dict(name="Port", is_tag_device=False, modified=False,
                                 bound_channel_count=1, channel_obj_ids=[17]))
        self.blocked(self.a, self.b)

    def test_non_tag_parent_without_channel_fields_allows_complete_rebind(self):
        self.devices.append(dict(name="Port", is_tag_device=False, modified=False))
        self.after_detach(self.a, self.b)
        result = self.executor(self.a, self.b)(dry_run=True)
        self.assertEqual(result.accepted_ids, {"DB.A", "DB.B"})
        self.assertEqual(result.receipt["reused_variable_count"], 1)

    def test_surviving_sibling_object_id_alone_is_enough_to_refuse(self):
        self.devices.append(dict(self.devices[0], name="Peer", channel_count=1, channel_obj_ids=[17],
                                 channels=[dict(self.channels[0], var_name="Other")]))
        self.blocked(self.a, self.b)

    def test_peer_count_drift_after_preview_prevents_first_write(self):
        self.devices.append(dict(self.devices[0], name="Peer", channel_count=0, channels=[]))
        submit = self.executor(self.a, self.b)
        self.assertEqual(submit(dry_run=True).accepted_ids, {"DB.A", "DB.B"})
        self.devices[-1]["channel_count"] = 1
        with patch.object(hot, "_check_backup"), self.assertRaisesRegex(ValueError, "设备目录不完整"):
            submit(dry_run=False, backup={})
        self.assertEqual([c.args[0] for c in self.bridge._call.call_args_list], ["device-catalog"] * 2)
        self.assertEqual(self.project.read_bytes(), b"untouched")


class OnlineScopeF3(TestCase):
    @staticmethod
    def symbol(member, *, unit=None, folders=()):
        name = (unit + "/" if unit else "") + "DB." + member
        return CanonicalTagIR(canonical_key="tia::" + name, symbolic_path=name,
                              container_kind="global_db", container_name="DB", symbol_parts=["DB", member],
                              unit_name=unit, folder_path=list(folders), canonical_type="Bool", mcgs_kind=1,
                              access="RW", db_number=5, external_visible=True, external_accessible=True,
                              external_writable=True)

    def scan(self, paths, tags, *, owners=None, root="PLC", cpu="PLC", native_paths=None, history=()):
        from engine.core.hmi_reference_scanner import VariableReferenceReport
        from engine.core.naming import native_name
        from engine.adapters.hmi import stu_inventory
        if native_paths is None:
            native_paths = {t.symbolic_path: ".".join(filter(None, (root, "Blocks", t.unit_name, *t.folder_path,
                                                                     *t.symbol_parts))) for t in tags}
        binding = BindingConfig(hmi_device="Dev", plc_cpu=cpu, hmi_mode="online_stu", hmi_driver="siemens_s7plus",
                                hmi_options=dict(saved_root_alias=root, native_paths=native_paths))
        manifest = dict(schema="mcgs-plc-tags/v1", driver_family="siemens-s7plus", plc={"name": cpu},
                        tags=[dict(plc_tag=t.symbolic_path, gvl=t.container_name, db_number=t.db_number,
                                   symbol_parts=t.symbol_parts, container_kind=t.container_kind,
                                   unit_name=t.unit_name, folder_path=t.folder_path) for t in tags])
        name = native_name("mcgs_stu", "siemens_s7plus", "Dev", paths[0])
        device = dict(name="Dev", channel_count=len(paths), channels=[
            dict(tag_name=path, var_name=name, var_type=1, data_type=1, ch_index=i, vector_index=i, rw_dir=2)
            for i, path in enumerate(paths)])
        catalogs = (dict(devices=[device], total_device_count=1, device_doc_dirty=0),
                    dict(records=[dict(name=name, native_id=37, native_type=1, comment="")],
                         data_count=1, data_module_dirty=0))
        kwargs = {}
        if owners:
            saved = [HmiChannelSnapshot(hmi_channel_path=p, hmi_var_id=37, hmi_var_name=name, mcgs_kind=1,
                                        canonical_type="Bool", native_cpu=key, native_root=alias,
                                        native_scope="selected" if key == cpu else "foreign")
                     for p, (key, alias) in zip(paths, owners, strict=True)]
            binding = replace(binding, hmi_project_path=str(Path(self.enterContext(TemporaryDirectory())) / "s.MCS"))
            with patch.object(stu_inventory.McgsStuCleanupBridge, "read_offline",
                              return_value=CleanupInventory(saved, [], {}, {"project_sha256": "d"*64})):
                kwargs["saved"] = stu_inventory._saved_types(binding, None, "d"*64)
        channels, names = s7._online_catalog(binding, None, manifest, catalogs=catalogs, **kwargs)
        self.assertEqual(names, {name.casefold()})
        channels = stu_inventory._typed_online(binding, channels, [], None, "d"*64, unsaved=not owners)
        self.assertEqual([c.hmi_channel_path for c in channels], list(paths))
        var = HmiVariableRecord(name, 37, 1, bound_channels=tuple(paths))
        refs = {name.casefold(): VariableReferenceReport(name, 37, False, tuple(paths), (), True)}
        plan, adopted = plan_inventory(binding, "scope", history, tags, channels, [var], refs)
        auto = [i for i in plan.items if i.execution_tier == "auto_apply"]
        hot.check_selection(auto)
        self.assertFalse(any(set(i.approved_channel_paths) - set(paths) for i in plan.items))
        return channels, plan.items, auto, adopted

    def test_f3_b_shared_foreign_cpu_cannot_enter_automatic_subset_or_approved_paths(self):
        paths = ("PLC.Blocks.DB.X", "B.Blocks.DB.Y")
        for owners in (None, [("PLC", "PLC"), ("B", "B")]):
            for tags in ([], [self.symbol("Z")]):
                with self.subTest(owners=owners, tags=len(tags)):
                    channels, items, auto, adopted = self.scan(paths, tags, owners=owners)
                    self.assertEqual(adopted, [])
                    self.assertEqual([(i.action, i.symbolic_path) for i in auto],
                                     [(DiffAction.ADD, "DB.Z")] if tags else [])
                    self.assertTrue(all(not i.approved_channel_paths for i in items))
                    self.assertTrue(channels[1].occupancy_only)
                    if owners:
                        self.assertEqual([(c.native_cpu, c.native_root, c.native_scope) for c in channels],
                                         [("PLC", "PLC", "selected"), ("B", "B", "foreign")])
                        conflict, = [i for i in items if i.hmi_var_id == 37]
                        self.assertEqual(set(conflict.bound_channels), set(paths))
                        with self.assertRaises(ValueError):
                            hot.check_selection([conflict])

    def test_f3_b_foreign_same_symbol_never_adopted_even_with_overlapping_alias(self):
        for root, peer in (("PLC", "B"), ("Line-A", "Line-A.Blocks"), ("Line-A.Blocks", "Line-A")):
            for owners in (None, [("B", peer)]):
                with self.subTest(root=root, peer=peer, owners=owners):
                    rows, items, auto, adopted = self.scan([peer + ".Blocks.DB.X"], [self.symbol("X")],
                                                           owners=owners, root=root)
                    self.assertEqual(adopted, [])
                    self.assertTrue(rows[0].occupancy_only)
                    self.assertEqual([i.action for i in auto], [DiffAction.ADD])
                    self.assertEqual([i.native_channel_path for i in auto], [root + ".Blocks.DB.X"])
                    self.assertTrue(all(not i.approved_channel_paths for i in items))

    def test_f3_b_verified_same_cpu_retirement_requires_all_and_only_its_edges(self):
        paths = ("Line-A.Blocks.Blocks.DB.X", "Line-A.Blocks.Blocks.DB.Y")
        rows, items, auto, adopted = self.scan(paths, [], owners=[("PLC", "Line-A.Blocks")]*2, root="Line-A.Blocks")
        self.assertEqual([c.native_scope for c in rows], ["selected", "selected"])
        self.assertEqual(adopted, [])
        self.assertEqual(items, auto)
        deletion, = auto
        self.assertEqual((deletion.action, deletion.cleanup_mode, deletion.hmi_var_id),
                         (DiffAction.DELETE, "delete_channel_and_variable", 37))
        self.assertEqual(set(deletion.approved_channel_paths), set(paths))
        self.assertEqual(set(deletion.bound_channels), set(paths))
        with self.assertRaises(ValueError):
            hot.check_selection([replace(deletion, approved_channel_paths=paths[:1])])

    def test_f3_c_group_and_reserved_folder_adopt_exact_unit_symbol_without_cleanup(self):
        for folder in ("Group", "Blocks", "Tags", "UDTs"):
            for owners in (None, [("PLC", "PLC")]):
                with self.subTest(folder=folder, owners=owners):
                    tag = self.symbol("X", unit="Unit", folders=[folder])
                    path = f"PLC.Blocks.Unit.{folder}.DB.X"
                    rows, items, auto, adopted = self.scan([path], [tag], owners=owners)
                    self.assertEqual((items, auto), ([], []))
                    self.assertEqual([(c.native_cpu, c.native_root, c.native_scope, c.canonical_key)
                                      for c in rows], [("PLC", "PLC", "selected", "tia::Unit/DB.X")])
                    self.assertEqual([(t.symbolic_path, t.unit_name, t.folder_path, t.hmi_channel_path,
                                       t.hmi_var_id) for t in adopted], [("Unit/DB.X", "Unit", [folder], path, 37)])

    def test_f3_c_missing_or_disputed_scope_retains_occupancy_and_rejects_adoption(self):
        path = "PLC.Blocks.Unit.Blocks.DB.X"
        for tags, selectors in (([], {}), ([self.symbol("X")], {"DB.X": "PLC.Blocks.DB.X"}),
                                ([self.symbol("X", unit="Unit", folders=["Group"])], {"Unit/DB.X": path}),
                                ([self.symbol("X", unit="Unit", folders=["Blocks"])],
                                 {"Unit/DB.X": "B.Blocks.Unit.Blocks.DB.X"})):
            with self.subTest(selectors=selectors):
                rows, items, auto, adopted = self.scan([path], tags, owners=[("PLC", "PLC")], native_paths=selectors)
                self.assertTrue(rows[0].occupancy_only)
                self.assertEqual(adopted, [])
                self.assertFalse([i for i in auto if i.action != DiffAction.ADD or i.native_channel_path == path])
                self.assertTrue(all(not i.approved_channel_paths for i in items))


class NativeOwnership(TestCase):
    def test_n10_known_dotted_alias_does_not_duplicate_group(self):
        root = "Line-A.Blocks"
        requested = [dict(tag=root + ".Blocks.DB.Run")]
        self.assertEqual(s7._selector_root("Station/CPU", [], requested, root), {"Station/CPU": root})
        self.assertEqual(requested, [dict(tag="Line-A.Blocks.Blocks.DB.Run")])

    def test_n10_n20_worker_pins_both_requests_and_never_saves_a_different_owner(self):
        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        project = folder / "synthetic.MCS"
        project.write_bytes(b"synthetic")
        sha = stu_python.file_sha(project)
        common = dict(ok=True, read_only=True, **dict.fromkeys(stu_python.SESSION_KEYS, "synthetic"))
        roots = {"A/CPU": "Line-A", "B/CPU": "Line-A.Blocks"}
        path, tag = ["COM2", "PLC"], "Line-A.Blocks.Blocks.DB.Run"
        devices = [dict(name="PLC", full_path=[p, "PLC"], channels=[], channel_count=0, is_tag_device=True)
                   for p in ("COM1", "COM2")]
        row = dict(tag=tag, project_key="B/CPU", var_name="Run", rw_dir=0, native_type=1,
                   create_variable=True, existing_channel=False)
        plan = dict(device="PLC", full_path=path, root_aliases=roots, live_project_key="B/CPU",
                    selected_project_keys=["B/CPU"], channels=[row], cache_sha256=sha, apply_available=True,
                    channels_before_count=0, existing_channels_preserved=0, planned_channels_added=1,
                    planned_variables_created=1, selected_count=1)
        review = dict(device="PLC", device_options=dict(full_path=path), cpu="B/CPU", aliases={"B/CPU": roots["B/CPU"]},
                      count=0, devices=stu_python.digest(devices), records=stu_python.digest([]),
                      session=["synthetic"] * len(stu_python.SESSION_KEYS), channel_count=0,
                      selected={tag: ["Run", 1, 0]}, project_sha=sha, cache_sha=sha, connection_sha=sha,
                      cache=str(project), connection=str(project))
        (folder / "review.json").write_text(json.dumps(review), encoding="utf-8")
        ops = ["capabilities", "device-catalog", "data-catalog", "device-s7plus-plan", "device-s7plus-import",
               "project-save"]
        replies = [{}, dict(devices=devices, device_doc_dirty=0, total_device_count=2, device_count=2),
                   dict(data_module_dirty=0, offset=0, records=[], data_count=0, next_offset=None),
                   plan, dict(plan, read_only=False), dict(read_only=False)]
        calls = []

        class Wire:
            def call(self, op, project, *, options):
                calls.append((op, options))
                return dict(common, op=op, request_id=op, **answers[ops.index(op)])

        def run():
            worker = client.OnlineStuBridge()
            for op in ops:
                worker.call(op, project, options={"device": "COM2/PLC"} if op in ops[3:5] else {})
            return 0

        client = SimpleNamespace(OnlineStuBridge=Wire, main=run)
        cases = [(3, dict(channels=[dict(row, project_key="A/CPU")])),
                 (3, dict(full_path=["COM1", "PLC"])), (4, dict(full_path=["COM1", "PLC"])),
                 (4, dict(channels=[dict(row, project_key="A/CPU")])), (None, {})]
        for stage, change in cases:
            with (self.subTest(stage=stage, change=change), chdir(folder),
                  patch.dict(os.environ, PLCMCGSSYNC_STU_REVIEW=stu_python.digest(review))):
                calls.clear()
                answers = deepcopy(replies)
                if stage:
                    answers[stage].update(change)
                    with self.assertRaisesRegex(RuntimeError, "CPU|设备"):
                        stu_python._sync(client, b"private")
                    self.assertEqual([op for op, _ in calls], ops[:stage+1])
                    self.assertFalse((folder / "stu_commands.json").exists())
                else:
                    self.assertEqual(stu_python._sync(client, b"private"), 0)
                    self.assertEqual([op for op, _ in calls], ops)
                for op, options in calls[3:5]:
                    self.assertEqual(options, dict(device="COM2/PLC", full_path=path, cpu="B/CPU"))
                self.assertIs(client.OnlineStuBridge, Wire)

    def test_n10_n20_prewrite_requires_exact_project_owner_and_device_path(self):
        roots = {"A/CPU": "Line-A", "B/CPU": "Line-A.Blocks"}
        tag = "Line-A.Blocks.Blocks.DB.Run"
        row = dict(tag=tag, project_key="B/CPU")
        review = dict(device="PLC", device_options=dict(full_path=["COM2", "PLC"]), cpu="B/CPU")
        plan = dict(device="PLC", full_path=["COM2", "PLC"], root_aliases=roots,
                    selected_project_keys=["B/CPU"], channels=[row])
        stu_python._check_review_target(review, plan)
        for change in (dict(channels=[dict(row, project_key="A/CPU")]), dict(channels=[dict(tag=tag)]),
                       dict(full_path=["COM1", "PLC"]), dict(full_path=["COM2/PLC"]),
                       dict(selected_project_keys=["A/CPU"])):
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, "CPU|设备"):
                stu_python._check_review_target(review, dict(plan, **change))


class ExplicitAlias(TestCase):
    def test_preview_readback_and_rescan_keep_original_spelling_and_lock(self):
        for name in ("PV-1", "A.B", "1PV", "PV_1"):
            for locked in (True, False):
                with self.subTest(name=name, locked=locked):
                    f = projection.ReplacementProjection()
                    self.addCleanup(f.doCleanups)
                    f.setUp()
                    source = edit("DB.A", name, locked)
                    old = source.old_tag
                    plc = replace(old, hmi_var_id=None, hmi_channel_path="", hmi_var_name="", alias_locked=False)
                    variable = HmiVariableRecord(name, 17, 2, bound_channels=(old.hmi_channel_path,))
                    initial, adopted = plan_inventory(f.binding, "adopt", [], [plc], [snapshot(old)], [variable], {})
                    self.assertEqual(initial.items, [])
                    self.assertEqual([(t.hmi_var_id, t.hmi_var_name, t.alias_locked) for t in adopted],
                                     [(17, name, locked)])
                    source = replace(source, old_tag=adopted[0])
                    add = hot._reimport(f.binding, source, {})
                    path = source.old_tag.hmi_channel_path
                    f.old[path] = (path, name, 17, 2, 2)
                    f.items = [add]
                    result = f.preview()
                    self.assertEqual(result.accepted_ids, {source.item_id})
                    self.assertTrue(result.receipt["requires_replan"])
                    self.assertEqual(f.calls, ["device-catalog", "data-catalog", "device-s7plus-plan"])
                    self.assertEqual(add.hmi_var_name, name)
                    actual = replace(add.new_tag, hmi_channel_path=path, hmi_var_id=17, rw_dir=2)
                    disk = snapshot(actual)
                    tail = s7.RealExecution([disk], [actual], [], [dict(item_id=add.item_id)],
                                            dict(channel_obj_ids_verified=True, ids_reindexed=False))
                    hot._verify_reimports([add], {add.item_id: source}, tail, [disk], {}, {name: (17, 0, 2)})
                    saved, = tail.upserts
                    self.assertEqual((saved.hmi_var_name, saved.hmi_var_id, saved.alias_locked), (name, 17, locked))
                    scan = build_plan([saved], [source.new_tag], [snapshot(saved)], binding=f.binding)
                    self.assertFalse(scan.items)

    def test_automatic_cascade_and_forged_alias(self):
        f = projection.ReplacementProjection()
        self.addCleanup(f.doCleanups)
        f.setUp()
        src = edit("DB.A", "PV-1")
        new = replace(src.new_tag, canonical_key="tia::DB.B-2", symbolic_path="DB.B-2", content_hash="")
        rename = replace(src, action=DiffAction.RENAME_CANDIDATE, new_tag=new, canonical_key=new.canonical_key,
                         symbolic_path=new.symbolic_path, native_channel_path="PLC.Blocks.DB.B-2")
        keep = hot._reimport(f.binding, rename, {rename.item_id: "keep_hmi_alias"})
        self.assertEqual(keep.hmi_var_name, "PV-1")
        self.assertTrue(keep.alias_locked)
        auto = hot._reimport(f.binding, rename, {})
        self.assertFalse(auto.alias_locked)
        self.assertEqual(native_path(f.binding, new, root="PLC"), auto.native_channel_path)
        self.assertEqual(auto.hmi_var_name, "设备0_PLC_Blocks_DB_B_2")
        self.assertEqual(planned_name(f.binding, new, root="PLC"), auto.hmi_var_name)
        saved = replace(new, hmi_var_id=17, hmi_var_name=auto.hmi_var_name, rw_dir=2,
                        hmi_channel_path=auto.native_channel_path)
        self.assertEqual(build_plan([saved], [new], [snapshot(saved)], binding=f.binding).items, [])
        for item in (replace(auto, hmi_var_name="PV-1"), replace(keep, hmi_var_name="PV_1")):
            f.items = [item]
            with self.assertRaisesRegex(ValueError, "命名规则|锁定别名"):
                f.preview()
        self.assertEqual(f.calls, [])


class FreeTagWire(TestCase):
    def setUp(self):
        with patch.object(sys, "path", [str(BRIDGE / "scripts"), *sys.path]):
            import test_stu_native_client as fixture
        self.f = f = fixture.StuNativeClientTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.client = fixture.stu
        self.op = self.client.DEVICE_FREETAG_IMPORT_COMMAND
        self.spec = dict(xml_path=str(f.root / "synthetic.xml"), device="PLC",
                         full_path=["COM2", "PLC"], parent_path=["COM2"], native_id=17)
        self.devices = [dict(is_tag_device=True, name="PLC", full_path=[port, "PLC"], depth=1,
                             parent_name=port, native_id=i, ui_path="FreeTag.ui")
                        for port, i in (("COM1", 7), ("COM2", 17))]
        self.saved = f.receipt(self.op, read_only=False, native_result_may_be_partial=False,
                               device="PLC", full_path=["COM2", "PLC"], native_id=17,
                               status="imported_and_saved", xml_loaded_and_parsed=True, tag_tree_updated=True)

    def run_import(self, rows, spec=None, saved=None):
        f = self.f
        f.queue.submit.reset_mock()
        f.queue.submit.side_effect = [
            f.receipt("device-catalog", device_count=len(rows), total_device_count=len(rows), devices=rows),
            saved or self.saved]
        return f.execute(self.op, spec=f.page_spec(self.spec if spec is None else spec))

    def test_unique_wrong_leaf_missing_ids_contradictions_and_ambiguity_only_read(self):
        first, target = self.devices
        for rows in ([first], [dict(target, native_id=7)], [dict(target, parent_name="COM1")],
                     [dict(target, depth=2)], [target, target],
                     [{k: v for k, v in target.items() if k != "native_id"}],
                     [dict(target, full_path=["COM2/PLC"])], [dict(target, native_id=True)]):
            with self.subTest(rows=rows):
                with self.assertRaisesRegex(ValueError, "FreeTag"):
                    self.run_import(rows)
                self.assertEqual([c.args[0]["op"] for c in self.f.queue.submit.call_args_list], ["device-catalog"])

    def test_qualified_request_pins_native_identity_and_never_auto_selects_a_leaf(self):
        for spec in (self.spec, dict(xml_path=self.spec["xml_path"], full_path=["COM2", "PLC"]),
                     dict(xml_path=self.spec["xml_path"], device="COM2/PLC"),
                     dict(xml_path=self.spec["xml_path"], native_id=17)):
            with self.subTest(spec=spec):
                self.assertEqual(self.run_import(self.devices, spec), self.saved)
                read, write = [c.args[0] for c in self.f.queue.submit.call_args_list]
                self.assertEqual(read["op"], "device-catalog")
                self.assertEqual(read["options"], dict(include_channels=False, include_native_ids="native_id" in spec))
                self.assertEqual(write["op"], self.op)
                self.assertEqual(write["expected_engine_sha256"], self.f.connection.engine_sha)
                self.assertEqual(write["options"], dict(spec, device="PLC", full_path=["COM2", "PLC"]))

    def test_metadata_is_local_and_never_masks_an_unknown_selector(self):
        tag = dict(tag="T", var_name="A", native_type=2)
        spec = dict(self.spec, vendor_version="v4", tags=[dict(tag, custom="meta")])
        self.assertEqual(self.run_import(self.devices, spec), self.saved)
        read, write = [call.args[0] for call in self.f.queue.submit.call_args_list]
        self.assertEqual(read["options"], dict(include_channels=False, include_native_ids=True))
        self.assertEqual(write["options"], dict(self.spec, tags=[tag]))
        for invalid in (dict(spec, fullpath=["COM1", "PLC"]),
                        dict(spec, tags=[dict(tag, custom="meta", device_row=1)])):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "Unknown Stu FreeTag"):
                self.run_import(self.devices, invalid)
            self.f.queue.submit.assert_not_called()

    def test_receipt_drift_is_a_failure_without_replay(self):
        for change in (dict(native_id=7), dict(native_id=True), dict(full_path=["COM1", "PLC"]),
                       dict(full_path=None), dict(device="Peer")):
            with self.subTest(change=change):
                receipt = dict(self.saved, **change)
                failure = self.run_import(self.devices, saved=receipt)
                self.assertEqual(failure["status"], "native_receipt_identity_mismatch")
                self.assertIs(failure["ok"], False)
                self.assertIs(failure["automatic_retry"], False)
                self.assertEqual(failure["native_receipt"], receipt)
                self.assertEqual(self.f.queue.submit.call_count, 2)

    def test_bad_selectors_are_rejected_before_any_queue_call(self):
        for change in (dict(full_path=[]), dict(full_path="COM2/PLC"), dict(full_path=["", "PLC"]),
                       dict(full_path=["COM2", "Other"]), dict(full_path=["COM2", None]),
                       dict(device_path=["COM1", "PLC"]), dict(parent_path=["COM1"]),
                       dict(native_id=None), dict(native_id=True), dict(native_id=-1), dict(native_id=2**31),
                       dict(device_row=1), dict(fullpath=["COM1", "PLC"]), dict(parent_path=[1])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.run_import([], dict(self.spec, **change))
            self.f.queue.submit.assert_not_called()
        path = self.f.page_spec(self.spec)
        path.write_text(json.dumps(self.spec)[:-1] + ', "native_id": 7}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.f.execute(self.op, spec=path)
        self.f.queue.submit.assert_not_called()
