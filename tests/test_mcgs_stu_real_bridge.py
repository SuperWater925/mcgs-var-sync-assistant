"""Offline transaction and online contract fixtures. No editor or engineering queue."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from engine import cli, server
from engine.adapters.hmi import mcgs_stu_bridge as real
from engine.adapters.hmi.mcgs_stu import StuBridge, StuMissingProjectKey, StuPlanConflict
from engine.core.orchestrator import Orchestrator, _require_stu_closed
from engine.core.registry_db import RegistryDB
from engine.core.rollback import create_backup
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem, HmiChannelSnapshot


class StuOnlineBridgeTests(unittest.TestCase):
    def setUp(self):
        # Fail closed even if a regression tries to use the physical runner.
        self.enterContext(patch("subprocess.run", side_effect=AssertionError("No external processes")))
        self.enterContext(patch("engine.adapters.hmi.mcgs_stu.mkdtemp",
                                side_effect=AssertionError("No real queue or files")))
        self.binding = BindingConfig(hmi_device="设备0",
            hmi_mode="online_stu", hmi_project_path=r"C:\Fixture\副本.MCS",
            hmi_options={"connection": r"C:\Fixture\connection.json", "aglink_cache": r"C:\Fixture\g2.aglink"})
        self.calls = Mock(side_effect=self.reply)
        self.bridge = StuBridge.from_binding(self.binding, runner=self.calls)
        self.tags = [dict(tag="PLC.DB.T", var_name="温度", rw_dir=2)]
        self.reference = dict(status=0, target_linker="Data.温度", first_reference_linker="")

    def native(self, op, **fields):
        return dict(ok=True, op=op, engine_family="McgsStu", project_path=self.binding.hmi_project_path,
                    application_project_path=self.binding.hmi_project_path, **fields)

    def reply(self, command, **options):
        if command == "compile":
            return self.native(command, native_compile_verified=True, errors=0)
        if command == "project-save":
            return self.native(command, status="project_saved", project_saved=True, device_module_saved=True,
                               data_module_saved=True, device_dirty_after=False, data_dirty_after=False,
                               root_dirty_after=False)
        if command == "device-catalog":
            channel = dict(vector_index=0, ch_index=0, tag_name="PLC.DB.T", var_name="温度", rw_dir=2,
                           data_type=8, var_type=2)
            target = dict(name=self.binding.hmi_device, is_tag_device=True, channel_count=1, channels=[channel],
                          ui_path="Siemens_S7plus_1200_1500_Tag.ui")
            return self.native(command, read_only=True, device_count=1, total_device_count=1, devices=[target])
        if command == "data-catalog":
            offset = options["spec"]["offset"]
            row = dict(index=offset, name=("温度", "时间")[offset], native_id=offset + 1, native_type=2)
            return self.native(command, read_only=True, data_count=2, data_module_dirty=0,
                               offset=offset, next_offset=1 if offset == 0 else None, records=[row])
        if command == "data-reference-read":
            return self.native("data-reference-inspect", read_only=True, before_reference=self.reference,
                               registered_incoming_edges=[], record=dict(name="温度", native_id=1, native_type=2))
        if command == "data-rename-referenced":
            return self.native(command, status="applied_and_saved", read_only=False, write_attempted=True,
                               before_reference=self.reference, registered_incoming_edges=[],
                               old_name="温度", new_name="炉温", record=dict(name="炉温", native_id=1, native_type=2),
                               after_reference=dict(self.reference, target_linker="Data.炉温"),
                               old_reference_after=self.reference, native_result_may_be_partial=False,
                               completed_count=1, complete_registered_graph_preserved=True,
                               data_module_saved=True, project_saved=True, root_save_verified=True,
                               unselected_native_records_verified=True, original_active_view_preserved=True)
        if command == "sync-plc-online sync":
            stages = {"04_device_s7plus_plan": dict(ok=True, status="planned", apply_available=True, channels=self.tags,
                                                    read_only=True, write_attempted=False)}
            if not options["dry_run"]:
                stages.update({
                    "05_device_s7plus_import": dict(ok=True, status="imported_unsaved", saved=False,
                                                   read_only=False, write_attempted=True,
                                                   bindings_verified=True, tree_published=True,
                                                   channels=self.tags, native_result_may_be_partial=False),
                    "06_compile": self.reply("compile"), "07_project_save": self.reply("project-save"),
                    "before_save_readback_verify": {"readback_ok": True}, "readback_verify": {"readback_ok": True},
                })
            return dict(ok=True, driver="siemens-s7plus", project=self.binding.hmi_project_path,
                        device=self.binding.hmi_device, dry_run=options["dry_run"], errors=[], stages=stages)
        self.fail(f"Unexpected command {command}")

    def test_legacy_injected_hooks_and_auto_default(self):
        fake = Mock(side_effect=[{"native_compile_verified": True, "errors": 0}, {"ok": True}])
        self.assertTrue(StuBridge(fake).check_and_save()["ok"])
        self.assertEqual([call.args[0] for call in fake.call_args_list], ["compile", "project-save"])
        with self.assertRaises(ValueError):
            StuBridge.from_binding(BindingConfig(), runner=fake)

    def test_command_vectors_and_actual_reference_command(self):
        for command, wire in (("data-reference-read", "data-reference-inspect"),
                              ("data-rename-referenced", "data-rename-referenced"),
                              ("data-catalog", "data-catalog"), ("device-catalog", "device-catalog"),
                              ("compile", "compile"), ("project-save", "project-save")):
            with self.subTest(command=command):
                argv = self.bridge.build_command(command, "work", spec=None if command == "compile" else {})
                self.assertIn("-NonInteractive", argv)
                pos = argv.index("native-engineering")
                self.assertEqual(argv[pos + 1:pos + 6],
                                 ["--family", "stu", "--connection", self.bridge.connection, wire])
                self.assertEqual(argv[argv.index("--project") + 1], self.binding.hmi_project_path)
                self.assertEqual("--spec" in argv, command != "compile")
        preview = self.bridge.build_command(StuBridge.SYNC, "work")
        self.assertIn("--dry-run", preview)
        self.assertIn("--tags-file", preview)
        self.assertIn("--aglink-cache", preview)
        self.assertIn("--s7plus-direction-policy", preview)
        self.binding.s7plus_direction_policy = "tia"
        actual = StuBridge.from_binding(self.binding, runner=self.calls).build_command(
            StuBridge.SYNC, "work", dry_run=False)
        for forbidden in ("--no-compile", "--import-all", "--dry-run", "--s7plus-direction-policy"):
            self.assertNotIn(forbidden, actual)

    def test_complete_catalogs_and_offsets(self):
        devices, data = self.bridge.catalogs()
        self.assertEqual(devices["devices"][0]["channels"][0]["var_name"], "温度")
        self.assertEqual([row["native_id"] for row in data["records"]], [1, 2])
        self.assertEqual([call.kwargs["spec"]["offset"] for call in self.calls.call_args_list[1:]], [0, 1])

    def test_catalog_gaps_wrong_driver_and_stalled_cursor(self):
        devices = self.reply("device-catalog")
        devices["devices"][0]["ui_path"] = "another.ui"
        data = self.reply("data-catalog", spec={"offset": 0})
        for method, receipt in [("device_catalog", devices), ("data_catalog", dict(data, next_offset=0)),
                                ("data_catalog", dict(data, next_offset=None))]:
            with self.subTest(method=method), self.assertRaises(ValueError if method == "device_catalog" else RuntimeError):
                bridge = StuBridge.from_binding(self.binding, runner=Mock(return_value=receipt))
                getattr(bridge, method)()

    def test_unknown_or_failing_compile_never_saves(self):
        for fields in (dict(errors=False), dict(errors=0.0), dict(errors=1), dict(errors=None),
                       dict(native_compile_verified=False), dict(native_compile_verified=1),
                       dict(project_path="other.MCS"), dict(ok=False), dict(native_result_may_be_partial=True)):
            with self.subTest(fields=fields):
                runner = Mock(return_value=dict(self.reply("compile"), **fields))
                with self.assertRaises(RuntimeError):
                    StuBridge.from_binding(self.binding, runner=runner).check_and_save()
                runner.assert_called_once_with("compile")

    def test_explicit_save_is_gated_and_verified(self):
        self.assertTrue(self.bridge.project_save()["project_saved"])
        self.assertEqual([call.args[0] for call in self.calls.call_args_list], ["compile", "project-save"])
        failed = dict(self.reply("project-save"), root_dirty_after=True)
        runner = Mock(side_effect=[self.reply("compile"), failed])
        with self.assertRaises(RuntimeError):
            StuBridge.from_binding(self.binding, runner=runner).check_and_save()
        self.assertEqual(runner.call_count, 2)

    def test_timeout_is_not_replayed(self):
        self.calls.side_effect = subprocess.TimeoutExpired("compile", 1)
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.bridge.check_and_save()
        self.calls.assert_called_once_with("compile")

    def test_rename_uses_exact_reference_and_no_second_save(self):
        result = self.bridge.cascade_rename(var_id=1, old_name="温度", native_type=2, name="炉温",
                                            expected_reference=self.reference)
        self.assertEqual(result["record"]["native_id"], 1)
        self.assertEqual([call.args[0] for call in self.calls.call_args_list],
                         ["data-reference-read", "compile", "data-rename-referenced", "compile"])
        self.assertEqual(self.calls.call_args_list[2].kwargs["spec"],
                         dict(name="温度", native_id=1, native_type=2, after="炉温", expected_reference=self.reference))

    def test_changed_reference_blocks_rename(self):
        with self.assertRaises(RuntimeError):
            self.bridge.cascade_rename(var_id=1, old_name="温度", native_type=2, name="炉温",
                                       expected_reference=dict(self.reference, status=1))
        self.calls.assert_called_once_with("data-reference-read", spec=dict(name="温度", native_id=1, native_type=2))

    def test_sync_dry_run_and_commit_do_not_repeat_save(self):
        for dry in (True, False):
            with self.subTest(dry=dry):
                self.calls.reset_mock()
                report = self.bridge.online(tags=self.tags, dry_run=dry)
                self.assertEqual("07_project_save" in report["stages"], not dry)
                self.calls.assert_called_once_with(StuBridge.SYNC, driver="siemens-s7plus", tags=self.tags, dry_run=dry)

    def test_sync_requires_compile_save_and_readback(self):
        for stage, fields in (("06_compile", dict(errors=False)), ("07_project_save", dict(data_dirty_after=True)),
                              ("before_save_readback_verify", dict(readback_ok=False)),
                              ("readback_verify", dict(readback_ok=False))):
            with self.subTest(stage=stage):
                report = self.reply(StuBridge.SYNC, dry_run=False)
                report["stages"][stage].update(fields)
                runner = Mock(return_value=report)
                with self.assertRaises(RuntimeError):
                    StuBridge.from_binding(self.binding, runner=runner).online(tags=self.tags, dry_run=False)
                self.assertEqual(runner.call_count, 1)

    def test_rejects_unsafe_or_ambiguous_selection_before_dispatch(self):
        for options in (dict(tags=[]), dict(tags=self.tags, driver="other"), dict(tags=self.tags * 2),
                        dict(tags=[dict(tag="T", rw_dir=True)]), dict(tags=self.tags, dry_run=0)):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.bridge.online(**options)
        self.calls.assert_not_called()


    def test_unattested_selection_and_incomplete_import_are_rejected(self):
        for stage, key in [("04_device_s7plus_plan", "channels"),
                           ("05_device_s7plus_import", "saved"),
                           ("05_device_s7plus_import", "native_result_may_be_partial")]:
            with self.subTest(key=key):
                report = self.reply(StuBridge.SYNC, dry_run=False)
                del report["stages"][stage][key]
                runner = Mock(return_value=report)
                with self.assertRaises(RuntimeError):
                    StuBridge.from_binding(self.binding, runner=runner).online(tags=self.tags, dry_run=False)
                self.assertEqual(runner.call_count, 1)


class StuPlanningTests(unittest.TestCase):
    """Synthetic editor receipts only. The only real worker maps manifest strings."""
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.target = self.root / "blank.MCS"
        self.target.write_bytes(b"fixture")
        self.cache = self.root / "symbols.aglink"
        self.cache.write_bytes(b"fixture cache")
        self.connection = self.root / "connection.json"
        self.connection.write_text("{}")
        self.symbols = ["数据块_1.Static_1", "数据块_1.Static_2"]
        self.paths = {s: "G2_PLC_1.Blocks." + s for s in self.symbols}
        self.binding = BindingConfig(hmi_device="设备0",
            hmi_mode="online_stu", hmi_project_path=str(self.target), plc_cpu="G2_PLC_1",
            hmi_options=dict(connection=str(self.connection), aglink_cache=str(self.cache), native_paths=self.paths,
                             saved_root_alias="PLC"))
        self.tags = [dict(tag="PLC.Blocks." + s, var_name="设备0_PLC_Blocks_" + s.replace(".", "_"), rw_dir=2) for s in self.symbols]

    def test_unique_live_root_wins_and_only_first_component_changes(self):
        rows = [HmiChannelSnapshot(hmi_channel_path="Line2.Tags.表.X")]
        selected = [dict(tag='G2_PLC_1.Blocks."G2_PLC_1.组".G2_PLC_1.X'), dict(tag="PLC.Tags.表.Y")]
        self.assertEqual(real._selector_root("G2_PLC_1", rows, selected), {"G2_PLC_1": "Line2"})
        self.assertEqual(selected, [dict(tag='Line2.Blocks."G2_PLC_1.组".G2_PLC_1.X'), dict(tag="Line2.Tags.表.Y")])
        with self.assertRaisesRegex(ValueError, "歧义"):
            real._selector_root("G2_PLC_1", rows + [replace(rows[0], hmi_channel_path="Other.Tags.表.X")], [])
        selected = [dict(tag="CPU-10.Blocks.X.Y")]
        self.assertEqual(real._selector_root("G2_PLC_1", [], selected), {"G2_PLC_1": "CPU-10"})
        with self.assertRaisesRegex(ValueError, "CPU"):
            real._selector_root("G2_PLC_1", [], [dict(tag="CPU-10.X.Y")])

    def _execute(self, bridge, dry_run=True, *, retiring=()):
        manifest = dict(schema="mcgs-plc-tags/v1", driver_family="siemens-s7plus",
                        provenance=dict(aglink_cache_sha256=real._sha(self.cache)),
                        tags=[dict(plc_tag=s, symbol_parts=s.split("."), container_kind="global_db")
                              for s in self.symbols])
        items = [DiffItem(canonical_key="tia::" + s, symbolic_path=s, hmi_var_name="设备0_PLC_Blocks_" + s.replace(".", "_"),
                          new_tag=CanonicalTagIR(canonical_key="tia::" + s, symbolic_path=s,
                                                 access="RW", mcgs_kind=1, container_kind="global_db",
                                                 external_accessible=True, external_writable=True))
                 for s in self.symbols]
        with patch.object(StuBridge, "from_binding", return_value=bridge), \
                patch.object(real, "_manifest", return_value=manifest), patch.object(real, "_verify_stu_project"):
            return real._execute_online(self.binding, self.target, real._sha(self.target), self.root, items,
                                        dry_run, None if dry_run else create_backup(self.target, self.root / "backups"),
                                        retiring_channels=retiring)

    def test_mixed_preview_only_defers_confirmed_retiring_leaf(self):
        from unittest.mock import Mock
        bridge = Mock(cache=str(self.cache))
        path = "PLC.Blocks.数据块_1.Old"
        channel = dict(tag_name=path, var_name="已撤销", rw_dir=2)
        bridge.catalogs.return_value = (
            dict(devices=[dict(name=self.binding.hmi_device, channel_count=1, channels=[channel])]),
            dict(records=[dict(name="已撤销", native_id=17, native_type=1)]))
        conflict = real.StuPlanConflict("预检冲突")
        issue = dict(reason="new_tree_would_orphan_channel", tag=path, var_name="已撤销")
        conflict.plan = dict(status="plan_conflicts", naming_conflicts=[issue], unsupported_types=[],
            write_attempted=False, aglink_loaded=True, channels_before_count=1, selected_count=2,
            read_only=True, saved=False, tree_published=False, native_result_may_be_partial=False,
            operation_phase="build_channel_plan", apply_available=False, replacement_apply_available=True,
            publish_disposition="prepared", publish_detached_released=True,
            persisted_project_key="G2_PLC_1", live_project_key="G2_PLC_1", selected_project_keys=["G2_PLC_1"],
            root_aliases={"G2_PLC_1": "PLC"}, cache_sha256=real._sha(self.cache),
            planned_channels_added=2, planned_variables_created=2,
            channels=[dict(t, native_type=1, project_key="G2_PLC_1", existing_channel=False, create_variable=True)
                      for t in self.tags])
        bridge.online.side_effect = conflict
        retiring = [(path, "已撤销", 17, 1, 2)]
        with patch("engine.adapters.hmi.s7_cache.match_catalog", return_value=dict(zip((r["tag"] for r in self.tags), self.symbols))):
            self.assertTrue(self._execute(bridge, retiring=retiring)[2]["requires_replan"])
            with patch.dict(conflict.plan, persisted_project_key=None), self.assertRaisesRegex(ValueError, "工程键"):
                self._execute(bridge, retiring=retiring)
            for wrong in ([], [(path, "已撤销", 18, 1, 2)]):
                with self.assertRaises(real.StuPlanConflict):
                    self._execute(bridge, retiring=wrong)
            issue["reason"] = "tag_not_found"
            with self.assertRaises(real.StuPlanConflict):
                self._execute(bridge, retiring=retiring)

    @unittest.skipUnless((real._skill_root() / "scripts/native/mcs_device_s7plus.py").is_file(), "需只读符号编解码器")
    def test_blank_device_preview_and_commit_use_plc_and_map_back_to_exact_symbols(self):
        bridge = Mock(cache=self.cache, last_evidence=None)
        device = dict(name=self.binding.hmi_device, channel_count=0, channels=[])
        records = []
        bridge.catalogs.return_value = dict(devices=[device]), dict(records=records)

        def sync(*, tags, dry_run):
            self.assertEqual(tags, self.tags)
            if not dry_run:
                self.target.write_bytes(b"fixture after")
                for i, row in enumerate(tags):
                    device["channels"].append(dict(tag_name=row["tag"], var_name=row["var_name"], rw_dir=2))
                    records.append(dict(name=row["var_name"], native_id=i + 1, native_type=1))
                device["channel_count"] = len(tags)
            plan = dict(cache_sha256=real._sha(self.cache), root_aliases={"G2_PLC_1": "PLC"},
                        live_project_key="G2_PLC_1", apply_available=True, channels_before_count=0,
                        planned_channels_added=2, planned_variables_created=2, selected_count=2,
                        channels=[dict(t, native_type=1, existing_channel=False, create_variable=True) for t in tags])
            return dict(stages={"04_device_s7plus_plan": plan},
                        verified_variable_ids={r["name"]: r["native_id"] for r in records})

        bridge.online.side_effect = sync
        self.assertFalse(self._execute(bridge)[2]["committed"])
        # A live Stu editor rotates the previous .bak during the second
        # catalog read, between the independent backup and the import.
        side = Path(str(self.target) + ".bak")
        side.write_bytes(b"previous generation")
        def rotate():
            if not records:
                side.write_bytes(self.target.read_bytes())
            return dict(devices=[device]), dict(records=records)
        bridge.catalogs.side_effect = rotate
        rows, upserts, _ = self._execute(bridge, dry_run=False)
        self.assertEqual(side.read_bytes(), b"fixture")
        saved, = (self.root / "backups").glob("*/original.MCS.bak")
        self.assertEqual(saved.read_bytes(), b"previous generation")
        self.assertEqual([r.symbolic_path for r in rows], self.symbols)
        self.assertEqual([t.canonical_key for t in upserts], ["tia::" + s for s in self.symbols])
        self.assertEqual([t.hmi_channel_path for t in upserts], [tag["tag"] for tag in self.tags])
        self.assertEqual(bridge.online.call_count, 2)

    def test_missing_mismatched_or_ambiguous_root_receipt_rejects_preview(self):
        bridge = Mock(cache=self.cache, last_evidence=None)
        for aliases in (None, {"G2_PLC_1": "wrong"}, {"G2_PLC_1": "PLC", "other": "PLC"}):
            plan = dict(cache_sha256=real._sha(self.cache), root_aliases=aliases)
            bridge.online.return_value = dict(stages={"04_device_s7plus_plan": plan})
            with self.subTest(aliases=aliases), patch.object(real, "_online_catalog", return_value=([], set())), \
                    self.assertRaisesRegex(ValueError, "根别名"):
                self._execute(bridge)
            bridge.online.assert_called_with(tags=self.tags, dry_run=True)

    def _failed_sync(self, case, dry_run):
        self.connection.write_text("{}")
        bridge = StuBridge.from_binding(self.binding, work_dir=self.root)
        bridge._catalog_ready = True

        def run(argv, *, cwd, **kwargs):
            stages = {}
            for key, op in (("01_capabilities", "capabilities"), ("02_device_catalog_before", "device-catalog"),
                            ("03_data_catalog_before_000000", "data-catalog"),
                            ("04_device_s7plus_plan", "device-s7plus-plan")):
                row = dict(ok=True, op=op, engine_family="McgsStu", project_path=str(self.target),
                           application_project_path=str(self.target), read_only=True, process_id=1,
                           thread_id=2, creation_filetime=3, engine_sha256="a"*64,
                           engineering_delivery_scope_sha256="b"*64)
                if key.startswith("04"):
                    row.update(status="plan_conflicts", operation_phase="build_channel_plan",
                               device=self.binding.hmi_device, write_attempted=False, saved=False,
                               naming_conflicts=[dict(tag=path, reason="tag_not_found") for path in self.paths.values()])
                    if case == "unsupported":
                        row.update(naming_conflicts=[], unsupported_types=[dict(tag="PLC.Tags.表.X", reason="TIME")])
                    elif case == "errors":
                        row.update(naming_conflicts=[])
                    elif case == "empty":
                        row.update(status="no_selected_channels", naming_conflicts=[])
                    elif case == "absent":
                        del row["write_attempted"]
                    elif case == "session":
                        row["thread_id"] += 1
                    elif case == "connection":
                        self.connection.write_text('{"changed":true}')
                    elif case in ("write_attempted", "saved", "native_result_may_be_partial", "native_outcome_unknown"):
                        row[case] = True
                elif case == "catalog" and key.startswith("02"):
                    row["write_attempted"] = True
                path = cwd / (key + ".json")
                path.write_text(json.dumps(row))
                stages[key] = dict(ok=True, receipt=str(path), status=row.get("status"),
                                   operation_phase=row.get("operation_phase"))
            if case == "orphan_import":
                (cwd / "05_device_s7plus_import.json").write_text("{}")
            if case == "save":
                stages["07_project_save"] = {"ok": False}
            if case == "wrong_path":
                stages["04_device_s7plus_plan"]["receipt"] = str(self.root / "wrong.json")
            report = dict(ok=False, project=str(self.target), driver=bridge.DRIVER, device=bridge.device,
                          dry_run=dry_run, stages=stages, errors=["标签名非法\n请核对"])
            text = json.dumps(report)
            (cwd / "online_sync_report.json").write_text(text)
            return subprocess.CompletedProcess(argv, 1, text if case != "stdout" else "{}", "")

        self.bridge = bridge
        with patch("subprocess.run", side_effect=run) as self.process:
            bridge.online(tags=[dict(t, tag=self.paths[s]) for t, s in zip(self.tags, self.symbols)], dry_run=dry_run)

    def test_native_plan_conflict_reports_tags_reason_without_replay_warning(self):
        for dry in (True, False):
            for case, message in (("conflict", "Static_1.*找不到标签.*tag_not_found.*Static_2"),
                                  ("unsupported", "不支持的通道类型.*TIME"), ("errors", "标签名非法.*请核对"),
                                  ("empty", "没有符合条件的 S7Plus 通道")):
                with self.subTest(case=case, dry_run=dry), self.assertRaisesRegex(StuPlanConflict, message) as err:
                    self._failed_sync(case, dry)
                self.assertIn("未写入工程", str(err.exception))
                self.assertNotRegex(str(err.exception), r"禁止重放|[\r\n]")
                self.assertFalse(self.bridge._uncertain)
                self.process.assert_called_once()

    def test_unclear_receipts_or_changed_connection_remain_non_replayable(self):
        for case in ("absent", "session", "connection", "write_attempted", "catalog", "saved",
                     "native_result_may_be_partial", "native_outcome_unknown", "save", "orphan_import",
                     "wrong_path", "stdout"):
            with self.subTest(case=case), self.assertRaisesRegex(RuntimeError, "禁止重放"):
                self._failed_sync(case, True)
            self.assertTrue(self.bridge._uncertain)
            with self.assertRaisesRegex(RuntimeError, "禁止重放"):
                self.bridge.online(tags=self.tags, dry_run=True)
            self.process.assert_called_once()


class StuOfflineBridgeTests(unittest.TestCase):
    """Use private byte fixtures. Skip editor discovery and vendor decoding."""

    def setUp(self):
        self.enterContext(patch("subprocess.run", side_effect=AssertionError("No external processes")))
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.target = self.root / "isolated.MCS"
        self.target.write_bytes(b"controlled before")
        self.bak = self.target.with_name(self.target.name + ".bak")
        self.bak.write_bytes(b"independent sidecar")
        self.sha = real._sha(self.target)
        self.db = RegistryDB(self.root / "state.sqlite3")
        self.addCleanup(self.db.close)
        self.engine = Orchestrator(self.db)
        self.addCleanup(self.engine.close)
        self.enterContext(patch.object(self.engine, "_verify", side_effect=lambda binding, sha=None: binding))
        self.enterContext(patch.object(self.engine, "_prepare_source", side_effect=lambda binding, raw, **kw: binding))

        def route(binding):
            if binding.hmi_mode == "online_stu":
                return replace(binding, hmi_options=dict(binding.hmi_options,
                                                       connection=str(self.root / "mock-connection.json")))
            return binding
        self.enterContext(patch.object(self.engine, "_route", side_effect=route))
        self.binding = self.engine.save_binding(BindingConfig(hmi_device="设备0",
            binding_id="test", name="fixture", plc_project_path=str(self.root / "test.ap21"),
            plc_cpu="PLC1", hmi_mode="offline_mcs", hmi_project_path=str(self.target),
            hmi_options={"device_row": "7", "cache_receipt": str(self.root / "private.json")}))
        self.bid = self.binding.binding_id
        self.tag = CanonicalTagIR(canonical_key="tia::T", symbolic_path="T", container_kind="plc_tag_table",
                                  container_name="表", symbol_parts=["T"], mcgs_kind=1, iec_type="BOOL",
                                  canonical_type="Bool", access="RW", external_accessible=True,
                                  external_visible=True, external_writable=True)
        self.item = DiffItem(canonical_key=self.tag.canonical_key, symbolic_path="T",
                             hmi_var_name="设备0_PLC1_Tags_表_T", new_tag=self.tag)
        self.native = "PLC1.Tags.表.T"
        self.channel = HmiChannelSnapshot(canonical_key="tia::T", symbolic_path="T",
                                          hmi_channel_path=self.native, hmi_var_id=42, hmi_var_name="设备0_PLC1_Tags_表_T",
                                          mcgs_kind=1, rw_dir=2, references=None)
        self.delta = [dict(table="WndDevice", key="7", field="lbObjects", action="field_changed"),
                      dict(table="System", key="ObjData", field="lbContext", action="field_changed")]

    def scan(self):
        plc = Mock(last_receipt={"raw_root": str(self.root)})
        plc.collect.return_value = [self.tag]
        with patch.object(self.engine, "_plc", return_value=plc), patch.object(
                real, "read_offline", return_value=([], {})):
            return self.engine.scan(self.bid, raw_root=self.root)["run_id"]

    def staged(self, binding, target, sha, work, raw_root, items, dry_run):
        self.assertEqual(target, self.target)
        self.assertEqual(sha, self.sha)
        self.assertEqual([item.symbolic_path for item in items], ["T"])
        candidate = work / "candidate.MCS"
        if not dry_run:
            # Verify that backup creation precedes any committed patch.
            backups = self.db.list_backups(self.bid)
            self.assertEqual(len(backups), 1)
            self.assertEqual(real._sha(backups[0]["backup_path"]), self.sha)
            self.assertEqual(real._sha(backups[0]["bak_path"]), real._sha(self.bak))
            candidate.write_bytes(b"controlled after")
        info = dict(direction_policy=binding.s7plus_direction_policy, preflight_passed=True, retired_channels=[],
                    committed=not dry_run, table_count=11, proofs=dict.fromkeys(real.PROOFS, True),
                    allocations=[dict(path=self.native, name="设备0_PLC1_Tags_表_T", id=42, kind=1, access=2)],
                    source_sha256=sha, independent_readback=not dry_run, changes=list(self.delta),
                    supported_archives_roundtrip=True, project_sha256=sha if dry_run else real._sha(candidate),
                    execution_mode="offline_mcs", native_compile_verified=False, simulated=False)
        return ([] if dry_run else [self.channel]), info

    def commit(self):
        run = self.scan()
        with patch.object(real, "_offline", side_effect=self.staged):
            return self.engine.apply(self.bid, run)

    def test_explicit_cli_and_ledger_default(self):
        parser = cli.parser()
        args = parser.parse_args(["binding-add", "--binding-id", "new", "--name", "offline",
                                  "--hmi-project", str(self.target), "--plc-project", "p.ap21",
                                  "--hmi-mode", "offline_mcs", "--hmi-options", '{"device_row":7}'])
        cli.execute(args, self.engine)
        reloaded = self.db.get_binding("new")
        self.assertEqual((reloaded.hmi_mode, reloaded.hmi_options), ("offline_mcs", {"device_row": 7}))
        self.assertTrue(self.engine.hmi.capabilities_for(reloaded).offline_transaction)
        legacy = BindingConfig.from_dict({"name": "legacy", "hmi_project_path": str(self.target)})
        self.assertEqual(legacy.hmi_mode, "auto")
        self.assertEqual(self.engine.hmi.path(legacy), self.target)
        newer = BindingConfig(hmi_device="设备0", hmi_mode="future_access")
        self.assertEqual(BindingConfig.from_dict(newer.to_dict()).hmi_mode, "future_access")
        caps = self.engine.hmi.capabilities_for(newer)
        self.assertFalse(caps.add or caps.update or caps.delete or caps.offline_transaction)
        with self.assertRaises(ValueError):
            BindingConfig(hmi_device="设备0", hmi_mode=" ")
        self.assertFalse(hasattr(self.engine.hmi, "store"))
        self.assertEqual(real._sha(self.target), self.sha)

    def test_desktop_can_scan_binding_without_manual_authorization_but_cannot_inject_paths(self):
        path = "/api/bindings/test/scan"
        listing = server.dispatch(self.engine, "GET", "/api/bindings", {})["bindings"][0]
        self.assertNotIn("cache_receipt", listing.get("hmi_options", {}))
        with patch.object(self.engine, "scan", return_value={"run_id": "fixture"}) as scan:
            self.assertEqual(server.dispatch(self.engine, "POST", path, {})["run_id"], "fixture")
            scan.assert_called_once_with(self.bid)
            for key in ("hmi_project_path", "plc_project_path", "hmi_options", "collector_path"):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    server.dispatch(self.engine, "POST", path, {key: "elsewhere"})
            self.assertEqual(scan.call_count, 1)
        self.assertEqual(real._sha(self.target), self.sha)

    def test_offline_read_copies_input_and_checks_receipt(self):
        tables = 0

        def worker(work, req):
            self.assertNotEqual(Path(req["project"]), self.target)
            self.assertEqual(real._sha(req["project"]), self.sha)
            self.assertFalse(req["selected"])
            row = self.channel.to_dict()
            del row["canonical_key"]
            return dict(receipt=dict(device_name="设备0", device_row="7", table_count=tables, roundtrip_equal=True,
                                     project_sha256=self.sha, channel_count=1), channels=[row])

        with patch.object(real, "_worker", side_effect=worker):
            for tables in (2, 11, 17):
                with self.subTest(tables=tables):
                    self.assertEqual(self.engine.hmi.snapshot(self.binding), [self.channel])
            for tables in (0, None, True):
                with self.subTest(tables=tables), self.assertRaises(ValueError):
                    self.engine.hmi.snapshot(self.binding)

    def test_offline_transaction_and_exact_rollback(self):
        result = self.commit()
        self.assertEqual(result["applied_count"], 1)
        self.assertFalse(result.get("simulated") or result["native_compile_verified"])
        self.assertTrue(result["real_write_supported"])
        self.assertEqual(result["execution_mode"], "offline_mcs")
        self.assertEqual(self.target.read_bytes(), b"controlled after")
        self.assertEqual(self.db.list_mappings(self.bid)[0].hmi_var_id, 42)
        restored = self.engine.rollback(self.bid, result["backup_id"])
        self.assertEqual(restored["sha256"], self.sha)
        self.assertEqual(real._sha(self.target), self.sha)
        self.assertEqual(self.bak.read_bytes(), b"independent sidecar")
        self.assertFalse(self.db.list_mappings(self.bid))

    def test_offline_dry_run_is_non_mutating(self):
        run = self.scan()
        with patch.object(real, "_offline", side_effect=self.staged):
            result = self.engine.apply(self.bid, run, dry_run=True)
        self.assertEqual(result["applied_count"], 1)
        self.assertFalse(result["receipt"]["committed"])
        self.assertFalse(self.db.list_mappings(self.bid) or self.db.list_backups(self.bid))
        self.assertEqual(real._sha(self.target), self.sha)

    def test_unverified_or_stale_backup_rejected_before_staging(self):
        backup = create_backup(self.target, self.root / "snapshots")
        Path(backup["bak_path"]).write_bytes(b"forged")
        for record in (None, backup):
            with patch.object(real, "_offline") as worker, self.assertRaises(ValueError):
                self.engine.hmi.execute(self.binding, [self.item], raw_root=self.root, dry_run=False,
                                        expected_sha256=self.sha, backup=record)
            worker.assert_not_called()
        self.assertEqual(real._sha(self.target), self.sha)

    def test_unverified_proofs_delta_or_binding_never_publish(self):
        run = self.scan()
        for field, value in (("proofs", {"before_roundtrip_exact": True}), ("table_count", 0), ("table_count", True),
                             ("supported_archives_roundtrip", False), ("independent_readback", False),
                             ("changes", self.delta[:1]), ("project_sha256", "f" * 64),
                             ("allocations", [dict(path=self.native, name="设备0_PLC1_Tags_表_T", id=99, kind=1, access=2)])):
            def altered(*args):
                rows, info = self.staged(*args)
                if info["committed"]:
                    info[field] = value
                return rows, info
            with self.subTest(field=field), patch.object(real, "_offline", side_effect=altered):
                with self.assertRaises(ValueError):
                    self.engine.apply(self.bid, run)
                self.assertEqual(real._sha(self.target), self.sha)
                self.assertFalse(self.db.list_mappings(self.bid) or self.db.list_backups(self.bid))

    def test_ledger_failure_compensates_offline_replacement(self):
        run = self.scan()
        with patch.object(real, "_offline", side_effect=self.staged), patch.object(
                self.db, "record_apply", side_effect=RuntimeError("ledger unavailable")):
            with self.assertRaisesRegex(RuntimeError, "ledger unavailable"):
                self.engine.apply(self.bid, run)
        self.assertEqual(real._sha(self.target), self.sha)
        self.assertFalse(self.db.list_mappings(self.bid))

    def test_changed_project_or_sidecar_not_overwritten(self):
        result = self.commit()
        self.bak.write_bytes(b"new sidecar")
        with self.assertRaises(ValueError):
            self.engine.rollback(self.bid, result["backup_id"])
        self.bak.write_bytes(b"independent sidecar")
        self.target.write_bytes(b"third-party edit")
        with self.assertRaises(ValueError):
            self.engine.rollback(self.bid, result["backup_id"])
        self.assertEqual(self.target.read_bytes(), b"third-party edit")
        self.assertEqual(len(self.db.list_mappings(self.bid)), 1)

    def test_drift_and_deletion_never_dispatch(self):
        items = [replace(self.item, action=act) for act in (DiffAction.DELETE, DiffAction.CONFLICT_HMI_DRIFT)]
        with patch.object(real, "_offline") as worker:
            result = self.engine.hmi.execute(self.binding, items, raw_root=self.root, expected_sha256=self.sha)
        self.assertFalse(result.accepted_ids)
        worker.assert_not_called()

    def test_stale_add_names_never_reach_native_execution(self):
        with patch.object(real, "_execute_offline") as offline, patch.object(real, "_execute_online") as online:
            for mode in ("offline_mcs", "online_stu"):
                binding = replace(self.binding, hmi_mode=mode, hmi_options={"naming_rules": {}})
                for bad in (replace(self.item, hmi_var_name="设备0_T"),
                            replace(self.item, hmi_var_name="PLC_Tags_表_T"),
                            replace(self.item, hmi_var_name="T_1234567890"),
                            replace(self.item, alias_locked=True, hmi_var_name="手动锁定"),
                            replace(self.item, cleanup_mode="name_conflict")):
                    with self.subTest(mode=mode, name=bad.hmi_var_name), self.assertRaises(ValueError):
                        real.execute_real(binding, [bad], dry_run=True, raw_root=self.root,
                                          expected_sha256=self.sha)
            offline.assert_not_called()
            online.assert_not_called()

    def test_reviewed_names_preserve_raw_plc_validation(self):
        capture = dict(cpu_name=self.binding.plc_cpu, project={"path": self.binding.plc_project_path},
                       capture={})
        (self.root / "collector_receipt.json").write_text(json.dumps(capture), encoding="utf-8")
        rules = {"steps": [dict(kind="prefix", pattern="T", replacement="现场温度")]}
        binding = replace(self.binding, hmi_options={"naming_rules": rules})
        with (patch.object(real, "_validate"), patch.object(real, "_skill", return_value=(Mock(), Mock())),
              patch("engine.adapters.hmi.s7_cache.scan_manifest", return_value={}),
              patch.object(real, "SimaticML") as reader):
            reader.return_value.read.return_value = ([self.tag],)
            for locked, name in ((True, "手工温度"), (False, "现场温度")):
                tag = replace(self.tag, alias_locked=locked, hmi_var_name=name)
                item = replace(self.item, new_tag=tag, alias_locked=locked, hmi_var_name=name)
                real._manifest(binding, self.root, [item])
                with self.assertRaises(ValueError):
                    real._manifest(binding, self.root, [replace(item, hmi_var_name="设备0_T")])
                with self.assertRaisesRegex(ValueError, "采集内容"):
                    real._manifest(binding, self.root, [replace(item, new_tag=replace(tag, comment="变化"))])

    def test_real_adapter_online_selection_and_confirmed_save_with_fake_receipts(self):
        binding = replace(self.binding, hmi_mode="online_stu", s7plus_direction_policy="tia",
                          hmi_options=dict(connection=str(self.root / "session.json"),
                                           aglink_cache=str(self.root / "test.aglink")))
        alias = self.item.hmi_var_name
        tag = replace(self.tag, access="RO", external_writable=False)
        item = replace(self.item, new_tag=tag)
        preview = dict(tag=self.native, var_name=alias, rw_dir=0)
        result = dict(stages={"04_device_s7plus_plan": {"channels": [dict(preview, native_type=1)]}})
        bridge = Mock(last_evidence=None)
        bridge.online.return_value = result
        backup = create_backup(self.target, self.root / "backups")

        def fake_sync(**kw):
            if not kw["dry_run"]:
                self.target.write_bytes(b"native save fixture")
            return result

        bridge.online.side_effect = fake_sync
        with patch.object(StuBridge, "from_binding", return_value=bridge), \
                patch.object(real, "_manifest", return_value={"tags": []}), \
                patch.object(real, "_online_catalog",
                             side_effect=[([], set()), ([], set()), ([replace(self.channel, rw_dir=0)], {alias.casefold()})]):
            for dry in (True, False):
                execution = self.engine.hmi.execute(binding, [item], raw_root=self.root, dry_run=dry,
                                                    backup=backup if not dry else None, expected_sha256=self.sha)
                bridge.online.assert_called_with(tags=[preview], dry_run=dry)
                self.assertIs(execution.receipt["native_compile_verified"], not dry)
                self.assertEqual(bool(execution.upserts), not dry)
        self.assertEqual(execution.upserts[0].rw_dir, 0)
        self.assertEqual(execution.receipt["project_sha256"], real._sha(self.target))
        bridge.project_save.assert_not_called()

    @staticmethod
    def saved_empty_catalog(binding, *, device_dirty=0, data_dirty=0, **kwargs):
        from engine.core.sync_trace import current_scan
        device = dict(name=binding.hmi_device, full_path=[binding.hmi_device], channels=[], channel_count=0)
        catalog = dict(device_doc_dirty=device_dirty, devices=[device], device_count=1, total_device_count=1)
        current_scan().preimage = (binding, (catalog, dict(data_module_dirty=data_dirty)))
        return []

    def test_dirty_or_unproved_online_hmi_cannot_publish_even_with_clean_plc(self):
        (self.root / "mock-connection.json").write_text("{}")
        self.engine.save_binding(replace(self.binding, hmi_mode="online_stu"))
        plc = Mock(last_receipt={"raw_root": str(self.root)})
        plc.collect.return_value = [self.tag]
        for device, data in ((1, 0), (0, 1), (None, 0), (0, None)):
            def snapshot(binding, **kwargs):
                return self.saved_empty_catalog(binding, device_dirty=device, data_dirty=data, **kwargs)
            with self.subTest(device=device, data=data), patch.object(self.engine, "_plc", return_value=plc), \
                    patch.object(real, "read_online", side_effect=snapshot), \
                    patch.object(self.engine.hmi, "wait_until_ready"), \
                    patch.object(self.engine, "_executor", side_effect=AssertionError("write")), \
                    patch.object(self.engine, "_refresh_matches", side_effect=AssertionError("adopt")), \
                    patch.object(self.db, "archive_retired_mappings", side_effect=AssertionError("retire")), \
                    patch.object(self.db, "save_mappings", side_effect=AssertionError("refresh")):
                scan = self.engine.scan(self.bid, raw_root=self.root, auto_execute_safe=True)
                self.assertTrue(scan["collection"]["preview_only"])
                self.assertEqual(scan["execution_mode"], "read_only")
                self.assertFalse(scan["real_write_supported"])
                for operation in (self.engine.apply, self.engine.adopt_baseline):
                    with self.assertRaisesRegex(ValueError, "预览"):
                        operation(self.bid, run_id=scan["run_id"])
        self.assertEqual(real._sha(self.target), self.sha)

    def test_first_import_authorization_is_explicit_and_preflight_failure_is_recorded(self):
        (self.root / "mock-connection.json").write_text("{}")
        self.engine.save_binding(replace(self.binding, hmi_mode="online_stu", s7plus_direction_policy="native"))
        plc = Mock(last_receipt={"raw_root": str(self.root)})
        plc.collect.return_value = [self.tag]
        with patch.object(self.engine, "_plc", return_value=plc), patch.object(real, "read_online", side_effect=self.saved_empty_catalog), \
                patch.object(self.engine.hmi, "wait_until_ready"):
            run = self.engine.scan(self.bid, raw_root=self.root)["run_id"]
        item = self.db.get_run(self.bid, run)["plan"].items[0].item_id
        path = f"/api/bindings/{self.bid}/apply"
        request = dict(run_id=run, item_ids=[item], dry_run=True)
        reason = "设备0 缺少可验证的工程键，未写入"
        refusal = StuMissingProjectKey(reason, {})
        with patch.object(real, "_execute_online", side_effect=refusal), \
                patch("engine.adapters.hmi.stu_lifecycle.initialization_executor") as init:
            for _ in range(2):
                with self.assertRaisesRegex(StuMissingProjectKey, "工程键"):
                    server.dispatch(self.engine, "POST", path, request)
            row = self.db.get_run(self.bid, run)
            self.assertEqual((row["status"], row["error_message"], row["applied_ids"]), ("planned", reason, set()))
            events = [e for e in self.db.list_events() if e["kind"] == "preflight_failed"]
            self.assertEqual([e["message"] for e in events], [reason])
            with self.assertRaises(ValueError):
                self.engine.apply(self.bid, run, item_ids=[item], allow_stu_initialization=True, automatic=True)
            for bad in (dict(request, allow_stu_initialization=1), dict(run_id=run, allow_stu_initialization=True)):
                with self.assertRaises(ValueError):
                    server.dispatch(self.engine, "POST", path, bad)
            init.assert_not_called()
            init.return_value.return_value = real.RealExecution([], [], [], [dict(item_id=item, accepted=True)],
                dict(first_import=True, requires_clean_reopen=True, committed=False, native_compile_verified=False))
            result = server.dispatch(self.engine, "POST", path, dict(request, allow_stu_initialization=True))
            init.assert_called_once()
            init.return_value.assert_called_once_with(dry_run=True)
            self.assertTrue(result["receipt"]["first_import"])
            self.assertFalse(result["native_compile_verified"])
            self.assertIsNone(self.db.get_run(self.bid, run)["error_message"])
            self.assertEqual(self.db.list_backups(self.bid), [])
        args = cli.parser().parse_args(["apply", self.bid, "--run-id", run, "--item-ids", item,
                                        "--allow-stu-initialization", "--dry-run"])
        self.assertTrue(args.allow_stu_initialization)

    def test_confirmed_planning_failure_during_submit_keeps_exact_ledger_reason(self):
        (self.root / "mock-connection.json").write_text("{}")
        self.engine.save_binding(replace(self.binding, hmi_mode="online_stu"))
        plc = Mock(last_receipt={"raw_root": str(self.root)})
        plc.collect.return_value = [self.tag]
        with patch.object(self.engine, "_plc", return_value=plc), patch.object(real, "read_online", side_effect=self.saved_empty_catalog), \
                patch.object(self.engine.hmi, "wait_until_ready"):
            run = self.engine.scan(self.bid, raw_root=self.root)["run_id"]
        reason = "Stu 只读预检未通过，未写入工程。PLC.Tags.表.T 符号树中找不到标签（tag_not_found）"
        with patch.object(real, "_execute_online", side_effect=[
            ([], [], {"project_sha256": self.sha}), StuPlanConflict(reason)
        ]) as submit, self.assertRaises(StuPlanConflict):
            self.engine.apply(self.bid, run)
        self.assertEqual(submit.call_count, 2)
        failed = self.db.get_run(self.bid, run)
        self.assertEqual((failed["status"], failed["error_message"]), ("failed", reason))
        self.assertEqual(real._sha(self.target), self.sha)

    def test_uncertain_online_commit_cannot_be_replayed(self):
        connection = self.root / "mock-connection.json"
        connection.write_text('{"session": 1}')
        self.engine.save_binding(replace(self.binding, hmi_mode="online_stu"))
        plc = Mock(last_receipt={"raw_root": str(self.root)})
        plc.collect.return_value = [self.tag]
        with patch.object(self.engine, "_plc", return_value=plc), patch.object(real, "read_online", side_effect=self.saved_empty_catalog), \
                patch.object(self.engine.hmi, "wait_until_ready") as ready:
            run = self.engine.scan(self.bid, raw_root=self.root)["run_id"]
            ready.assert_called_once()
        with patch.object(real, "_execute_online", side_effect=[
            ([], [], {"project_sha256": self.sha}), RuntimeError("queue timeout")
        ]) as submit:
            connection.write_text('{"session": 2}')
            with self.assertRaisesRegex(ValueError, "编辑器连接"):
                self.engine.apply(self.bid, run)
            submit.assert_not_called()
            connection.write_text('{"session": 1}')
            with self.assertRaisesRegex(RuntimeError, "queue timeout"):
                self.engine.apply(self.bid, run)
            with self.assertRaises(ValueError):
                self.engine.apply(self.bid, run)
            self.assertEqual(submit.call_count, 2)
        failed = self.db.get_run(self.bid, run)
        self.assertEqual(failed["status"], "failed")
        archived = self.db.get_backup(self.bid, failed["backup_id"])
        self.assertEqual(archived["execution_mode"], "archived")
        self.assertEqual(real._sha(archived["backup_path"]), self.sha)
        self.assertFalse(self.db.list_backups(self.bid))
        with self.assertRaises(ValueError):
            self.engine.rollback(self.bid, failed["backup_id"])
        self.assertEqual(real._sha(self.target), self.sha)

    def test_online_note_uses_readback_but_offline_unexpected_note_rejected(self):
        item = replace(self.item, new_tag=replace(self.tag, comment="备用", content_hash=""))
        actual = replace(self.channel, comment="")
        allocations = [dict(name="设备0_PLC1_Tags_表_T", kind=1, access=2, path=self.native, id=42)]
        with self.assertRaisesRegex(ValueError, "回读不一致"):
            real._verified_adds([item], [actual], allocations, False)
        mapped, = real._verified_adds([item], [actual], allocations, False, online=True)
        self.assertEqual(mapped.comment, "")
        self.assertEqual(item.new_tag.comment, "备用")

    def test_pending_stu_open_stops_scan_before_hashing_or_writing(self):
        self.engine.save_binding(replace(self.binding, hmi_mode="online_stu"))
        plc = Mock(last_receipt={"raw_root": str(self.root)})
        plc.collect.return_value = [self.tag]
        with patch.object(self.engine, "_plc", return_value=plc), \
                patch.object(self.engine.hmi, "wait_until_ready", side_effect=TimeoutError("opening")), \
                patch.object(self.engine.hmi, "fingerprint") as digest, \
                patch.object(self.engine.hmi, "execute") as apply:
            with self.assertRaises(TimeoutError):
                self.engine.scan(self.bid, raw_root=self.root, auto_execute_safe=True)
            digest.assert_not_called()
            apply.assert_not_called()

    def test_stale_plc_export_and_non_mcs_destination_are_blocked(self):
        wrong = self.root / "other.txt"
        wrong.write_bytes(b"not an MCS")
        with self.assertRaises(ValueError):
            self.engine.hmi.snapshot(replace(self.binding, hmi_project_path=str(wrong)))
        (self.root / "collector_receipt.json").write_text('{"ok":false}', encoding="utf-8")
        with patch.object(real, "_worker") as worker, self.assertRaises(ValueError):
            self.engine.hmi.execute(self.binding, [self.item], raw_root=self.root, expected_sha256=self.sha)
        worker.assert_not_called()

    def test_same_volume_staging_checks_preimage_immediately_before_replace(self):
        backup = create_backup(self.target, self.root / "snapshots")
        candidate = self.root / "candidate.MCS"
        candidate.write_bytes(b"candidate")
        self.target.write_bytes(b"external change")
        with self.assertRaises(ValueError):
            real._publish(self.target, candidate, self.sha, real._sha(candidate), backup)
        self.assertEqual(self.target.read_bytes(), b"external change")
        self.assertFalse(list(self.root.glob(".stu-*")))


    def online_publication(self):
        connection = self.root / "connection.json"
        connection.write_text(json.dumps(dict(family="stu", status="connected", target=dict(
            pid=42, creation_filetime=1234, editor=str(self.root / "McgsSetStu.exe")))))
        self.engine.save_binding(replace(self.binding, hmi_mode="online_stu",
                                         hmi_options={"connection": str(connection)}))
        backup = create_backup(self.target, self.root / "backups")
        self.db.add_backup(self.bid, backup, [])
        image = Path(backup["manifest_path"]).with_name("published.MCS")
        image.write_bytes(b"published")
        self.db.record_publication(self.bid, backup["backup_id"], real._sha(image))
        self.target.write_bytes(b"compacted")
        self.db.save_mappings(self.bid, [self.tag])
        self.enterContext(patch("engine.core.orchestrator._stu_processes", return_value={}))
        return backup["backup_id"], image

    def test_online_compaction_and_rotated_sidecar_are_verified_before_restore(self):
        backup_id, image = self.online_publication()
        self.bak.write_bytes(b"vendor compacted backup")
        with patch("engine.core.orchestrator._compare_closed_stu", return_value=14) as compare:
            result = self.engine.rollback(self.bid, backup_id)
        self.assertEqual(compare.call_count, 2)
        self.assertEqual({c.args[1] for c in compare.call_args_list}, {self.target, self.bak})
        self.assertTrue(all(c.args[0] == image for c in compare.call_args_list))
        self.assertEqual(result["rollback_verification"]["tables_checked"], 14)
        self.assertEqual(result["rollback_verification"]["bak_tables_checked"], 14)
        self.assertEqual(real._sha(self.target), self.sha)
        self.assertEqual(self.bak.read_bytes(), b"independent sidecar")
        self.assertFalse(self.db.list_mappings(self.bid))

    def test_online_restore_rejects_unpinned_image_or_single_field_change(self):
        backup_id, image = self.online_publication()
        other = self.root / "other.MCS"
        other.write_bytes(b"not the original publication")
        with self.assertRaises(ValueError):
            self.engine.rollback(self.bid, backup_id, published_copy=other)
        delta = dict(left_sha256=real._sha(image), right_sha256=real._sha(self.target),
                     count=1, changes=[{"table": "System"}], source_written=False, equal=False)
        with patch.object(real, "_baseline", return_value=dict(table_count=11, fingerprints="fp")), \
                patch.object(real, "_ps", return_value=delta), self.assertRaises(ValueError):
            self.engine.rollback(self.bid, backup_id)
        self.assertEqual(self.target.read_bytes(), b"compacted")
        self.assertIsNone(self.db.get_backup(self.bid, backup_id)["restored_at"])
        self.assertEqual(len(self.db.list_mappings(self.bid)), 1)

    def test_verified_online_restore_recreates_missing_original_sidecar(self):
        backup_id, image = self.online_publication()
        self.bak.unlink()
        delta = dict(left_sha256=real._sha(image), right_sha256=real._sha(self.target),
                     count=0, changes=[], source_written=False, equal=True)
        with patch.object(real, "_baseline", return_value=dict(table_count=11, fingerprints="fp")), \
                patch.object(real, "_ps", return_value=delta):
            result = self.engine.rollback(self.bid, backup_id)
        self.assertEqual(result["sha256"], self.sha)
        self.assertEqual(self.bak.read_bytes(), b"independent sidecar")


class StuLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("subprocess.run", side_effect=AssertionError("unexpected real process")))
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.connection = self.root / "connection.json"
        self.pid, self.created = 12345, 134415270679157890
        self.target = dict(pid=self.pid, creation_filetime=self.created,
                           editor=str(self.root / "McgsSetStu.exe"))
        self.connection.write_text(json.dumps(dict(family="stu", status="connected", target=self.target)))
        self.project = str(self.root / "fixture.MCS")
        self.binding = BindingConfig(hmi_device="设备0", hmi_mode="online_stu", hmi_project_path=self.project,
                                     hmi_options={"connection": str(self.connection)})
        self.state = dict(ok=True, engine_family="McgsStu", op=StuBridge.STATE,
                          project_path=self.project, application_project_path=self.project,
                          expected_project=self.project, thread_id=3, process_id=self.pid,
                          creation_filetime=self.created, lifecycle_state="open", read_only=True,
                          write_attempted=False, verified_same_project=True, roots_agree=True,
                          canonical_root_present=True, current_root_present=True,
                          project_file_available=True, root_modified=None, open_in_progress=False)
        self.waiting = dict(ok=False, status="native_receipt_identity_mismatch", mismatches=["project_path"],
                            native_receipt=dict(self.state, project_path="", open_in_progress=True,
                                                verified_same_project=False))
        self.runner = Mock(return_value=self.state)
        self.bridge = StuBridge.from_binding(self.binding, runner=self.runner)

    def test_opening_mismatch_waits_only_for_exact_pending_project(self):
        self.runner.side_effect = [self.waiting, self.state]
        with patch("engine.adapters.hmi.mcgs_stu.time.sleep"):
            receipt = self.bridge.wait_until_ready(10)
        self.assertEqual(receipt["pending_open_reads"], 1)
        self.assertEqual([c.args for c in self.runner.call_args_list], [(StuBridge.STATE,)] * 2)

    def test_opening_prompt_timeout_does_not_write_or_click(self):
        self.runner.return_value = self.waiting
        with self.assertRaises(TimeoutError):
            self.bridge.wait_until_ready(0)
        self.runner.assert_called_once_with(StuBridge.STATE)

    def test_lifecycle_never_accepts_another_project_or_dirty_identity(self):
        for bad in (dict(self.state, project_path="wrong.MCS"), dict(self.state, roots_agree=False),
                    dict(self.state, verified_same_project=False), dict(self.state, write_attempted=True),
                    dict(self.waiting, mismatches=["application_project_path", "project_path"])):
            self.runner.return_value = bad
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                self.bridge.wait_until_ready(0)

    def test_exit_refuses_unrelated_process_or_unsaved_documents(self):
        with patch.object(self.bridge, "_request_exit") as send:
            for pid, when in [(self.pid + 1, self.created), (self.pid, self.created + 1)]:
                with self.assertRaises(ValueError):
                    self.bridge.close_editor(stu_pid=pid, creation_filetime=when)
            self.runner.assert_not_called()
            for device, data, root in ((1, 0, False), (0, 1, False), (0, 0, True)):
                self.runner.return_value = dict(self.state, root_modified=root)
                with patch.object(self.bridge, "catalogs", return_value=(
                        {"device_doc_dirty": device}, {"data_module_dirty": data})), self.assertRaises(RuntimeError):
                    self.bridge.close_editor(stu_pid=self.pid, creation_filetime=self.created)
            send.assert_not_called()

    def test_exit_pending_no_second_close(self):
        with patch.object(self.bridge, "close_project_clean", return_value={"close_confirmed_empty": True}), \
                patch.object(real, "_released", return_value=True), patch.object(self.bridge, "catalogs", return_value=(
                {"device_doc_dirty": 0}, {"data_module_dirty": 0})), patch.object(
                self.bridge, "_request_exit", return_value=dict(exited=False, status="exit_pending")) as send:
            receipt = self.bridge.close_editor(stu_pid=self.pid, creation_filetime=self.created)
            self.assertFalse(receipt["exited"])
            with self.assertRaises(ValueError):
                self.bridge.close_editor(stu_pid=self.pid, creation_filetime=self.created)
            send.assert_called_once()

    def test_close_receipt_distinguishes_success_pending_and_failure(self):
        for done in (True, False):
            result = dict(pid=self.pid, exited=done, exit_code=0 if done else None)
            with patch("subprocess.run", return_value=Mock(returncode=0, stdout=json.dumps(result))) as run:
                out = self.bridge._request_exit(self.pid, self.created, self.target["editor"], 10)
                self.assertIs(out["exited"], done)
                self.assertFalse(out["forced"])
                argv = run.call_args.args[0]
                self.assertIn("-NoProfile", argv[:argv.index("-Command")])
                self.assertEqual(argv[argv.index("-ExecutionPolicy"):argv.index("-Command")],
                                 ["-ExecutionPolicy", "Bypass"])
                self.assertEqual(json.loads(run.call_args.kwargs["input"])["created"], str(self.created))
                self.assertEqual(run.call_args.kwargs["errors"], "replace")
        with patch("subprocess.run", return_value=Mock(returncode=1, stderr="timeout")), self.assertRaises(RuntimeError):
            self.bridge._request_exit(self.pid, self.created, self.target["editor"], 10)

    def test_exit_result_is_observation_only_and_rollback_requires_cold_exit(self):
        for running in ({self.pid: self.created}, {self.pid: self.created + 1}, {77: 456}, {}):
            with patch("engine.core.orchestrator._stu_processes", return_value=running):
                status = self.bridge.exit_result(stu_pid=self.pid, creation_filetime=self.created)
                self.assertTrue(status["read_only"])
                self.assertEqual(status["exited"], running.get(self.pid) != self.created)
                if running:
                    with self.assertRaises(ValueError):
                        _require_stu_closed(self.binding)
                else:
                    _require_stu_closed(self.binding)


    def transition(self, closing):
        empty = dict(self.state, project_path=None, application_project_path=None, lifecycle_state="closed",
                     current_root_present=False, canonical_root_present=False, verified_same_project=False)
        opened = dict(self.state, root_modified=False)
        before, after = (opened, empty) if closing else (empty, opened)
        return dict(after, state_before=before, state_after=after, operation_phase="complete",
                    status="project_closed" if closing else "project_opened",
                    op=StuBridge.CLOSE if closing else StuBridge.OPEN, write_attempted=True, read_only=False,
                    close_entered=closing, close_returned=closing, close_confirmed_empty=closing,
                    open_entered=not closing, open_returned=not closing, open_confirmed_same_project=not closing,
                    request_id="id-close" if closing else "id-open", queue_request_sha256="1" * 64)

    def test_reopen_requires_both_correlated_phases_from_same_process(self):
        closed, opened = self.transition(True), self.transition(False)
        report = dict(ok=True, status="same_project_reopened", project=self.project, close=closed, open=opened,
                      requests={key: dict(request_id="id-" + key, request_sha256="1" * 64)
                                for key in ("close", "open")})
        self.runner.side_effect = [self.state, report]
        self.assertEqual(self.bridge.reopen_project()["open"]["process_id"], self.pid)
        self.assertEqual(self.runner.call_args.args[0], "project-reopen")
        for bad in (dict(opened, process_id=1), dict(opened, open_confirmed_same_project=False),
                    dict(opened, queue_request_sha256="0" * 64), dict(opened, project_path="other.MCS")):
            runner = Mock(side_effect=[self.state, dict(report, open=bad)])
            bridge = StuBridge.from_binding(self.binding, runner=runner)
            with self.assertRaises(RuntimeError):
                bridge.reopen_project()
            with self.assertRaises(RuntimeError):
                bridge.reopen_project()
            self.assertEqual(runner.call_count, 2)

    def test_close_clean_verifies_roots_and_independent_read(self):
        closed = self.transition(True)
        self.runner.side_effect = [self.state, closed, closed["state_after"]]
        resp = self.bridge.close_project_clean()
        self.assertFalse(resp["independent_state"]["current_root_present"])
        self.assertEqual([c.args[0] for c in self.runner.call_args_list],
                         [StuBridge.STATE, StuBridge.CLOSE, StuBridge.STATE])
        for bad in (dict(closed, close_confirmed_empty=False),
                    dict(closed, state_after=dict(closed["state_after"], roots_agree=False)),
                    dict(closed, state_before=dict(self.state, root_modified=True)),
                    dict(closed, canonical_root_present=True)):
            with self.assertRaises(RuntimeError):
                self.bridge._check_transition(bad, closing=True)

    def isolated_child(self):
        editor = Path(self.target["editor"])
        editor.write_bytes(b"fake exe")
        path = Path(self.project)
        path.write_bytes(b"project")
        child = Mock(pid=self.pid)
        child.poll.return_value = None
        child.wait.return_value = 1
        self.running = self.enterContext(patch("engine.core.orchestrator._stu_processes",
                                               side_effect=[{}, {self.pid: self.created}]))
        self.enterContext(patch.object(real, "_released", return_value=True))
        with patch.object(subprocess, "Popen", return_value=child), patch.object(
                real.tempfile, "gettempdir", return_value=str(self.root)):
            owner = real.IsolatedStu(editor, path, expected_sha256=real._sha(path))
        self.running.side_effect = None
        self.running.return_value = {self.pid: self.created}
        self.bridge.close_project_clean = Mock(return_value=self.transition(True))
        self.bridge.closed_state = Mock(return_value=self.transition(True)["state_after"])
        self.bridge._request_exit = Mock(return_value=dict(exited=False, status="exit_pending"))
        return owner, child

    def test_owned_exit_timeout_rechecks_empty_and_uses_retained_handle_only(self):
        owner, child = self.isolated_child()
        result = owner.shutdown(self.bridge, reclaim_empty=True)
        self.assertTrue(result["forced"] and result["exited"])
        self.assertEqual(self.bridge.closed_state.call_count, 2)
        child.terminate.assert_called_once_with()
        with self.assertRaises(ValueError):
            owner.shutdown(self.bridge, reclaim_empty=True)
        self.bridge._request_exit.assert_called_once()

    def test_owned_exit_no_force_without_opt_in(self):
        owner, child = self.isolated_child()
        self.assertFalse(owner.shutdown(self.bridge)["exited"])
        child.terminate.assert_not_called()

    def test_ownership_mismatch_or_relocked_file_forbids_termination(self):
        owner, child = self.isolated_child()
        self.running.return_value = {self.pid: self.created + 1}
        with self.assertRaises(ValueError):
            owner.shutdown(self.bridge, reclaim_empty=True)
        self.bridge.close_project_clean.assert_not_called()
        self.running.return_value = {self.pid: self.created}
        with patch.object(real, "_released", side_effect=[True, False]), self.assertRaises(ValueError):
            owner.shutdown(self.bridge, reclaim_empty=True)
        child.terminate.assert_not_called()

    def test_reopen_moves_only_proven_generated_sidecars(self):
        owner, child = self.isolated_child()
        bak = Path(self.project + ".bak")
        bak.write_bytes(b"project")
        self.bridge.reopen_project = Mock(return_value={"ok": True})
        result = owner.reopen(self.bridge)
        self.assertFalse(bak.exists())
        self.assertEqual(Path(result["parked_backups"][0]["path"]).read_bytes(), b"project")
        with self.assertRaises(ValueError):
            owner.reopen(self.bridge)
        self.bridge.reopen_project.assert_called_once()
        child.terminate.assert_not_called()

    def test_unknown_generated_backup_stops_before_reopen(self):
        owner, child = self.isolated_child()
        bak = Path(self.project + ".bak")
        bak.write_bytes(b"unrelated")
        self.bridge.reopen_project = Mock()
        with patch("engine.core.orchestrator._compare_closed_stu", side_effect=ValueError("different")), \
                self.assertRaisesRegex(ValueError, "different"):
            owner.reopen(self.bridge)
        self.assertEqual(bak.read_bytes(), b"unrelated")
        self.bridge.reopen_project.assert_not_called()
        child.terminate.assert_not_called()
