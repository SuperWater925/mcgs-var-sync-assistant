"""No process enumeration or native RPC. Exercise the real receipt checks with a private model."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from engine.adapters.hmi import stu_lifecycle as lifecycle
from engine.adapters.hmi.mcgs_stu import StuBridge
from engine.adapters.hmi.mcgs_stu_bridge import RealExecution, _sha
from engine.adapters.hmi.mcgs_stu_cleanup import CleanupInventory
from engine.core.hmi_reference_scanner import VariableReferenceReport
from engine.core.orchestrator import Orchestrator
from engine.core.reconciler import HmiVariableRecord
from engine.core.rollback import create_backup
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem, HmiChannelSnapshot
from tests.test_stu_equivalence import _image
from engine.core.hmi_reference_scanner import _Jet
from engine.adapters.hmi.jet_inventory import _tables


class LifecycleTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.connection = self.root / "session.json"
        self.project = self.root / "fixture.MCS"
        self.project.write_bytes(b"before")
        self.original = _sha(self.project)
        self.pid, self.created = 218, 130000000000042000
        self.connection.write_text(json.dumps(dict(family="stu", status="connected",
            target=dict(pid=self.pid, creation_filetime=self.created, editor=str(self.root / "McgsSetStu.exe")))))
        self.binding = BindingConfig(hmi_device="设备0", hmi_project_path=str(self.project), hmi_mode="online_stu",
                                     hmi_options={"connection": str(self.connection)})
        self.events = []
        self.open = True
        self.editor_lock = False
        self.problem = ""
        self.old = CanonicalTagIR(symbolic_path="Old", hmi_channel_path="DB.Old", hmi_var_name="Old",
                                  hmi_var_id=2, mcgs_kind=1, rw_dir=2)
        self.remove = DiffItem(action=DiffAction.DELETE, old_tag=self.old, hmi_var_name="Old",
                               requires_reference_check=True, cleanup_mode="delete_channel_and_variable")
        self.add = DiffItem(action=DiffAction.ADD, new_tag=CanonicalTagIR(symbolic_path="New"),
                            hmi_var_name="New", execution_tier="auto_apply")
        # Exercise lifecycle-only operations with a type change. The native
        # deletion path must never acquire this executor, even in mixed batches.
        old = replace(self.old, canonical_key="tia::Old", canonical_type="Bool")
        self.edit = DiffItem(action=DiffAction.UPDATE_TYPE, canonical_key=old.canonical_key,
                             symbolic_path=old.symbolic_path, hmi_var_name=old.hmi_var_name,
                             hmi_var_id=old.hmi_var_id, old_tag=old,
                             new_tag=replace(old, canonical_type="Int16", mcgs_kind=2, content_hash=""))
        self.items = [self.edit, self.add]
        self.row = dict(snapshot_sha256=self.original, run_id="private", raw_root=None)
        self.before = self.entry("Old", 2)
        self.edited = self.entry("Old", 2, kind=2)
        self.after = self.join(self.edited, self.entry("New", 5))
        self.upserts = []
        self.cold_ro = set()
        self.manual_snapshots = []
        self.module = "Siemens_S7plus_1200_1500_Tag.ui"
        self.processes = self.enterContext(patch.object(lifecycle.auto_route, "_stu_processes",
                                                        return_value={self.pid: self.created}))
        self.transport = self.enterContext(patch.object(lifecycle._Session, "_run", side_effect=self.rpc))
        self.enterContext(patch.object(lifecycle.subprocess, "run", side_effect=AssertionError("禁止调用外部进程")))
        self.enterContext(patch.object(lifecycle.McgsStuCleanupBridge, "read_offline", side_effect=self.archive))
        self.original_native = lifecycle.stu_inventory.native_executor
        self.native = self.enterContext(patch.object(lifecycle.stu_inventory, "native_executor", side_effect=self.factory))
        publish = lifecycle.mcgs_stu_bridge._publish

        def live_publish(target, *args, **kwargs):
            self.assertFalse(self.open)
            self.assertEqual(target, self.project)
            self.assertEqual(kwargs["rotated_at_close"], self.problem == "rotate")
            publish(target, *args, **kwargs)
            self.events.append("publish")
        self.enterContext(patch.object(lifecycle.mcgs_stu_bridge, "_publish", side_effect=live_publish))

    @staticmethod
    def join(first, second):
        return first[0] + second[0], first[1] + second[1]

    @staticmethod
    def entry(name, ident, *, kind=1, direction=2, comment="", orphan=False):
        channel = HmiChannelSnapshot(hmi_channel_path="DB." + name, hmi_var_name=name, hmi_var_id=ident,
                                     mcgs_kind=kind, rw_dir=direction)
        var = HmiVariableRecord(name, ident, kind, comment, bound_channels=() if orphan else ("DB." + name,))
        return ([] if orphan else [channel]), [var]

    def model(self, path):
        return self.after if Path(path).read_bytes() == b"after" else self.before

    def archive(self, binding, *, reference_names, require_compiled_ids=False):
        self.assertEqual(binding.hmi_mode, "offline_mcs")
        channels, variables = self.model(binding.hmi_project_path)
        sha = _sha(binding.hmi_project_path)
        gaps = {"incomplete": ["WndPage"], "security": ["SecurityGroup", "SecurityUser:protected"]}
        refs = {v.var_name.casefold(): dict(
            var_name=v.var_name, var_id=v.var_id + int(self.problem == "stale"),
            is_system=v.is_system, project_sha256=sha, scan_complete=self.problem not in gaps,
            uncovered_areas=gaps.get(self.problem, []),
            device_channels=["Other.Path"] if self.problem == "foreign" else list(v.bound_channels),
            external_references=["WndPage"] if self.problem == "static_consumer" else [])
            for v in variables if v.var_name in reference_names}
        receipt = dict(project_sha256=sha, source_sha256=sha, table_count=len(_tables(_Jet(_image()))),
                       device_name=binding.hmi_device, device_row="1", simulated=False,
                       variable_count=len(variables), channel_count=len(channels), roundtrip_equal=True,
                       driver="siemens-s7plus" if binding.plc_platform == "tia_portal" else "inovance-freetag")
        if require_compiled_ids:
            receipt.update(channel_obj_ids_verified=True, zero_dangling_channels=True)
        return CleanupInventory(channels, variables, refs, receipt)

    def factory(self, binding, items, modes, row, work, allow_static_cleanup):
        self.assertEqual(binding.hmi_mode, "offline_mcs")
        self.manual_snapshots.append(row.get("manual_item_ids"))

        def run(*, dry_run, backup=None, rotated_at_close=False):
            path = Path(binding.hmi_project_path)
            self.events.append("preview" if dry_run else "stage")
            if not dry_run:
                self.assertTrue(self.open)
                self.assertNotEqual(path, self.project)
                self.assertEqual(backup["source_sha256"], _sha(self.project))
                lifecycle._check_backup(path, self.original, backup)
                path.write_bytes(b"after")
            receipt = dict(preflight_passed=True, committed=not dry_run, published=not dry_run,
                           project_sha256=_sha(path), zero_dangling_channels=True,
                           independent_readback=True, references_rechecked=True,
                           all_unlisted_fields_unchanged=True)
            return RealExecution(self.model(path)[0], self.upserts, [],
                                 [dict(item_id=i.item_id, accepted=True) for i in items], receipt)
        return run

    def state(self):
        return dict(lifecycle_state="open" if self.open else "closed", verified_same_project=self.open,
                    roots_agree=True, current_root_present=self.open, canonical_root_present=self.open,
                    root_modified=self.problem == "dirty", open_in_progress=False, project_file_available=True,
                    project_sha256=_sha(self.project))

    def rpc(self, op, **kw):
        self.events.append(op)
        result = dict(ok=True, engine_family="McgsStu", op=op, process_id=self.pid, thread_id=4,
                      creation_filetime=self.created, engine_sha256="d" * 64, engineering_delivery_scope_sha256="a" * 64,
                      read_only=True, write_attempted=False, project_path=str(self.project),
                      application_project_path=str(self.project), expected_project=str(self.project))
        if op == StuBridge.STATE:
            result.update(self.state())
        elif op in (StuBridge.CLOSE, StuBridge.OPEN):
            self.assertEqual(self.open, op == StuBridge.CLOSE)
            before = self.state()
            self.open = not self.open
            verb = "open" if self.open else "close"
            result.update(self.state())
            result.update(state_before=before, state_after=self.state(), status="project_" + verb + ("ed" if self.open else "d"),
                          operation_phase="complete", close_confirmed_empty=not self.open,
                          open_confirmed_same_project=self.open, clean_open_documents=dict(device=1, strategy=0, control=0, page=2))
            result[verb + "_entered"] = result[verb + "_returned"] = True
            if self.open and self.problem == "wrong_pid":
                result["process_id"] += 1
            if self.editor_lock:
                lock = self.project.with_suffix(".ldb")
                if self.open:
                    lock.touch()
                else:
                    lock.unlink()
            if not self.open and self.problem == "lock":
                self.project.with_suffix(".ldb").touch()
            if not self.open and self.problem == "rotate":
                self.project.with_suffix(".MCS.bak").write_bytes(self.project.read_bytes())
            if not self.open and self.problem == "compacted":
                self.project.write_bytes(b"unexpected image")
            if not self.open and self.problem == "child":
                result["state_before"]["root_modified"] = True
            if not self.open and self.problem == "uncertain":
                raise TimeoutError("close pending")
        elif op == "data-reference-read":
            result["op"] = "data-reference-inspect"
            status = int(self.problem == "consumer")
            name = kw["spec"]["name"]
            result.update(record=kw["spec"], before_reference=dict(target_linker=name, status=status,
                          first_reference_linker="Prog" if status else ""),
                          registered_incoming_edges=[dict(source="Prog", target=name)] if status else [])
            if self.problem in ("self_edge", "other_device", "self_and_consumer", "doc_dirty"):
                device = "设备1" if self.problem == "other_device" else self.binding.hmi_device
                source, target = "MCGS.设备窗口." + device, "MCGS.数据对象." + name
                result.update(before_reference=dict(target_linker=target, first_reference_linker=source, status=1),
                              registered_incoming_edges=[dict(source=source, target=target)])
                if self.problem == "self_and_consumer":
                    result["registered_incoming_edges"].append(dict(source="MCGS.用户窗口.画面1", target=target))
        elif op == "device-catalog":
            channels, _ = self.model(self.project)
            rows = [dict(tag_name=ch.hmi_channel_path, var_name=ch.hmi_var_name, rw_dir=ch.rw_dir,
                         vector_index=index, ch_index=index, var_type=ch.mcgs_kind)
                    for index, ch in enumerate(channels)]
            for row in rows:
                if row["var_name"] in self.cold_ro and row["rw_dir"] == 0:
                    row["rw_dir"] = 2
                    if self.problem == "direction_after_f4" and "compile" in self.events:
                        row["rw_dir"] = 0
            if self.problem == "wrong_path" and StuBridge.OPEN in self.events:
                rows[0]["tag_name"] = "bad"
            device = dict(name=self.binding.hmi_device, ui_path=self.module, is_tag_device=True,
                          channels=rows, channel_count=len(rows), bound_channel_count=len(rows), modified=False)
            if self.problem in ("self_edge", "doc_dirty"):
                device.update(modified=True, helper_modified=True, data_modified=True, has_doc_owner=True)
            result.update(device_doc_dirty=int(self.problem == "doc_dirty"), device_count=1,
                          total_device_count=1, devices=[device])
        elif op == "data-catalog":
            _, variables = self.model(self.project)
            drift = int(self.problem == "wrong_id" and StuBridge.OPEN in self.events)
            records = [dict(index=index, name=var.var_name, native_type=var.mcgs_kind, comment=var.comment,
                            native_id=var.var_id + drift) for index, var in enumerate(variables)]
            result.update(offset=0, data_count=len(records), data_module_dirty=int(self.problem == "unsaved"),
                          next_offset=None, records=records)
        elif op == "compile":
            result.update(native_compile_verified=True, errors=int(self.problem == "F4"))
        elif op == "project-save":
            if self.problem == "persist_cold":
                self.after = [replace(ch, rw_dir=2) for ch in self.after[0]], self.after[1]
            result.update(status="project_saved", project_saved=True, device_module_saved=True,
                          data_module_saved=True, device_dirty_after=False, data_dirty_after=False,
                          root_dirty_after=False)
        else:
            self.fail(op)
        return result

    def executor(self):
        return lifecycle.lifecycle_executor(self.binding, self.items, {}, self.row, self.root, False)

    def test_preview_and_single_backup_commit_for_both_drivers(self):
        for platform, module in (("tia_portal", self.module), ("inovance_ifa", "Inovance_EVOs_Ethernet_FreeTag.ui")):
            with self.subTest(platform=platform):
                self.binding = replace(self.binding, plc_platform=platform)
                self.module = module
                self.project.write_bytes(b"before")
                self.events.clear()
                run = self.executor()
                preview = run()
                self.assertEqual(preview.accepted_ids, {i.item_id for i in self.items})
                mode = "online_stu" if platform == "tia_portal" else "online_stu_freetag"
                self.assertEqual(preview.receipt["execution_mode"], mode)
                self.assertTrue(preview.receipt["requires_clean_reopen"])
                self.assertFalse(preview.receipt["native_compile_verified"])
                self.assertNotIn(StuBridge.CLOSE, self.events)
                self.assertNotIn("project-save", self.events)
                backup = create_backup(self.project, self.root / "snapshots")
                result = run(dry_run=False, backup=backup)
                self.assertTrue(result.receipt["native_compile_verified"])
                self.assertEqual(result.receipt["execution_mode"], mode)
                self.assertEqual(result.receipt["project_sha256"], _sha(self.project))
                self.assertEqual([e for e in self.events if e in ("preview", "stage", "publish", "compile",
                                  "project-save", StuBridge.CLOSE, StuBridge.OPEN)],
                                 ["preview", "stage", StuBridge.CLOSE, "publish", StuBridge.OPEN,
                                  "compile", "project-save"])
                with self.assertRaisesRegex(ValueError, "禁止重放"):
                    run(dry_run=False, backup=backup)

    def test_no_delete_action_can_enter_close_publish_or_reopen(self):
        victim = replace(self.old, hmi_channel_path="DB.Gone", hmi_var_name="Gone", hmi_var_id=3,
                         symbolic_path="Gone", canonical_key="tia::Gone", content_hash="")
        for action in (DiffAction.DELETE, DiffAction.VISIBILITY_REVOKED, DiffAction.ORPHAN_HMI_VARIABLE):
            for mixed in (False, True):
                with self.subTest(action=action, mixed=mixed):
                    deletion = replace(self.remove, action=action, old_tag=victim, hmi_var_id=3, hmi_var_name="Gone",
                                       canonical_key=victim.canonical_key, symbolic_path=victim.symbolic_path,
                                       execution_tier="require_confirm" if mixed else "auto_apply")
                    if action == DiffAction.VISIBILITY_REVOKED:
                        deletion = replace(deletion, new_tag=replace(victim, external_visible=False, content_hash=""))
                    elif action == DiffAction.ORPHAN_HMI_VARIABLE:
                        orphan = replace(victim, hmi_channel_path="", canonical_key="orphan::3", content_hash="")
                        deletion = replace(deletion, old_tag=orphan, canonical_key=orphan.canonical_key,
                                           cleanup_mode="delete_variable")
                    self.before = self.join(self.entry("Old", 2), self.entry("Gone", 3,
                                            orphan=action == DiffAction.ORPHAN_HMI_VARIABLE))
                    self.items = [self.edit, deletion, self.add] if mixed else [deletion]
                    self.row["manual_item_ids"] = frozenset([deletion.item_id]) if mixed else frozenset()
                    with self.assertRaisesRegex(ValueError, "在线删除.*禁止关闭"):
                        self.executor()
                    self.assertEqual(self.events, [])
                    self.native.assert_not_called()
                    self.assertTrue(self.open)
                    self.assertEqual(_sha(self.project), self.original)

    def test_unsupported_operations_and_missing_backup_cannot_close(self):
        for mode in ([self.add], [replace(self.remove, action=DiffAction.CONFLICT_HMI_DRIFT)],
                     [replace(self.remove, action=DiffAction.UPDATE_TYPE)],
                     [replace(self.remove, action=DiffAction.RENAME_CANDIDATE, hmi_references=["Prog"])]):
            self.items = mode
            with self.assertRaises(ValueError):
                self.executor()
        self.items = [self.edit]
        run = self.executor()
        with self.assertRaisesRegex(ValueError, "预检"):
            run(dry_run=False)
        run()
        with self.assertRaisesRegex(ValueError, "备份"):
            run(dry_run=False)
        self.assertNotIn(StuBridge.CLOSE, self.events)

    def test_dirty_or_uncertain_references_fail_closed(self):
        for issue in ("unsaved", "dirty", "consumer", "static_consumer", "incomplete",
                      "self_and_consumer", "other_device", "doc_dirty"):
            self.problem = issue
            with self.subTest(issue=issue), self.assertRaises(ValueError):
                self.executor()()
        self.assertNotIn(StuBridge.CLOSE, self.events)
        self.assertNotIn("publish", self.events)

    def test_native_linker_and_sticky_object_flag_on_clean_saved_tag_device(self):
        self.problem = "self_edge"
        self.items = [replace(self.edit, execution_tier="auto_apply"), self.add]
        run = self.executor()
        run()
        result = run(dry_run=False, backup=create_backup(self.project, self.root / "snapshots"))
        self.assertEqual(len(result.accepted_ids), 2)
        self.assertTrue(result.receipt["native_compile_verified"])
        self.assertEqual(self.events.count(StuBridge.CLOSE), 1)

    def test_automatic_edits_reopen_verify_and_restore_despite_non_business_gaps(self):
        self.problem = "security"
        for action, new, after in (
            (DiffAction.RENAME_CANDIDATE, replace(self.old, symbolic_path="New"), self.entry("New", 2)),
            (DiffAction.UPDATE_TYPE, replace(self.old, mcgs_kind=2), self.entry("Old", 2, kind=2)),
            (DiffAction.UPDATE_ACCESS, replace(self.old, rw_dir=0), self.entry("Old", 2, direction=0)),
        ):
            with self.subTest(action=action):
                self.events.clear()
                self.after = after
                self.items = [replace(self.edit, action=action, execution_tier="auto_apply",
                                      old_tag=self.old, new_tag=new)]
                run = self.executor()
                run()
                self.assertNotIn(StuBridge.CLOSE, self.events)
                backup = create_backup(self.project, self.root / "snapshots")
                result = run(dry_run=False, backup=backup)
                self.assertTrue(result.receipt["native_compile_verified"])
                self.assertTrue(result.receipt["same_process_reopened"])
                self.assertTrue(result.receipt["zero_dangling_channels"])
                self.assertEqual(result.channels, after[0])
                for op in ("publish", StuBridge.CLOSE, StuBridge.OPEN, "compile", "project-save"):
                    self.assertEqual(self.events.count(op), 1)
                backup.update(execution_mode="online_stu", published_sha256=result.receipt["project_sha256"])
                lifecycle.rollback_open(self.binding, backup)
                self.assertEqual(_sha(self.project), self.original)
                self.assertTrue(self.open)

    def test_manual_selection_overrides_only_selected_business_references(self):
        self.items = [replace(self.edit, blocked_by_references=True, hmi_references=["Prog"]), self.add]
        self.row["manual_item_ids"] = frozenset([self.add.item_id])
        with self.assertRaisesRegex(ValueError, "业务引用"):
            self.executor()
        selected = frozenset([self.edit.item_id])
        self.row["manual_item_ids"] = selected
        for issue in ("consumer", "static_consumer", "incomplete"):
            with self.subTest(issue=issue):
                self.problem = issue
                self.project.write_bytes(b"before")
                run = self.executor()
                run()
                result = run(dry_run=False, backup=create_backup(self.project, self.root / "snapshots"))
                self.assertTrue(result.receipt["native_compile_verified"])
                self.assertEqual(self.manual_snapshots[-2:], [selected, selected])

    def test_manual_cannot_override_system_device_name_or_identity_guards(self):
        self.row["manual_item_ids"] = frozenset([self.edit.item_id])
        for name in ("$InputSTime", "$InputETime", "$状态"):
            self.before = self.entry(name, 2)
            self.items = [replace(self.edit, hmi_var_name=name, old_tag=replace(
                self.old, hmi_var_name=name, hmi_channel_path="DB." + name))]
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "系统|通讯状态"):
                self.executor()()
        self.before = self.entry("Old", 2)
        self.items = [self.edit]
        for issue in ("foreign", "stale"):
            self.problem = issue
            with self.subTest(issue=issue), self.assertRaises(ValueError):
                self.executor()()
        self.items = [replace(self.edit, cleanup_mode="name_conflict")]
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.executor()
        self.items = [replace(self.edit, action=DiffAction.RENAME_CANDIDATE,
                              new_tag=replace(self.old, symbolic_path="New"), alias_locked=True)]
        with self.assertRaisesRegex(ValueError, "锁定"):
            self.executor()
        self.assertNotIn(StuBridge.CLOSE, self.events)
        self.assertNotIn("publish", self.events)

    def test_new_reference_between_preview_and_automatic_commit_prevents_close(self):
        self.items = [replace(self.edit, execution_tier="auto_apply")]
        self.after = self.edited
        run = self.executor()
        run()
        self.problem = "consumer"
        with self.assertRaisesRegex(ValueError, "业务引用"):
            run(dry_run=False, backup=create_backup(self.project, self.root / "snapshots"))
        self.assertNotIn(StuBridge.CLOSE, self.events)
        self.assertNotIn("publish", self.events)

    def test_manual_force_does_not_override_failed_f4_or_authorize_replay(self):
        self.problem = "F4"
        self.items = [replace(self.edit, blocked_by_references=True, hmi_references=["Prog"])]
        self.after = self.edited
        self.row["manual_item_ids"] = frozenset([self.edit.item_id])
        submit = self.executor()
        submit()
        backup = create_backup(self.project, self.root / "snapshots")
        with self.assertRaisesRegex(RuntimeError, "禁止重放.*F4"):
            submit(dry_run=False, backup=backup)
        with self.assertRaisesRegex(ValueError, "禁止重放"):
            submit(dry_run=False, backup=backup)
        self.assertEqual(self.events.count("publish"), 1)
        self.assertNotIn("project-save", self.events)
        self.assertEqual(_sha(backup["backup_path"]), self.original)

    def test_automatic_retype_restores_both_images_after_clean_close_rotation(self):
        self.problem = "rotate"
        self.items = [replace(self.edit, execution_tier="auto_apply")]
        self.after = self.edited
        sidecar = self.project.with_suffix(".MCS.bak")
        sidecar.write_bytes(b"original editor backup")
        before = _sha(sidecar)
        submit = self.executor()
        submit()
        backup = create_backup(self.project, self.root / "snapshots")
        result = submit(dry_run=False, backup=backup)
        self.assertEqual(_sha(sidecar), self.original)
        backup.update(execution_mode="online_stu", published_sha256=result.receipt["project_sha256"])
        lifecycle.rollback_open(self.binding, backup)
        self.assertEqual((_sha(self.project), _sha(sidecar)), (self.original, before))

    def test_g2_native_update_access_accepts_only_verified_ro_on_first_open(self):
        old = replace(self.old, access="RW", external_writable=True)
        ro = replace(old, access="RO", external_writable=False, rw_dir=0)
        self.items = [replace(self.edit, action=DiffAction.UPDATE_ACCESS, old_tag=old, new_tag=ro,
                              execution_tier="auto_apply", cleanup_mode="")]
        self.cold_ro = {"Old"}
        for issue in ("", "persist_cold", "direction_after_f4", "unverified_ro"):
            with self.subTest(issue=issue):
                self.problem = issue
                self.project.write_bytes(b"before")
                self.events.clear()
                self.after = self.entry("Old", 2, direction=0)
                self.upserts = [old if issue == "unverified_ro" else ro]
                submit = self.executor()
                submit()
                backup = create_backup(self.project, self.root / "snapshots")
                if issue in ("direction_after_f4", "unverified_ro"):
                    with self.assertRaisesRegex(RuntimeError, "禁止重放"):
                        submit(dry_run=False, backup=backup)
                    self.assertNotIn("project-save", self.events)
                else:
                    result = submit(dry_run=False, backup=backup)
                    self.assertTrue(result.receipt["native_compile_verified"])
                    self.assertEqual(self.events.count("project-save"), 1)

    def test_g2_native_retype_preserves_ro_survivor_and_reopens_rollback(self):
        survivor = replace(self.old, hmi_var_name="Temp", hmi_channel_path="DB.Temp",
                           hmi_var_id=3, access="RO", external_writable=False, rw_dir=0)
        self.items = [replace(self.edit, execution_tier="auto_apply")]
        untouched = self.entry("Temp", 3, direction=0)
        self.after = self.join(self.edited, untouched)
        self.before = self.join(self.before, untouched)
        self.cold_ro = {"Temp"}
        self.row["context"] = {"adoptable": [survivor.to_dict()]}
        submit = self.executor()
        submit()
        backup = create_backup(self.project, self.root / "snapshots")
        result = submit(dry_run=False, backup=backup)
        backup.update(execution_mode="online_stu", published_sha256=result.receipt["project_sha256"],
                      baseline_json=json.dumps([self.old.to_dict(), survivor.to_dict()]),
                      current_mappings=[self.edit.new_tag, survivor])
        lifecycle.rollback_open(self.binding, backup)
        self.assertEqual(_sha(self.project), self.original)
        self.assertEqual(self.events.count("compile"), 2)

    def test_native_direction_exception_requires_matching_plc_readonly_identity(self):
        ro = replace(self.old, access="RO", external_writable=False, rw_dir=0)
        original = [("DB.Old", "Old", 2, 1, 0)], {2: ("Old", 1, "")}
        opened = [("DB.Old", "Old", 2, 1, 2)], original[1]
        allowed = lifecycle._native_ro(self.binding, [ro])
        self.assertTrue(lifecycle._matches_image(original, opened, allowed))
        self.assertFalse(lifecycle._matches_image(opened, original, allowed))
        self.assertFalse(lifecycle._native_ro(self.binding, [ro, replace(ro, access="RW")]))
        for tag in (replace(ro, hmi_channel_path="Other.Old"), replace(ro, hmi_var_id=3),
                    replace(ro, hmi_var_name="Old2"), replace(ro, mcgs_kind=2),
                    replace(ro, access="RW"), replace(ro, external_writable=True), replace(ro, external_writable=None)):
            self.assertFalse(lifecycle._matches_image(original, opened, lifecycle._native_ro(self.binding, [tag])))
        for binding in (replace(self.binding, s7plus_direction_policy="tia"),
                        replace(self.binding, plc_platform="inovance_ifa")):
            self.assertFalse(lifecycle._matches_image(original, opened, lifecycle._native_ro(binding, [ro])))
        for target in (([("DB.Old", "Old", 2, 1, 1)], original[1]),
                       ([("DB.Other", "Old", 2, 1, 2)], original[1]),
                       (opened[0], {2: ("Old", 1, "changed")})):
            self.assertFalse(lifecycle._matches_image(original, target, allowed))

    def test_explicit_lifecycle_offline_batch_and_keep_pure_add_hot(self):
        # Exercise the real orchestration, reference gates and mixed planner.
        # No PLC attachment, editor, archive or publication on the host.
        self.native.side_effect = self.original_native
        configured = replace(self.binding, plc_cpu="CPU", hmi_mode="auto", hmi_options={"device_row": 1})
        engine = Orchestrator(None, state_dir=self.root)
        row = dict(self.row, raw_root=str(self.root))
        self.editor_lock = True
        self.project.with_suffix(".ldb").touch()

        def discover(work, command, *args):
            if command == "turnkey":
                return json.loads(self.connection.read_bytes())
            self.assertEqual(command, "native-engineering")
            return dict(ok=True, op="inspect", read_only=True, request_id=args[-1],
                        process_id=self.pid, creation_filetime=self.created, engine_family="McgsStu",
                        project_path=str(self.project), application_project_path=str(self.project))

        with patch.object(lifecycle.auto_route, "_ps", side_effect=discover), \
             patch.dict(lifecycle.auto_route._RECENT, clear=True):
            binding = engine._route(configured)
        self.assertEqual(binding.hmi_mode, "online_stu")
        self.assertIn("connection", binding.hmi_options)
        with patch.object(engine.hmi, "execute") as hot:
            engine._executor(binding, [self.add], {}, row, False)(dry_run=True)
            hot.assert_called_once()
            self.assertEqual(self.events, [])

        def commit(offline, target, commands, expected, backup, dry_run, xml_path, **options):
            self.assertEqual(target == self.project, dry_run)
            self.assertTrue(self.project.with_suffix(".ldb").exists())
            self.assertEqual(expected, self.original)
            self.assertEqual(target.with_suffix(".ldb").exists(), dry_run)
            self.assertEqual(commands, [])
            self.assertEqual(options["mixed"]["manual_updates"], [self.edit.item_id] if manual else [])
            self.assertEqual(options["mixed"]["updates"][0]["action"], "UPDATE_TYPE")
            submit = self.factory(offline, options["items"], {}, row, self.root, False)
            return submit(dry_run=dry_run, backup=backup)

        self.before[0][0] = replace(self.before[0][0], canonical_key=self.edit.canonical_key,
                                    symbolic_path=self.edit.symbolic_path, canonical_type="Bool")
        self.after = self.edited
        for manual in (False, True):
            with self.subTest(manual=manual):
                self.project.write_bytes(b"before")
                self.events.clear()
                self.problem = "consumer" if manual else "security"
                hits = ("Prog",) if manual else ()
                row["manual_item_ids"] = frozenset([self.edit.item_id] if manual else [])
                item = replace(self.edit, hmi_references=list(hits), blocked_by_references=manual,
                               execution_tier="require_confirm" if manual else "auto_apply")
                report = VariableReferenceReport("Old", 2, False, ("DB.Old",), hits, False, ("SecurityUser",))
                with patch.object(lifecycle.stu_inventory, "_references", return_value={"old": report}), \
                     patch("engine.adapters.hmi.mcgs_stu_batch._manifest", return_value={}), \
                     patch.object(lifecycle.McgsStuCleanupBridge, "_commit", side_effect=commit):
                    # Compatibility of the explicit lifecycle API only.
                    # Normal online edits are routed by the v2 hot executor.
                    submit = lifecycle.lifecycle_executor(binding, [item], {}, row, self.root, False)
                    submit(dry_run=True)
                    result = submit(dry_run=False, backup=create_backup(self.project, self.root / "snapshots"))
                self.assertEqual(result.channels, self.edited[0])
                self.assertTrue(result.receipt["native_compile_verified"])
                self.assertEqual(self.events.count(StuBridge.CLOSE), 1)
                self.assertEqual(self.events.count(StuBridge.OPEN), 1)

    def test_recycled_process_between_preflight_and_commit(self):
        run = self.executor()
        run()
        self.processes.return_value = {self.pid: self.created + 1}
        with self.assertRaisesRegex(ValueError, "进程"):
            run(dry_run=False, backup=create_backup(self.project, self.root / "snapshots"))
        self.assertNotIn(StuBridge.CLOSE, self.events)

    def test_failure_after_close_never_writes_without_release_and_clean_proof(self):
        for issue in ("child", "lock", "compacted", "uncertain"):
            self.events.clear()
            self.problem, self.open = issue, True
            self.project.with_suffix(".ldb").unlink(missing_ok=True)
            self.project.write_bytes(b"before")
            run = self.executor()
            run()
            with self.subTest(issue=issue), self.assertRaisesRegex(RuntimeError, "禁止重放"):
                run(dry_run=False, backup=create_backup(self.project, self.root / "snapshots"))
            self.assertNotIn("publish", self.events)
            # A trusted empty editor, even with a rejected preimage, must
            # get its project back. An uncertain close or live lock cannot.
            self.assertEqual(self.events.count(StuBridge.OPEN), int(issue in ("child", "compacted")))
            self.assertNotIn("compile", self.events)
            self.assertNotIn("project-save", self.events)
            self.assertEqual(self.events.count(StuBridge.CLOSE), 1)

    def test_open_wrong_identity_catalog_or_f4_prevents_save(self):
        for issue in ("wrong_pid", "wrong_path", "wrong_id", "F4"):
            self.events.clear()
            self.problem, self.open = issue, True
            self.project.write_bytes(b"before")
            run = self.executor()
            run()
            with self.subTest(issue=issue), self.assertRaisesRegex(RuntimeError, "禁止重放"):
                run(dry_run=False, backup=create_backup(self.project, self.root / "snapshots"))
            self.assertIn("publish", self.events)
            self.assertEqual(self.events.count(StuBridge.OPEN), 1)
            self.assertNotIn("project-save", self.events)

    def _physical_close(self, *, changed=None, side="keep", on_open=None):
        self.project.write_bytes(_image())
        self.original = self.row["snapshot_sha256"] = _sha(self.project)
        bak = Path(str(self.project) + ".bak")
        bak.write_bytes(self.project.read_bytes())
        user_bak = Path(str(self.project) + ".user.bak")
        user_bak.write_bytes(b"user-owned")
        closed = _image(compact=True, changed=changed)
        journal = self.root / "close-journal"
        journal.mkdir()

        def exchange(op, **kw):
            result = self.rpc(op, **kw)
            if op == StuBridge.CLOSE:
                result["state_after"]["project_sha256"] = None
                self.project.write_bytes(closed)
                if side == "removed":
                    bak.unlink()
                elif side == "rotated":
                    bak.write_bytes(closed)
                elif side == "foreign":
                    bak.write_bytes(b"unknown")
            if op == StuBridge.OPEN and on_open is not None:
                on_open()
            return result
        self.transport.side_effect = exchange
        session = lifecycle._session(self.binding, self.root)
        session.last_evidence = journal
        self.enterContext(patch.object(lifecycle, "_session", return_value=session))
        run = self.executor()
        run()
        return run, create_backup(self.project, self.root / "snapshots"), journal / "handoff.json"

    def test_compacted_jet_rebases_live_publish_but_keeps_ledger_and_user_bak(self):
        run, backup, log = self._physical_close(side="rotated")
        manifest = Path(backup["manifest_path"])
        original = manifest.read_bytes()
        receipt = run(dry_run=False, backup=backup).receipt
        self.assertEqual(receipt["closed_tables_checked"], len(_tables(_Jet(_image()))))
        self.assertTrue(receipt["closed_logically_equivalent"])
        self.assertNotEqual(receipt["closed_sha256"], self.original)
        self.assertTrue(json.loads(log.read_bytes())["write_attempted"])
        self.assertEqual(manifest.read_bytes(), original)
        self.assertEqual(_sha(backup["backup_path"]), self.original)
        self.assertEqual(Path(str(self.project) + ".user.bak").read_bytes(), b"user-owned")
        self.assertEqual(self.project.read_bytes(), b"after")
        self.assertEqual(self.events.count(StuBridge.OPEN), 1)

    def test_removed_sidecar_at_clean_close_is_pinned(self):
        run, backup, log = self._physical_close(side="removed")
        run(dry_run=False, backup=backup)
        self.assertIsNone(json.loads(log.read_bytes())["closed_bak_sha256"])
        self.assertEqual(_sha(backup["bak_path"]), self.original)

    def test_foreign_sidecar_aborts_and_recovers_without_overwriting(self):
        run, backup, log = self._physical_close(side="foreign")
        with self.assertRaisesRegex(RuntimeError, "原 Stu 会话重开"):
            run(dry_run=False, backup=backup)
        self.assertFalse(json.loads(log.read_bytes())["write_attempted"])
        self.assertEqual(Path(str(self.project) + ".bak").read_bytes(), b"unknown")
        self.assertTrue(self.open)

    def test_real_table_change_is_rejected_with_single_recovery_open(self):
        run, backup, log = self._physical_close(changed="WndDevice")
        with self.assertRaisesRegex(RuntimeError, "原 Stu 会话重开.*WndDevice"):
            run(dry_run=False, backup=backup)
        evidence = json.loads(log.read_bytes())
        self.assertFalse(evidence["write_attempted"])
        self.assertTrue(evidence["recovery_reopened"])
        self.assertEqual(self.events.count(StuBridge.OPEN), 1)
        self.assertEqual(self.project.read_bytes(), _image(compact=True, changed="WndDevice"))
        self.assertFalse({"publish", "compile", "project-save"} & set(self.events))
        with self.assertRaisesRegex(ValueError, "禁止重放"):
            run(dry_run=False, backup=backup)

    def test_failed_recovery_open_is_never_reissued(self):
        def timeout():
            raise TimeoutError("no open reply")
        run, backup, log = self._physical_close(changed="System", on_open=timeout)
        with self.assertRaisesRegex(RuntimeError, "恢复重开未确认"):
            run(dry_run=False, backup=backup)
        self.assertFalse(json.loads(log.read_bytes())["recovery_reopened"])
        self.assertEqual(self.events.count(StuBridge.OPEN), 1)

    def test_uncertain_live_replacement_does_not_reopen_or_replay(self):
        run, backup, log = self._physical_close()
        with patch("os.replace", side_effect=OSError("replace unknown")) as replace_file, \
                self.assertRaisesRegex(RuntimeError, "禁止重放"):
            run(dry_run=False, backup=backup)
        replace_file.assert_called_once()
        self.assertTrue(json.loads(log.read_bytes())["write_attempted"])
        self.assertNotIn(StuBridge.OPEN, self.events)

    def test_open_may_repack_but_must_preserve_all_fields(self):
        session = lifecycle._session(self.binding, self.root)
        self.project.write_bytes(_image(compact=True))
        session.close(_sha(self.project))

        def repack(op, **kw):
            result = self.rpc(op, **kw)
            if op == StuBridge.OPEN:
                self.project.write_bytes(_image())
            return result
        self.transport.side_effect = repack
        self.assertEqual(session.open(_sha(self.project)), _sha(self.project))
        self.assertEqual(session.open_proof["reopened_tables_checked"], len(_tables(_Jet(_image()))))
        with self.assertRaisesRegex(ValueError, "禁止重放"):
            session.open(_sha(self.project))

    def test_rollback_can_rebase_compacted_publication_without_resaving(self):
        backup = create_backup(self.project, self.root / "snapshots")
        self.project.write_bytes(_image())
        backup.update(execution_mode="online_stu", published_sha256=_sha(self.project))

        def repack(op, **kw):
            result = self.rpc(op, **kw)
            if op == StuBridge.CLOSE:
                self.project.write_bytes(_image(compact=True))
            return result
        self.transport.side_effect = repack
        restored = lifecycle.rollback_open(self.binding, backup)
        self.assertEqual(restored["rollback_verification"]["closed_tables_checked"], len(_tables(_Jet(_image()))))
        self.assertEqual(_sha(self.project), self.original)
        self.assertNotIn("project-save", self.events)

    def test_restore_exact_backup_and_reopen_without_resaving_image(self):
        record = create_backup(self.project, self.root / "snapshots")
        self.project.write_bytes(b"after")
        record.update(execution_mode="online_stu", published_sha256=_sha(self.project))
        receipt = lifecycle.rollback_open(self.binding, record)
        self.assertEqual(receipt["sha256"], self.original)
        self.assertEqual(_sha(self.project), self.original)
        self.assertTrue(receipt["rollback_verification"]["same_process_reopened"])
        self.assertEqual(self.events.count("compile"), 1)
        self.assertNotIn("project-save", self.events)

    def test_rollback_denies_dirty_and_unrelated_images(self):
        record = create_backup(self.project, self.root / "snapshots")
        self.project.write_bytes(b"after")
        record.update(execution_mode="online_stu", published_sha256=_sha(self.project))
        self.problem = "dirty"
        with self.assertRaises(ValueError):
            lifecycle.rollback_open(self.binding, record)
        self.problem = ""
        self.project.write_bytes(b"other changes")
        with self.assertRaisesRegex(ValueError, "SHA"):
            lifecycle.rollback_open(self.binding, record)
        self.assertNotIn(StuBridge.CLOSE, self.events)
        self.assertEqual(self.project.read_bytes(), b"other changes")
