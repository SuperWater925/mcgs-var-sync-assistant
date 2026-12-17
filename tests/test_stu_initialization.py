"""Stu G2 first import. Only in-memory receipts, no project, queue, or editor."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from engine.adapters.hmi import mcgs_stu as stu, mcgs_stu_bridge as real, stu_lifecycle as lifecycle
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem, HmiChannelSnapshot


class StuInitializationTests(TestCase):
    def setUp(self):
        # These names are selectors for mocks. No fixture file is ever opened.
        self.work = Path(__file__).resolve().parent / "not-on-disk"
        self.project = self.work / "blank.MCS"
        self.before, self.published, self.saved, self.cache = (c * 64 for c in "abcd")
        self.binding = BindingConfig(hmi_device="设备0",
            plc_cpu="G2_PLC_1", hmi_mode="online_stu", hmi_project_path=str(self.project),
            hmi_options=dict(connection=str(self.work / "connection.json"),
                             aglink_cache=str(self.work / "symbols.aglink"),
                             tia_tags_manifest=str(self.work / "manifest.json")))
        self.row = dict(snapshot_sha256=self.before, raw_root=str(self.work / "raw"), run_id="test",
                        context=dict(source_pin=dict(aglink_cache=self.cache)))
        self.backup = dict(source_sha256=self.before, manifest_path=str(self.work / "backup.json"))
        self.items = []
        self.channels = []
        self.allocations = []
        plan_rows = []
        for n in (1, 2):
            symbol = f"数据块_1.Static_{n}"
            alias, path = f"设备0_PLC_Blocks_数据块_1_Static_{n}", "PLC.Blocks." + symbol
            tag = CanonicalTagIR(canonical_key="tia::" + symbol, symbolic_path=symbol,
                                 symbol_parts=symbol.split("."), mcgs_kind=2, access="RW",
                                 container_kind="global_db", container_name="数据块_1",
                                 canonical_type="Int16", iec_type="INT", external_visible=True,
                                 external_accessible=True, external_writable=True)
            self.items.append(DiffItem(action=DiffAction.ADD, item_id=f"add{n}", execution_tier="auto_apply",
                                       symbolic_path=symbol, canonical_key=tag.canonical_key,
                                       hmi_var_name=alias, new_tag=tag))
            self.channels.append(HmiChannelSnapshot(canonical_key=tag.canonical_key, symbolic_path=symbol,
                                                    hmi_channel_path=path, hmi_var_name=alias, hmi_var_id=3 + n,
                                                    mcgs_kind=2, rw_dir=2, comment=""))
            self.allocations.append(dict(path=path, name=alias, id=3 + n, kind=2, access=2))
            plan_rows.append(dict(tag=path, var_name=alias, native_type=2, data_type=1, rw_dir=2,
                                  existing_channel=False, create_variable=True))
        # The native planner can select both symbols successfully but cannot
        # publish them because the device's persisted project key is empty.
        self.plan = dict(ok=True, op="device-s7plus-plan", engine_family="McgsStu", read_only=True,
                         status="planned", operation_phase="complete", apply_available=False,
                         apply_unavailable_reason="S7Plus live device has no verified project key.",
                         write_attempted=False, native_result_may_be_partial=False, saved=False,
                         tree_published=False, channels_added=0, variables_created=0, device="设备0",
                         root_aliases={"G2_PLC_1": "PLC"}, cache_sha256=self.cache, aglink_loaded=True,
                         aglink_status=0, channels_before_count=0, existing_channels_preserved=0,
                         selected_existing_bindings_preserved=0, selected_count=2, planned_channels_added=2,
                         planned_variables_created=2, channels=plan_rows, naming_conflicts=[], unsupported_types=[])
        self.initial = ([], {1: ("内部量", 2, "")}, [])
        self.after = (lifecycle._identities(self.channels),
                      {**self.initial[1], **{r.hmi_var_id: (r.hmi_var_name, 2, "") for r in self.channels}})
        self.events = []
        self.bridge = Mock(project=str(self.project), last_evidence=None)
        self.bridge.close.side_effect = lambda sha: self.events.append("close") or sha
        self.bridge.released.side_effect = lambda sha: self.events.append("released")
        self.preview_changes = {}
        self.commit_changes = {}
        self.enterContext(patch("subprocess.run", side_effect=AssertionError("no native subprocess")))
        self.enterContext(patch.object(lifecycle.auto_route, "_stu_processes",
                                       side_effect=AssertionError("no editor discovery")))
        self.enterContext(patch.object(lifecycle, "_session", return_value=self.bridge))
        self.enterContext(patch.object(lifecycle, "local_project_path", return_value=self.project))
        self.preimage = self.enterContext(patch.object(lifecycle, "_preimage", return_value=self.initial))
        self.check_backup = self.enterContext(patch.object(lifecycle, "_check_backup"))
        self.archive = self.enterContext(patch.object(lifecycle, "_archive", side_effect=self.readback))
        self.finish = self.enterContext(patch.object(lifecycle, "_finish", side_effect=self.reopen))
        self.executor = self.enterContext(patch.object(real, "execute_real", side_effect=self.offline))

    def factory(self):
        missing = stu.StuMissingProjectKey("设备尚未关联 PLC 工程键", deepcopy(self.plan))
        return lifecycle.initialization_executor(self.binding, self.items, self.row, self.work, missing)

    def offline(self, binding, items, *, dry_run, raw_root, expected_sha256, backup=None, run_id=None):
        self.assertEqual(binding.hmi_mode, "offline_mcs")
        self.assertEqual(binding.hmi_project_path, str(self.project))
        self.assertEqual(items, self.items)
        self.assertEqual(Path(raw_root), Path(self.row["raw_root"]))
        self.assertEqual(expected_sha256, self.before)
        self.events.append("preview" if dry_run else "publish")
        info = dict(initialized_symbol_store=True, preflight_passed=True, committed=not dry_run,
                    project_sha256=self.before if dry_run else self.published, aglink_sha256=self.cache,
                    proofs=dict.fromkeys(real.PROOFS, True), table_count=3, direction_policy="native",
                    allocations=deepcopy(self.allocations), native_compile_verified=False,
                    execution_mode="offline_mcs", dry_run=dry_run)
        upserts = []
        if dry_run:
            info.update(self.preview_changes)
        else:
            self.assertEqual(backup, self.backup)
            info.update(source_sha256=self.before, independent_readback=True,
                        zero_dangling_channels=True, supported_archives_roundtrip=True)
            info.update(self.commit_changes)
            upserts = [replace(item.new_tag, hmi_var_id=ch.hmi_var_id, hmi_var_name=ch.hmi_var_name,
                               hmi_channel_path=ch.hmi_channel_path, rw_dir=ch.rw_dir)
                       for item, ch in zip(items, self.channels, strict=True)]
        return real.RealExecution([] if dry_run else self.channels, upserts, [],
                                  [dict(item_id=i.item_id, accepted=True) for i in items], info)

    def readback(self, binding, sha, work):
        self.events.append("archive")
        self.assertEqual((binding.hmi_mode, sha), ("offline_mcs", self.published))
        return self.after

    def reopen(self, bridge, offline, work, sha, expected, *, save):
        self.events.append("finish")
        self.assertIs(bridge, self.bridge)
        self.assertEqual((offline.hmi_mode, sha, expected, save),
                         ("offline_mcs", self.published, (*self.after, self.initial[2]), True))
        return self.saved

    def assert_not_closed(self):
        self.bridge.close.assert_not_called()
        self.finish.assert_not_called()
        self.assertNotIn("publish", self.events)

    def test_read_only_preview_never_closes_or_claims_f4(self):
        result = self.factory()(dry_run=True)
        self.assertEqual(self.events, ["preview"])
        self.assertEqual(result.accepted_ids, {"add1", "add2"})
        self.assertFalse(result.receipt["native_compile_verified"])
        self.assertFalse(result.receipt["committed"])
        self.assert_not_closed()

    def test_not_a_generic_fallback_for_non_native_or_unrelated_requests(self):
        original = self.binding
        for options in (dict(hmi_mode="offline_mcs"), dict(plc_platform="inovance_ifa"),
                        dict(s7plus_direction_policy="tia")):
            self.binding = replace(original, **options)
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.factory()(dry_run=True)
        self.binding = original
        self.items[0] = replace(self.items[0], action=DiffAction.DELETE)
        with self.assertRaises(ValueError):
            self.factory()(dry_run=True)
        self.assert_not_closed()

    def test_existing_channel_or_nonempty_store_prevents_initialization(self):
        self.preimage.return_value = (self.after[0], self.after[1], [])
        with self.assertRaises(ValueError):
            self.factory()(dry_run=True)
        self.preimage.return_value = self.initial
        self.preview_changes["initialized_symbol_store"] = False
        with self.assertRaises(ValueError):
            self.factory()(dry_run=True)
        self.assert_not_closed()

    def test_reject_wrong_path_or_direction_between_plan_and_allocations(self):
        for key, value in (("path", "PLC.Blocks.数据块_1.Static_3"), ("access", 0),
                           ("name", "数据块_1_Static_1")):
            changed = deepcopy(self.allocations)
            changed[0][key] = value
            self.preview_changes["allocations"] = changed
            with self.subTest(field=key), self.assertRaises(ValueError):
                self.factory()(dry_run=True)
        self.assert_not_closed()

    def test_confirmation_requires_successful_preview_and_checked_backup(self):
        submit = self.factory()
        with self.assertRaises(ValueError):
            submit(dry_run=False, backup=self.backup)
        submit(dry_run=True)
        self.check_backup.side_effect = ValueError("backup changed")
        with self.assertRaises(ValueError):
            submit(dry_run=False, backup=self.backup)
        self.assert_not_closed()

    def test_changed_live_preimage_before_confirmation_cannot_close_editor(self):
        submit = self.factory()
        submit(dry_run=True)
        self.preimage.return_value = ([], {1: ("修改后的内部量", 2, "")}, [])
        with self.assertRaises(ValueError):
            submit(dry_run=False, backup=self.backup)
        self.assert_not_closed()

    def test_one_confirmed_publication_reopens_same_session_and_pins_saved_image(self):
        submit = self.factory()
        submit(dry_run=True)
        result = submit(dry_run=False, backup=self.backup)
        self.assertEqual(self.events, ["preview", "close", "released", "publish", "archive", "finish"])
        self.check_backup.assert_called_with(self.project, self.before, self.backup, online=True)
        self.assertEqual(result.receipt["project_sha256"], self.saved)
        self.assertTrue(result.receipt["native_compile_verified"])
        self.assertEqual(result.receipt["execution_mode"], "online_stu")
        self.assertEqual([t.hmi_var_id for t in result.upserts], [4, 5])
        self.assertEqual([t.hmi_var_name for t in result.upserts],
                         ["设备0_PLC_Blocks_数据块_1_Static_1", "设备0_PLC_Blocks_数据块_1_Static_2"])
        with self.assertRaisesRegex(ValueError, "禁止重放"):
            submit(dry_run=False, backup=self.backup)
        self.assertEqual(self.events.count("publish"), 1)

    def test_missing_independent_proof_cannot_reach_save(self):
        self.commit_changes["zero_dangling_channels"] = False
        submit = self.factory()
        submit(dry_run=True)
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            submit(dry_run=False, backup=self.backup)
        self.finish.assert_not_called()

    def test_unconfirmed_reopen_prevents_all_retries(self):
        self.finish.side_effect = TimeoutError("open pending")
        submit = self.factory()
        submit(dry_run=True)
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            submit(dry_run=False, backup=self.backup)
        for dry in (False, True):
            with self.assertRaisesRegex(ValueError, "禁止重放"):
                submit(dry_run=dry, backup=self.backup)
        self.assertEqual(self.events.count("publish"), 1)
        self.bridge.close.assert_called_once()
