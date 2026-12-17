"""Stu's actual file/JSON protocol with an isolated, in-process command double."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from engine.adapters.hmi import mcgs_stu as stu
from engine.adapters.hmi import stu_python
from engine.ir.models import BindingConfig


_CPU = "G2_PLC_1"
_UI = r"C:\fixture\G2\Siemens_S7plus_1200_1500_Tag.ui"
_DRIVER = "3dd2a66a7c3fac73ad6789fd5b2486574adc78d23c21050ce179240b7489bea0"
_EDITOR = "550036f13be1053a05b037e6a86ad55d30c2305a19359f39e84cef0d289cfec0"
_PLAN = "04_device_s7plus_plan"
_IMPORT = "05_device_s7plus_import"
_COMPILE = "06_compile"
_SAVE = "07_project_save"
_AFTER = "09_data_catalog_after_000000"


class StuSyncReceiptTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.root / "空白设备.MCS"
        self.project.write_bytes(b"opaque test image")
        self.connection = self.root / "fixture.json"
        self.connection.write_text("{}")
        self.cache = self.root / "symbols.aglink"
        self.cache.write_bytes(b"AGLINK\0\0test")
        self.digest = hashlib.sha256(self.cache.read_bytes()).hexdigest()
        self.binding = BindingConfig(hmi_device="设备0",
            plc_cpu=_CPU, hmi_mode="online_stu", hmi_project_path=str(self.project),
            hmi_options=dict(connection=str(self.connection), aglink_cache=str(self.cache)))
        self.tags = [dict(tag=f"PLC.Blocks.数据块_1.Static_{i}", var_name=f"数据块_1_Static_{i}", rw_dir=2)
                     for i in (1, 2)]
        self.process = self.enterContext(patch("subprocess.run", side_effect=self._command))

    def _native(self, op, request_id, **fields):
        return dict(ok=True, op=op, family="stu", engine_family="McgsStu", process_id=100, thread_id=200,
                    native_thread_id=200, creation_filetime=123456, engine_sha256="e" * 64,
                    engineering_delivery_scope_sha256="f" * 64, bridge_bootstrap_scope_sha256="d" * 64,
                    editor_image_sha256=_EDITOR, actual_project=str(self.project), project_path=str(self.project),
                    application_project_path=str(self.project), request_id=request_id, queue_automatic_retry=False,
                    queue_request_sha256=hashlib.sha256(request_id.encode()).hexdigest(),
                    read_only=op not in ("device-s7plus-import", "compile", "project-save"), **fields)

    def _catalog(self, op, request_id, *, after=False, dirty=False):
        if op == "device-catalog":
            dirty = dirty or self.case == "dirty_device"
            channels = [dict(vector_index=i, ch_index=i, tag_name=t["tag"], var_name=t["var_name"],
                             data_type=1, var_type=2, rw_dir=2, comment="", extra_name="")
                        for i, t in enumerate(self.tags)] if after else []
            if self.case == "existing":
                channels.append(dict(vector_index=0, ch_index=0, tag_name="PLC.Tags.表.Existing",
                                     var_name="Existing", data_type=1, var_type=2, rw_dir=2))
            target = dict(name=self.binding.hmi_device, ui_path=_UI, ui_module_loaded=True, parent_name="",
                          is_tag_device=True, modified=dirty, channel_count=len(channels),
                          bound_channel_count=len(channels), channels=channels)
            return self._native(op, request_id, device_count=1, total_device_count=1,
                                device_doc_dirty=int(dirty), devices=[target])
        self.assertEqual(op, "data-catalog")
        names = ["InputSTime", "InputETime", "InputUser1", "InputUser2"]
        if after:
            names.extend(t["var_name"] for t in self.tags)
        if self.case == "existing":
            names.append("Existing")
        records = [dict(index=i, native_id=i, name=name, native_type=3 if i < 4 else 2,
                        comment="系统内建数据对象" if i < 4 else "", unit="", initial_text="0")
                   for i, name in enumerate(names)]
        return self._native(op, request_id, records=records, data_count=len(records),
                            data_module_dirty=int(self.case == "dirty_data"), offset=0, next_offset=None)

    def _selection(self, importing):
        op = "device-s7plus-import" if importing else "device-s7plus-plan"
        rows = [dict(t, native_type=2, data_type=1, existing_channel=False, create_variable=True)
                for t in self.tags]
        result = self._native(
            op, op, device=self.binding.hmi_device, status="imported_unsaved" if importing else "planned",
            operation_phase="complete", write_attempted=importing, native_result_may_be_partial=False,
            automatic_retry=False, saved=False, tree_published=importing, bindings_verified=importing,
            driver_path=_UI, driver_location=dict(image_path=_UI, loaded_bytes_verified=True),
            aglink_loaded=True, aglink_status=0, vendor_companion_initialized=True, tia_project_alias_used=False,
            cache_sha256=self.digest, root_aliases={_CPU: "PLC"}, live_project_key=_CPU,
            apply_available=True, channels_before_count=0, existing_channels_preserved=0,
            selected_existing_bindings_preserved=0, planned_channels_added=2, planned_variables_created=2,
            selected_count=2, naming_conflicts=[], unsupported_types=[], channels=rows,
            variables_created=2 if importing else 0, channels_added=2 if importing else 0)
        if importing:
            result.update(batch_size=2000, channels_after_count=2, bound_channels_after_count=2)
        return result

    def _command(self, argv, *, cwd, **kwargs):
        if "sync-plc-online" not in argv:
            op = "device-catalog" if "device-catalog" in argv else "data-catalog"
            self.assertIn(op, argv)
            receipt = self._catalog(op, argv[argv.index("--id") + 1])
            return subprocess.CompletedProcess(argv, 0, json.dumps(receipt), "")
        dry = "--dry-run" in argv
        self.assertEqual(dry, self.dry)
        native = self.binding.s7plus_direction_policy == "native"
        if native:
            self.assertEqual(argv[argv.index("--s7plus-direction-policy") + 1], "native")
        else:
            self.assertNotIn("--s7plus-direction-policy", argv)
        tags_file = cwd / "tags.json"
        self.assertEqual(Path(argv[argv.index("--tags-file") + 1]), tags_file)
        self.assertEqual(json.loads(tags_file.read_bytes().decode("utf-8")), self.tags)
        stages = dict(source=dict(path=str(self.cache), sha256={self.cache.name: self.digest}))
        report = dict(ok=False, driver="siemens-s7plus", device=self.binding.hmi_device,
                      project=str(self.project), dry_run=dry, ap21_alias_staged=False, stages=stages, errors=[])

        def stage(name, row):
            path = cwd / (name + ".json")
            path.write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")
            summary = dict(ok=row["ok"], status=row.get("status"), operation_phase=row.get("operation_phase"),
                           receipt=str(path))
            stages[name] = summary
            if not row["ok"]:
                summary["failure"] = row
                report["errors"].append(row["error"])
            return summary

        features = {op: dict(state="located", native_action_executed=False) for op in (
            "device-catalog", "data-catalog", "device-s7plus-plan", "device-s7plus-import", "compile", "project-save")}
        stage("01_capabilities", self._native("capabilities", "caps", features=features))
        stage("02_device_catalog_before", self._catalog("device-catalog", "dev-before"))
        stages["direction_policy"] = dict(policy="native" if native else "explicit_direction_preview",
                                          explicit_native_policy=native, driver_path=_UI,
                                          driver_sha256=_DRIVER, editor_image_sha256=_EDITOR,
                                          selectors_using_native_direction=2 if native else 0,
                                          expected_cold_open_rw_dir=2)
        stage("03_data_catalog_before_000000", self._catalog("data-catalog", "data-before"))
        plan = self._selection(False)
        if self.case in ("missing", "existing", "dirty_device", "dirty_data", "other_key", "wrong_alias"):
            plan.pop("live_project_key")
            plan.update(apply_available=False, apply_unavailable_reason="S7Plus live device has no verified project key.")
            if self.case == "existing":
                plan.update(channels_before_count=1, existing_channels_preserved=1)
            elif self.case == "other_key":
                plan.update(live_project_key="Other",
                            apply_unavailable_reason="S7Plus source PLC project key does not match "
                                                     "the device's persisted project key: Other")
            elif self.case == "wrong_alias":
                plan["root_aliases"] = {"Other": "PLC"}
            report["errors"].append("Incomplete S7Plus plan, expected verified detached cache and channel rows "
                                    f"({plan['apply_unavailable_reason']})")
        elif self.case == "direction":
            plan["channels"][0]["rw_dir"] = 0
        summary = stage(_PLAN, plan)
        if not report["errors"]:
            summary.update(ap21_alias_staged=False, live_project_key=_CPU, cache_sha256=self.digest)
            if not dry:
                self._commit_receipts(stage, report)
        report["ok"] = not report["errors"]
        (cwd / "online_sync_report.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        if self.case == "stdout":
            report["stages"]["readback_verify"]["variables_after"] = 99
        return subprocess.CompletedProcess(argv, int(not report["ok"]), json.dumps(report, ensure_ascii=False), "")

    def _commit_receipts(self, stage, report):
        stages = report["stages"]
        applied = self._selection(True)
        if self.case == "cache":
            applied["cache_sha256"] = "1" * 64
        if self.case == "import":
            applied.update(ok=False, operation_phase="link_channels", status="failed", error="binding failed",
                           native_result_may_be_partial=True)
            stage(_IMPORT, applied)
            return
        stage(_IMPORT, applied).update(ap21_alias_staged=False, source_cache_sha256=self.digest)
        compiled = self._native("compile", "compile", write_attempted=True, native_compile_executed=True,
                                native_compile_verified=True, errors=0, warnings=0, compile_result=0, compile_valid=1)
        if self.case == "f4":
            compiled.update(native_compile_verified=False, errors=1, compile_valid=0, first_error_message="变量不存在")
        elif self.case == "no_f4":
            compiled["native_compile_executed"] = False
        elif self.case == "bool_errors":
            compiled["errors"] = False
        elif self.case in ("old_f4", "different_f4"):
            before = self._native("compile", "initial", write_attempted=True, native_compile_executed=True,
                                  native_compile_verified=False, errors=1, warnings=0, compile_result=1, compile_valid=0,
                                  diagnostics=[dict(line=7, message="旧页面")])
            stage("04c_compile_before", before)
            stages["04c_compile_before"] = before
            compiled.update(native_compile_verified=False, errors=1, compile_valid=0, compile_result=1, diagnostics=[dict(
                line=7 if self.case == "old_f4" else 8, message="旧页面")])
            stages["compile_delta"] = dict(errors_before=1, errors_after=1, new_errors=0)
        stage(_COMPILE, compiled)
        # The real script inlines 06 instead of keeping the usual path summary.
        stages[_COMPILE] = dict(compiled, warnings=1) if self.case == "compile_mismatch" else compiled
        if self.case == "f4":
            report["errors"].append("F4 did not verify zero errors: 变量不存在")
            return
        memory = self._catalog("device-catalog", "before-save", after=True, dirty=True)
        if self.case == "memory_direction":
            memory["devices"][0]["channels"][0]["rw_dir"] = 0
        stage("06b_device_catalog_before_save", memory)
        readback = dict(channels_before=0, channels_after=2, planned_channels=2, readback_ok=True, issues=[])
        stages["before_save_readback_verify"] = readback
        if self.case == "before_save":
            readback.update(readback_ok=False, issues=["Missing channel"])
            report["errors"].append("S7Plus channel readback after F4 did not match the plan; project was not saved")
            return
        save = self._native("project-save", "save", write_attempted=True, native_result_may_be_partial=False,
                            status="project_saved", operation_phase="complete", project_saved=True,
                            device_module_saved=True, data_module_saved=True, root_dirty_after=False,
                            device_dirty_after=False, data_dirty_after=False)
        if self.case == "save":
            save.update(root_dirty_after=True, project_saved=False)
        elif self.case == "save_dirty":
            save.update(data_dirty_after=True)
        summary = stage(_SAVE, save)
        if self.case == "save":
            summary["failure"] = save
            report["errors"].append("Stu did not verify the expected project/module saves and clean dirty flags")
            return
        device = self._catalog("device-catalog", "dev-after", after=True)
        if self.case == "binding":
            device["devices"][0]["channels"][0]["var_name"] = self.tags[1]["var_name"]
        stage("08_device_catalog_after", device)
        after = self._catalog("data-catalog", "data-after", after=True)
        if self.case == "session":
            after["thread_id"] += 1
        elif self.case == "existing_id":
            after["records"][0]["native_id"] = 13
        elif self.case == "duplicate_id":
            after["records"][-1]["native_id"] = 0
        elif self.case == "lost_page":
            after.update(next_offset=6, data_count=7)
        stage(_AFTER, after)
        result = dict(readback, variables_before=4, variables_after=6)
        stages["readback_verify"] = result
        if self.case == "after_save":
            result.update(readback_ok=False, issues=["Missing variable"])
            report["errors"].append("S7Plus channel and variable readback did not match the plan")

    def _run_sync(self, case="", *, dry):
        self.process.reset_mock()
        self.case, self.dry = case, dry
        self.bridge = stu.StuBridge.from_binding(self.binding, work_dir=self.root)
        self.bridge.catalogs()
        return self.bridge.online(tags=self.tags, dry_run=dry)

    def test_native_preview_and_commit_deserialize_exact_stage_layout(self):
        for dry in (True, False):
            with self.subTest(dry=dry):
                report = self._run_sync(dry=dry)
                stages = report["stages"]
                self.assertEqual(stages[_PLAN]["root_aliases"], {_CPU: "PLC"})
                self.assertEqual(self.process.call_count, 3)
                if dry:
                    self.assertNotIn(_IMPORT, stages)
                else:
                    self.assertEqual(stages[_IMPORT]["status"], "imported_unsaved")
                    self.assertIs(stages[_COMPILE]["native_compile_verified"], True)
                    self.assertEqual(stages[_COMPILE]["errors"], 0)
                    self.assertIs(stages[_SAVE]["project_saved"], True)
                    self.assertTrue(stages["readback_verify"]["readback_ok"])
                    self.assertEqual([report["verified_variable_ids"][t["var_name"]] for t in self.tags], [4, 5])

    def test_preexisting_f4_diagnostics_are_matched_not_just_counted(self):
        report = self._run_sync("old_f4", dry=False)
        self.assertEqual(report["stages"]["compile_delta"]["new_errors"], 0)
        with self.assertRaisesRegex(RuntimeError, "F4"):
            self._run_sync("different_f4", dry=False)

    def test_planned_but_unavailable_missing_key_is_a_read_only_refusal(self):
        for dry in (True, False):
            with self.subTest(dry=dry):
                with self.assertRaises(stu.StuPlanConflict) as raised:
                    self._run_sync("missing", dry=dry)
                self.assertIsInstance(raised.exception, stu.StuMissingProjectKey)
                self.assertEqual(raised.exception.plan["channels_before_count"], 0)
                self.assertEqual(raised.exception.plan["cache_sha256"], self.digest)
                self.assertEqual(raised.exception.session, self.bridge._session)
                self.assertIn("工程键", str(raised.exception))
                self.assertIn("未写入", str(raised.exception))
                self.assertNotIn("禁止重放", str(raised.exception))
                self.assertFalse(self.bridge._uncertain)
                self.assertFalse((self.bridge.last_evidence / "stderr.txt").exists())
                self.assertFalse((self.bridge.last_evidence / (_IMPORT + ".json")).exists())
                self.assertEqual(self.process.call_count, 3)

    def test_only_clean_unassociated_empty_device_can_request_initialization(self):
        for case in ("existing", "dirty_device", "dirty_data", "other_key", "wrong_alias"):
            with self.subTest(case=case):
                with self.assertRaises(stu.StuPlanConflict) as raised:
                    self._run_sync(case, dry=True)
                self.assertNotIsInstance(raised.exception, stu.StuMissingProjectKey)
                self.assertIn("未写入", str(raised.exception))
                self.assertNotIn("禁止重放", str(raised.exception))
                self.assertEqual(self.process.call_count, 3)

    def test_native_direction_can_be_readonly_despite_cold_open_hint(self):
        report = self._run_sync("direction", dry=True)
        self.assertEqual(report["stages"][_PLAN]["channels"][0]["rw_dir"], 0)
        self.assertNotIn(_IMPORT, report["stages"])

    def test_tia_readonly_selector_preserved_in_preview_before_g2_commit(self):
        self.binding = replace(self.binding, s7plus_direction_policy="tia")
        self.tags[0]["rw_dir"] = 0
        report = self._run_sync(dry=True)
        self.assertEqual(report["stages"][_PLAN]["channels"][0]["rw_dir"], 0)
        self.assertEqual(self.process.call_count, 3)
        self.assertFalse((self.bridge.last_evidence / (_IMPORT + ".json")).exists())

    def test_real_failures_after_import_keep_no_replay_warning(self):
        for case, phase in (("import", "导入"), ("f4", "变量不存在"), ("before_save", "保存前"),
                            ("save", "保存"), ("after_save", "保存后")):
            with self.subTest(case=case):
                with self.assertRaisesRegex(RuntimeError, "禁止重放") as error:
                    self._run_sync(case, dry=False)
                self.assertIn(phase, str(error.exception))
                self.assertNotRegex(str(error.exception), r"[\r\n]|Traceback")
                with self.assertRaisesRegex(RuntimeError, "禁止重放"):
                    self.bridge.online(tags=self.tags, dry_run=False)
                self.assertEqual(self.process.call_count, 3)

    def test_report_or_original_disagreement_and_session_change_never_succeed(self):
        for case in ("stdout", "compile_mismatch", "session"):
            with self.subTest(case=case):
                with self.assertRaisesRegex((ValueError, RuntimeError), "禁止重放"):
                    self._run_sync(case, dry=False)
                self.assertEqual(self.process.call_count, 3)

    def test_claimed_success_requires_verifiable_import_compile_save_and_both_readbacks(self):
        for case in ("cache", "no_f4", "bool_errors", "memory_direction", "save_dirty",
                     "binding", "existing_id", "duplicate_id", "lost_page"):
            with self.subTest(case=case):
                with self.assertRaisesRegex(RuntimeError, "禁止重放"):
                    self._run_sync(case, dry=False)
                self.assertTrue(self.bridge._uncertain)
                self.assertEqual(self.process.call_count, 3)

    def _signed_command(self, argv, *, cwd, **kwargs):
        result = self._command(argv, cwd=cwd, **kwargs)
        if "sync-plc-online" not in argv:
            return result
        self.assertNotIn("pwsh", argv)
        self.assertIn("-I", argv)
        self.assertIn("-B", argv)
        env = kwargs["env"]
        stages = [json.loads(p.read_bytes()) for p in sorted(cwd.glob("[0-9]*.json"))]
        if not self.dry:
            self.review = json.loads((cwd / "review.json").read_bytes())
            self.assertEqual(stu_python.digest(self.review), env["PLCMCGSSYNC_STU_REVIEW"])
            self.preflight = stages[:4]
            stu_python._pre_write(self.review, self.preflight, self.project)
        records = {row["request_id"]: stu_python.digest(row) for row in stages}
        key = bytes.fromhex(env["PLCMCGSSYNC_STU_KEY"])
        signature = stu_python.seal(key, records)
        (cwd / "stu_commands.json").write_text(json.dumps(dict(seal=signature)))
        path = cwd / (_AFTER + ".json")
        if self.case in ("forged", "repeat", "unsigned", "drift"):
            data = json.loads(path.read_bytes())
            if self.case == "forged":
                data["records"][-1]["native_id"] = 77
            elif self.case == "repeat":
                data["request_id"] = "data-before"
            elif self.case == "unsigned":
                data["queue_request_sha256"] = ""
            elif self.case == "drift":
                data["records"][0]["native_id"] = 11
                result.returncode = 1
            path.write_text(json.dumps(data))
        return result

    def _pinned(self, case="", *, dry=False):
        self.case, self.dry = case, dry
        self.process.reset_mock()
        self.process.side_effect = self._signed_command
        self.bridge = stu.StuBridge.from_binding(self.binding, work_dir=self.root)
        items = [SimpleNamespace(hmi_var_name=t["var_name"], new_tag=SimpleNamespace(mcgs_kind=2))
                 for t in self.tags]
        catalogs = self._catalog("device-catalog", "dev-scan"), self._catalog("data-catalog", "data-scan")
        self.bridge.pin_sync(items, aliases={_CPU: "PLC"}, project_sha256=stu_python.file_sha(self.project),
                             catalogs=catalogs)
        return self.bridge.online(tags=self.tags, dry_run=dry)

    def test_sealed_stages_replace_external_catalog_processes(self):
        for dry in (True, False):
            with self.subTest(dry=dry):
                report = self._pinned(dry=dry)
                _, data = self.bridge.verified_catalogs(report, after=False)
                self.assertEqual(data["data_count"], 4)
                after = self.bridge.verified_catalogs(report, after=True)
                if dry:
                    self.assertIsNone(after)
                else:
                    self.assertEqual(after[0]["devices"][0]["channel_count"], 2)
                    self.assertEqual([r["native_id"] for r in after[1]["records"]], list(range(6)))
                self.assertIsNone(self.bridge.verified_catalogs(dict(report), after=False))
                self.assertEqual(self.process.call_count, 1)
        self.connection.write_text("changed")
        with self.assertRaisesRegex(RuntimeError, "连接已变化"):
            self.bridge.verified_catalogs(report, after=True)

    def test_missing_signature_requires_fresh_readback(self):
        report = self._run_sync(dry=False)
        self.assertIsNone(self.bridge.verified_catalogs(report, after=True))

    def test_signature_request_identity_and_existing_id_drift_fail_closed(self):
        for case, message in (("forged", "签名"), ("repeat", "会话"), ("unsigned", "会话"),
                              ("drift", "1 个既有变量 ID 发生变化")):
            with self.subTest(case=case):
                with self.assertRaisesRegex(RuntimeError, message + ".*禁止重放"):
                    self._pinned(case)
                self.assertTrue(self.bridge._uncertain)
                self.assertEqual(self.process.call_count, 1)

    def test_final_l_write_guard_requires_release_before_import(self):
        self._pinned()
        for change in (dict(publish_cache_release_error="busy"), dict(publish_detached_release_error="busy"),
                       dict(publish_disposition="prepared", publish_detached_released=False)):
            with self.subTest(change=change), patch.dict(self.preflight[-1], change):
                with self.assertRaisesRegex(RuntimeError, "未确认释放"):
                    stu_python._pre_write(self.review, self.preflight, self.project)

    def test_write_guard_rechecks_approval_and_precise_catalogs(self):
        self._pinned()
        for index, field, value in ((0, "process_id", 999), (1, "devices", []),
                                    (2, "next_offset", 4), (3, "root_aliases", {_CPU: "PLC2"})):
            with self.subTest(field=field):
                rows = self.preflight.copy()
                rows[index] = dict(rows[index], **{field: value})
                with self.assertRaises(RuntimeError):
                    stu_python._pre_write(self.review, rows, self.project)
        for field, value in (("rw_dir", 0), ("native_type", 1), ("var_name", "不同名称"),
                             ("existing_channel", True)):
            with self.subTest(field=field):
                with patch.dict(self.preflight[-1]["channels"][0], {field: value}):
                    with self.assertRaisesRegex(RuntimeError, "审批"):
                        stu_python._pre_write(self.review, self.preflight, self.project)
        self.project.write_bytes(b"changed on disk")
        with self.assertRaisesRegex(RuntimeError, "摘要"):
            stu_python._pre_write(self.review, self.preflight, self.project)

    def test_write_guard_diagnostic_does_not_claim_success_or_permit_replay(self):
        from engine.adapters.hmi.stu_sync_receipts import failed_phase
        reason = "写前设备或实时库与扫描前像不符，请重新扫描"
        for name in ("stdout", "online_sync_report"):
            (self.root / f"{name}.json").write_text(json.dumps(dict(ok=False, errors=[reason])))
        self.assertEqual(failed_phase(self.root), reason)
        (self.root / "05_device_s7plus_import.json").write_text("{}")
        self.assertIn("内存导入", failed_phase(self.root))
