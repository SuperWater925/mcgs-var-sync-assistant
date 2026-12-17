"""Read-only Stu worker replay of the 11 old channels / 16 new points batch."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from engine.adapters.hmi import mcgs_stu_bridge as s7
from engine.adapters.hmi.mcgs_stu import StuBridge, StuPlanConflict
from engine.adapters.hmi.stu_delete_capability import ENGINE_SHA256
from engine.core.naming import native_name
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffItem


class ProjectedStuPlan(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.root / "isolated.MCS"
        self.cache = self.root / "source.aglink"
        connection = self.root / "connection.json"
        for path in (self.project, self.cache, connection):
            path.write_bytes(b"isolated")
        self.binding = BindingConfig(hmi_device="设备0", plc_cpu="G2_PLC_1", hmi_mode="online_stu",
            hmi_project_path=str(self.project),
            hmi_options={"connection": str(connection), "aglink_cache": str(self.cache)})
        self.ui = "Siemens_S7plus_1200_1500_Tag.ui"
        old = ["bbbb", "dddd"] + [f"{a}.{b}" for a in ("Static_1", "Static_2[0]", "Static_2[1]")
                                  for b in ("int", "bool", "real")]
        self.edges = [(self.path(s), self.alias(s), i, 1, 2) for i, s in enumerate(old, 5)]
        self.retiring = self.edges[2:]
        self.extra = [("时间", "Time")] + [(f"{a}.{b}", kind)
            for a in ("工艺区", "工艺区数组[0]", "工艺区数组[1]")
            for b, kind in (("设定温度", "Float32"), ("当前温度", "Float32"), ("启动", "Bool"),
                            ("停止", "Bool"), ("报警", "Bool"))]
        self.session = dict(ok=True, engine_family="McgsStu", process_id=200, thread_id=11,
            creation_filetime=500, engine_sha256=ENGINE_SHA256, engineering_delivery_scope_sha256="a"*64,
            project_path=str(self.project), application_project_path=str(self.project), read_only=True)
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("No external commands")))
        self.enterContext(patch.object(s7, "_verify_stu_project"))
        self.enterContext(patch.object(s7, "_manifest", return_value={
            "provenance": {"aglink_cache_sha256": s7._sha(self.cache)}}))
        self.enterContext(patch("engine.adapters.hmi.s7_cache.match_catalog", side_effect=lambda _, paths, m:
                                {p: p.removeprefix("PLC.Blocks.") for p in paths}))
        self.worker = self.enterContext(patch("engine.adapters.hmi.stu_daemon.run_stu", side_effect=self.reply))
        self.change = None

    @staticmethod
    def path(symbol):
        return "PLC.Blocks.数据块_1." + symbol

    def alias(self, symbol):
        return native_name("mcgs_stu", "siemens_s7plus", self.binding.hmi_device, self.path(symbol))

    def preview(self, selected):
        channels = [dict(tag_name=p, var_name=n, vector_index=j, ch_index=j, var_type=k, data_type=1, rw_dir=d)
                    for j, (p, n, _, k, d) in enumerate(self.edges)]
        dev = dict(name=self.binding.hmi_device, is_tag_device=True, ui_path=self.ui, channels=channels,
                   channel_count=len(channels), bound_channel_count=len(channels))
        records = [dict(name=n, native_id=i, index=i, native_type=3 if i < 4 else 1)
                   for i, n in enumerate(("InputSTime", "InputETime", "InputUser1", "InputUser2", "设备0_通讯状态"))]
        records.extend(dict(name=n, native_id=i, index=j, native_type=k, comment="测试注释_温度设定" if i == 13 else "")
                       for j, (_, n, i, k, _) in enumerate(self.edges, 5))
        self.devices = dict(self.session, op="device-catalog", device_count=1, total_device_count=1,
                            devices=[dev], device_doc_dirty=0)
        self.data = dict(self.session, op="data-catalog", offset=0, next_offset=None, data_count=len(records),
                         records=records, data_module_dirty=0)
        self.items = []
        for value, kind in self.extra:
            symbol = "数据块_1." + value
            tag = CanonicalTagIR(canonical_key="tia::" + symbol, symbolic_path=symbol,
                container_kind="global_db", access="RW", canonical_type=kind,
                external_accessible=True, external_writable=True, mcgs_kind=1 if kind == "Bool" else 2)
            self.items.append(DiffItem(canonical_key=tag.canonical_key, symbolic_path=symbol,
                native_channel_path=self.path(value), hmi_var_name=self.alias(value), new_tag=tag))
        stu = StuBridge.from_binding(self.binding, work_dir=self.root)
        stu._last_catalogs = (self.devices, self.data)
        with (patch.object(stu, "catalogs", return_value=stu._last_catalogs),
              patch.object(StuBridge, "from_binding", return_value=stu)):
            return s7.execute_real(self.binding, self.items, dry_run=True, raw_root=self.root,
                                   expected_sha256=s7._sha(self.project), retiring_channels=selected)

    def reply(self, args, *, cwd, **_):
        # Same-path replacements use an unbound selection. Disjoint imports
        # must still validate the full ADD alias, class and direction.
        unbound = "device-s7plus-plan" in args
        if unbound:
            spec = json.loads((cwd / "spec.json").read_bytes())
            self.assertFalse(spec["bind_variables"] or spec["auto_create_variables"])
            self.assertTrue(spec["skip_existing_channels"])
            self.assertEqual(spec["tags"], [dict(tag=i.native_channel_path, rw_dir=2) for i in self.items])
            self.assertEqual(spec["cpu"], self.binding.plc_cpu)
        else:
            self.assertIn("--dry-run", args)
        old = {p: n for p, n, *_ in self.edges}
        rows = [dict(tag=i.native_channel_path, var_name=old.get(i.native_channel_path, "") if unbound
                     else i.hmi_var_name, native_type=i.new_tag.mcgs_kind, data_type=1, rw_dir=2,
                     project_key=self.binding.plc_cpu, native_rw_dir=2,
                     existing_channel=i.native_channel_path in old, create_variable=not unbound)
                for i in self.items]
        selected = {r["tag"] for r in rows}
        errors = [dict(tag=p, var_name=n, reason="existing_channel_type_mismatch" if p in selected
                       else "new_tree_would_orphan_channel") for p, n, *_ in self.retiring]
        plan = dict(self.session, op="device-s7plus-plan", request_id=cwd.name, status="plan_conflicts",
            operation_phase="build_channel_plan", write_attempted=False, tree_published=False, saved=False,
            native_result_may_be_partial=False, apply_available=False, automatic_retry=False,
            persisted_project_key=self.binding.plc_cpu, live_project_key=self.binding.plc_cpu,
            replacement_apply_available=True, publish_disposition="prepared", publish_detached_released=True,
            queue_automatic_retry=False, queue_request_sha256="c"*64, driver_path=self.ui,
            root_aliases={"G2_PLC_1":"PLC"}, aglink_loaded=True, cache_sha256=s7._sha(self.cache),
            device=self.binding.hmi_device, channels_before_count=len(old), existing_channels_preserved=len(old),
            planned_variables_created=0 if unbound else len(rows), selected_count=len(rows),
            planned_channels_added=len(selected - old.keys()), naming_conflicts=errors, unsupported_types=[],
            channels=rows)
        data = deepcopy(self.data)
        if self.change:
            self.change(plan, data)
        if unbound:
            return subprocess.CompletedProcess(args, 2, json.dumps(plan), "")
        stages = {}
        for key, row in (("01_capabilities", dict(self.session, op="capabilities")),
                         ("02_device_catalog_before", self.devices), ("03_data_catalog_before_000000", data),
                         ("04_device_s7plus_plan", plan)):
            path = cwd / (key + ".json")
            path.write_text(json.dumps(row), encoding="utf-8")
            stages[key] = dict(receipt=str(path), ok=True, status=row.get("status"),
                               operation_phase=row.get("operation_phase"))
        report = json.dumps(dict(ok=False, driver=StuBridge.DRIVER, device=self.binding.hmi_device,
                                 dry_run=True, project=str(self.project), stages=stages))
        (cwd / "online_sync_report.json").write_text(report, encoding="utf-8")
        return subprocess.CompletedProcess(args, 1, report, "")

    def test_eight_approved_only_ninth_is_reported(self):
        with self.assertRaises(StuPlanConflict) as error:
            self.preview([c for c in self.retiring if c[2] != 13])
        message = str(error.exception)
        self.assertIn("Static_2[1].int", message)
        self.assertIn("未写入工程", message)
        self.assertNotRegex(message, "Static_1|new_tree_would_orphan_channel|禁止重放")
        self.worker.assert_called_once()

    def test_nine_approved_disjoint_adds_require_fresh_bound_plan(self):
        result = self.preview(self.retiring)
        self.assertTrue(result.receipt["requires_replan"])
        self.assertFalse(result.receipt["committed"])
        self.assertEqual(len(result.details), 16)
        self.assertEqual(len(result.channels), 11)
        self.assertEqual(self.project.read_bytes(), b"isolated")
        with self.assertRaisesRegex(ValueError, "只读预检"):
            s7.execute_real(self.binding, self.items, dry_run=False, raw_root=self.root,
                            expected_sha256=s7._sha(self.project), retiring_channels=self.retiring)
        self.worker.assert_called_once()

    def test_replacing_one_path_keeps_unapproved_survivor_protected(self):
        self.extra.append(("Static_1.int", "Int16"))
        with self.assertRaisesRegex(StuPlanConflict, r"Static_2\[1\].int") as error:
            self.preview([c for c in self.retiring if c[2] != 13])
        self.assertNotIn("Static_1", str(error.exception))
        self.assertTrue(self.preview(self.retiring).receipt["requires_replan"])

    def test_every_prior_channel_may_retire_without_dropping_the_project_key_check(self):
        self.retiring = self.edges
        self.assertTrue(self.preview(self.edges).receipt["requires_replan"])
        with self.assertRaises(StuPlanConflict) as error:
            self.preview(())
        self.assertIn("bbbb", str(error.exception))
        self.assertNotIn("new_tree_would_orphan_channel", str(error.exception))

    def test_f3_l_disjoint_projection_requires_native_publication_proof(self):
        self.change = lambda plan, data: plan.pop("replacement_apply_available")
        with self.assertRaisesRegex(ValueError, "发布"):
            self.preview(self.retiring)

    def test_stale_approval_or_changed_catalog_cannot_be_projected(self):
        path, name, ident, _, direction = self.retiring[-1]
        with self.assertRaisesRegex(StuPlanConflict, "通道身份"):
            self.preview([*self.retiring[:-1], (path, name, ident, 2, direction)])
        self.worker.assert_not_called()
        self.change = lambda plan, data: data["records"][13].update(comment="未复核的修改")
        with self.assertRaisesRegex(StuPlanConflict, "实时库已改变"):
            self.preview(self.retiring)

    def test_approval_never_excuses_bad_add_or_non_retirement_conflict(self):
        for change in (lambda plan, _: plan["channels"][0].update(create_variable=False),
                       lambda plan, _: plan["channels"][0].update(native_type=1),
                       lambda plan, _: plan["naming_conflicts"][0].update(reason="tag_not_found"),
                       lambda plan, _: plan["naming_conflicts"][1].update(var_name="其他变量"),
                       lambda plan, _: plan.update(existing_channels_preserved=10)):
            self.change = change
            with self.subTest(change=change), self.assertRaises((StuPlanConflict, ValueError)):
                self.preview(self.retiring)
