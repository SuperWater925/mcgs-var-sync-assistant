"""Track U. Verify the plan/transaction boundary, including independent proof failures."""
from dataclasses import replace
from hashlib import file_digest
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from tests.external_samples import native_enabled, sample

from engine.adapters.hmi import mcgs_stu_batch, stu_inventory
from engine.adapters.hmi.mcgs_stu_cleanup import McgsStuCleanupBridge
from engine.core.hmi_reference_scanner import VariableReferenceReport
from engine.core.reconciler import HmiVariableRecord, reconcile
from engine.core.rollback import create_backup, restore_backup
from engine.core.unified import plan_inventory
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, HmiChannelSnapshot


def tag(name, **fields):
    return CanonicalTagIR(canonical_key="tia::" + name, symbolic_path=name, symbol_parts=[name],
                          container_kind="plc_tag_table", container_name="默认变量表",
                          canonical_type="Bool", mcgs_kind=1, access="RW", logical_address="%Q13.6",
                          external_accessible=True, external_visible=True, external_writable=True, **fields)


def sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


class StrictInventoryTests(unittest.TestCase):
    def setUp(self):
        self.binding = BindingConfig(hmi_device="设备0", plc_cpu="PLC", hmi_mode="offline_mcs")
        self.old = tag("Q13_6", hmi_var_name="工程原名", hmi_var_id=37, hmi_channel_path="PLC.Tags.默认变量表.Q13_6")
        self.ch = HmiChannelSnapshot(canonical_key=self.old.canonical_key, symbolic_path="Q13_6",
                                     hmi_channel_path=self.old.hmi_channel_path, hmi_var_id=37,
                                     hmi_var_name="工程原名", mcgs_kind=1, canonical_type="Bool", rw_dir=2)
        self.var = HmiVariableRecord("工程原名", 37, 1, bound_channels=(self.old.hmi_channel_path,))
        self.ref = VariableReferenceReport("工程原名", 37, False, self.var.bound_channels, (), True)
        self.inventory = SimpleNamespace(
            channels=[self.ch], variables=[self.var], reference_map={"工程原名": dict(vars(self.ref), project_sha256="sha")},
            receipt=dict(project_sha256="sha", source_sha256="sha", device_name=self.binding.hmi_device,
                         table_count=12, device_row="1", driver="siemens-s7plus", variable_count=1, channel_count=1,
                         simulated=False, roundtrip_equal=True))

    def rename(self, *unbound):
        plan, _ = plan_inventory(self.binding, "run", [self.old], [tag("Q13_7")], [self.ch],
                                 [self.var, *unbound], {"工程原名": self.ref})
        change, = plan.items
        self.assertEqual(change.action, DiffAction.RENAME_CANDIDATE)
        return change

    def test_casefold_conflict_with_unbound_variable_blocks_even_explicit_keep(self):
        change = self.rename(HmiVariableRecord("设备0_plc_tags_默认变量表_q13_7", 99, 1))
        self.assertEqual(change.cleanup_mode, "cascade_conflict")
        self.assertIn("重名", change.reason)
        args = (self.binding, [change], self.inventory, "sha", None, None)
        for modes in (None, {change.item_id: "keep_hmi_alias"}):
            with self.assertRaisesRegex(ValueError, "重名"):
                mcgs_stu_batch.prepare(*args, rename_modes=modes, manual_item_ids={change.item_id})

    def test_add_collision_with_rename_destination_or_unbound_variable(self):
        # Both 默认变量表.Q13_7 and 默认变量表_Q13.7 produce the same complete
        # native alias, despite the distinct container and PLC tag name.
        for variable in (self.var, HmiVariableRecord("设备0_PLC_Tags_默认变量表_Q13_7", 99, 1)):
            targets = [tag("Q13_7")] if variable is self.var else []
            other = replace(tag("7"), container_name="默认变量表_Q13", logical_address="%I2.0")
            plan, _ = plan_inventory(self.binding, "run", [self.old] if targets else [], targets + [other],
                                     [self.ch] if targets else [], [variable], {"工程原名": self.ref})
            add, = [i for i in plan.items if i.action == DiffAction.ADD]
            self.assertEqual((add.cleanup_mode, add.execution_tier, add.hmi_var_name),
                             ("name_conflict", "require_confirm", ""))

    def test_reconciler_does_not_choose_a_winner_between_normalized_additions(self):
        plan = reconcile([tag("轴[1].位置"), tag("轴_1__位置")], [], [], binding=self.binding)
        self.assertEqual(len(plan.items), 2)
        self.assertTrue(all(i.cleanup_mode == "name_conflict" and i.execution_tier == "require_confirm"
                            and not i.hmi_var_name for i in plan.items))

    def test_linked_deletion_groups_verified_peers_and_preserves_incomplete_scan_gate(self):
        peer = replace(self.ch, hmi_channel_path="PLC.Tags.默认变量表.Q13_5", canonical_key="tia::Q13_5",
                       symbolic_path="Q13_5")
        var = replace(self.var, bound_channels=(peer.hmi_channel_path, self.ch.hmi_channel_path))
        ref = replace(self.ref, device_channels=tuple(reversed(var.bound_channels)))
        change, = reconcile([], [peer, self.ch], [var], {var.var_name: ref}).items
        self.assertEqual(change.cleanup_mode, "delete_channel_and_variable")
        self.assertIn("全部 2 条", change.reason)
        for pending in (replace(ref, scan_complete=False),
                        replace(ref, device_channels=(self.ch.hmi_channel_path, dict(
                            path=peer.hmi_channel_path, driver_id="unknown")))):
            denied = reconcile([], [peer, self.ch], [var], {var.var_name: pending})
            self.assertTrue(denied.items)
            self.assertTrue(all(i.cleanup_mode == "review_only" for i in denied.items))

    def test_standalone_reconcile_and_ipc_distinguish_inventory_from_grants(self):
        import json
        second = replace(self.ch, symbolic_path="Q13_5", canonical_key="tia::Q13_5",
                         hmi_channel_path="PLC.Tags.默认变量表.Q13_5")
        paths = (self.ch.hmi_channel_path, second.hmi_channel_path)
        var = replace(self.var, bound_channels=paths)
        ref = dict(vars(replace(self.ref, device_channels=paths)), project_sha256="f"*64)
        refs = {var.var_name.casefold(): ref}
        channels = [self.ch, second]
        standalone = reconcile([], channels, [var], refs, binding=self.binding)
        item, = type(standalone).from_json(standalone.to_json()).items
        self.assertEqual(item.approved_channel_paths, paths)
        issue = McgsStuCleanupBridge._prepare
        command, = issue([item], refs, "f"*64, {})
        self.assertEqual(tuple(command["approved_channel_paths"]), paths)
        with self.assertRaisesRegex(ValueError, "逐通道授权"):
            issue([replace(item, approved_channel_paths=paths[:1])], refs, "f"*64, {})
        for scope in ("unknown", "foreign", "unresolved", "selected"):
            foreign = replace(second, native_scope=scope, native_cpu="Other", native_root="Second")
            disputed = reconcile([], [self.ch, foreign], [var], refs, binding=self.binding)
            self.assertTrue(disputed.items)
            self.assertFalse(any(i.approved_channel_paths or i.cleanup_mode == "delete_channel_and_variable"
                                 for i in disputed.items))
        for active in ([], [self.old]):
            plan = plan_inventory(self.binding, "contract", [], active, channels, [var], refs)[0]
            result = json.loads(json.dumps(plan.public_dict(), ensure_ascii=False))
            wire = [x for x in result["items"] if x.get("hmi_var_id") == var.var_id]
            self.assertTrue(wire)
            for row in wire:
                self.assertEqual(row["bound_channels"], list(paths))
                self.assertEqual(row.get("approved_channel_paths", []), [] if active else list(paths))
            if active:
                self.assertFalse(any(i.approved_channel_paths for i in
                                     reconcile(active, channels, [var], refs, binding=self.binding).items))

    def test_shared_variable_requires_complete_path_retirement_even_on_cold_scan(self):
        other = tag("Q13_5", hmi_var_id=37, hmi_var_name=self.var.var_name,
                    hmi_channel_path="PLC.Tags.默认变量表.Q13_5")
        peer = replace(self.ch, hmi_channel_path=other.hmi_channel_path, canonical_key=other.canonical_key,
                       symbolic_path=other.symbolic_path)
        paths = (self.ch.hmi_channel_path, other.hmi_channel_path)
        var = replace(self.var, bound_channels=paths)
        refs = {var.var_name: replace(self.ref, device_channels=paths)}
        for history in ([], [self.old], [self.old, other]):
            def plan(tags):
                return plan_inventory(self.binding, "shared", history, tags, [self.ch, peer], [var], refs)[0].items
            with self.subTest(history=len(history)):
                for tags in ([other], [self.old], [replace(other, eligibility="pending_validation")],
                             [replace(self.old, external_visible=False), other]):
                    items = plan(tags)
                    self.assertTrue(items)
                    self.assertFalse(any(i.approved_channel_paths or i.cleanup_mode == "delete_channel_and_variable"
                                         for i in items), items)
                    self.assertTrue(all(i.execution_tier == "require_confirm" for i in items
                                        if i.action in (DiffAction.DELETE, DiffAction.VISIBILITY_REVOKED)))
                for retired in ([], [replace(self.old, external_visible=False), replace(other, external_visible=False)]):
                    item, = plan(retired)
                    self.assertEqual(item.cleanup_mode, "delete_channel_and_variable", item)
                    self.assertCountEqual(item.approved_channel_paths, paths)
                    self.assertEqual(type(item).from_dict(item.to_dict()).approved_channel_paths, item.approved_channel_paths)
                    with self.assertRaisesRegex(ValueError, "路径"):
                        replace(item, approved_channel_paths=[paths[0], paths[0].swapcase()])

    def test_single_channel_bridge_defaults_to_cascade(self):
        bridge = McgsStuCleanupBridge.__new__(McgsStuCleanupBridge)
        for kwargs, expected in (({}, "cascade_rename"), ({"rename_mode": "keep_hmi_alias"}, "keep_hmi_alias")):
            with patch.object(bridge, "execute_offline") as call:
                bridge.rebind_channel_path(self.binding, self.ch, self.var, tag("Q13_7"), **kwargs)
                item, = call.call_args.args[1]
                self.assertEqual(call.call_args.kwargs["rename_modes"], {item.item_id: expected})

    def test_native_preflight_does_not_ignore_missing_or_positive_evidence(self):
        item = self.rename()
        row = dict(snapshot_sha256="sha", raw_root=None, run_id="run")
        for ref in (replace(self.ref, scan_complete=False), replace(self.ref, external_references=("画面/控件",))):
            # An independent targeted re-scan may now close coverage gaps.
            # With neither scan complete, the edit still cannot auto-commit.
            self.inventory.reference_map["工程原名"]["scan_complete"] = ref.scan_complete
            with patch.object(stu_inventory, "McgsStuCleanupBridge") as bridge, \
                    patch.object(stu_inventory, "_references", return_value={"工程原名": ref}):
                bridge.return_value.read_offline.return_value = self.inventory
                with self.assertRaisesRegex(ValueError, "data-rename-referenced"):
                    stu_inventory.native_executor(self.binding, [item], {}, row, None, False)
                bridge.return_value.execute_mixed.assert_not_called()

    def test_reject_inconsistent_rename_or_dangling_receipt_before_publication(self):
        item = self.rename()
        native_alias = "设备0_PLC_Tags_默认变量表_Q13_7"
        new = replace(self.ch, canonical_key="tia::Q13_7", symbolic_path="Q13_7", hmi_var_name=native_alias,
                      hmi_channel_path="PLC.Tags.默认变量表.Q13_7")
        proof = dict(zero_dangling_channels=True, dangling_channel_count=0, variable_count=1, channel_count=1,
                     changed_paths={self.ch.hmi_channel_path: new.hmi_channel_path}, removed_paths=[],
                     removed_var_ids=[], removed_var_names=[], added_channel_count=0, allocated_object_count=0,
                     renamed_variables=[dict(var_id=37, old_name="工程原名", new_name=native_alias,
                                             old_path=self.ch.hmi_channel_path, new_path=new.hmi_channel_path)])
        def read(receipt, channel=new):
            return mcgs_stu_batch.result([item], self.inventory, receipt, [channel.to_dict()], False)
        result = read(proof)
        self.assertEqual(result.upserts[0].hmi_var_id, 37)
        self.assertEqual(result.details[0]["var_name"], native_alias)
        for bad in (dict(proof, dangling_channel_count=1), dict(proof, zero_dangling_channels=False),
                    dict(proof, renamed_variables=[]), dict(proof, removed_paths=["其他"])):
            with self.assertRaises(ValueError):
                read(bad)
        for wrong in (replace(new, hmi_var_id=38), replace(new, hmi_var_name="工程原名"),
                      replace(new, hmi_var_name="Q13_7")):
            with self.assertRaises(ValueError):
                read(proof, wrong)


@unittest.skipUnless(native_enabled() and sample("R8_PROJECT").is_file(),
                     "需要显式启用全流程隔离验收并提供 R8_PROJECT")
class NativeSelectionTests(unittest.TestCase):
    def test_s7plus_plan_rescan_rename_commit_and_restore(self):
        from tests.test_reconciler_and_cleanup import S7_SOURCE
        original = sha(S7_SOURCE)
        self.addCleanup(lambda: self.assertEqual(sha(S7_SOURCE), original))
        with tempfile.TemporaryDirectory(prefix="track-u-plan-") as directory:
            work = Path(directory)
            copy = work / "staged.MCS"
            shutil.copyfile(S7_SOURCE, copy)
            self.assertEqual(original, sha(copy))
            binding = BindingConfig(hmi_device="设备0", hmi_mode="offline_mcs", hmi_project_path=str(copy))
            reader = McgsStuCleanupBridge(work_root=work)
            alias = "设备0_PLC_Tags_默认变量表_"
            inv = reader.read_offline(binding, reference_names=[alias + "Q13_7"])
            # Free an existing, same-type, driver-verified leaf on the copy.
            var, = [v for v in inv.variables if v.var_name == alias + "Q13_7"]
            first = create_backup(copy, work / "backups")
            reader.delete_orphan_variable(binding, var, reference_map=inv.reference_map, expected_sha256=original,
                                          dry_run=False, backup=first)
            before = sha(copy)
            inv = reader.read_offline(binding, reference_names=[alias + "Q13_6"])
            channel, = [c for c in inv.channels if c.hmi_var_name == alias + "Q13_6"]
            old = tag("Q13_6", hmi_var_name=channel.hmi_var_name, hmi_var_id=channel.hmi_var_id,
                      hmi_channel_path=channel.hmi_channel_path, comment=channel.comment)
            plan, _ = plan_inventory(binding, "run", [old], [tag("Q13_7")], [channel],
                                     inv.variables, inv.reference_map)
            change, = plan.items
            self.assertEqual(change.action, DiffAction.RENAME_CANDIDATE)
            submit = stu_inventory.native_executor(binding, [change], {},
                                                    dict(snapshot_sha256=before, raw_root=None, run_id="run"),
                                                    work, allow_static_cleanup=True)
            preview = submit(dry_run=True)
            self.assertEqual(preview.accepted_ids, {change.item_id})
            self.assertEqual(sha(copy), before)
            second = create_backup(copy, work / "backups")
            execution = submit(dry_run=False, backup=second)
            self.assertEqual(execution.accepted_ids, preview.accepted_ids)
            mapped, = execution.upserts
            self.assertEqual((mapped.hmi_var_name, mapped.hmi_var_id), (alias + "Q13_7", channel.hmi_var_id))
            self.assertTrue(execution.receipt["independent_readback"])
            self.assertTrue(execution.receipt["zero_dangling_channels"])
            self.assertEqual(sha(copy), execution.receipt["project_sha256"])
            for backup, expected in ((second, before), (first, original)):
                restore_backup(backup["manifest_path"], expected_source=copy)
                self.assertEqual(sha(copy), expected)
