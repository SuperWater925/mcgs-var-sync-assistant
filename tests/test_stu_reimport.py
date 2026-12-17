"""Read-only selector projections and fresh native import plans. No editor RPC."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from engine.adapters.hmi import mcgs_stu_bridge as bridge
from engine.adapters.hmi import mcgs_stu_freetag as ft
from engine.adapters.hmi.mcgs_stu import StuBridge
from engine.adapters.hmi.stu_delete import _verify_reimports
from engine.adapters.hmi.stu_delete_capability import ENGINE_SHA256
from engine.core.naming import native_name
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem, HmiChannelSnapshot
from tests import test_inovance_ifa as ifa


class ReplacementProjection(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project, self.connection, self.cache = [self.root / n for n in
            ("isolated.MCS", "isolated.json", "symbols.aglink")]
        for path in (self.project, self.connection, self.cache):
            path.write_bytes(b"fixture")
        self.binding = BindingConfig(hmi_device="设备0", plc_cpu="G2_PLC_1", hmi_mode="online_stu", hmi_project_path=str(self.project),
            hmi_options={"connection":str(self.connection), "aglink_cache":str(self.cache)})
        self.items = []
        self.old = {}
        self.calls = []
        self.wrong = None
        self.native_direction = 2
        self.parents = ()

    def select(self, symbol, *, previous=None, keep=False, kind="Int16"):
        path = "PLC.Blocks." + symbol
        name = native_name("mcgs_stu", "siemens_s7plus", self.binding.hmi_device, path)
        if previous:
            old_path = "PLC.Blocks." + previous
            old_name = native_name("mcgs_stu", "siemens_s7plus", self.binding.hmi_device, old_path)
            self.old[old_path] = (old_path, old_name, 12 + len(self.old), 1, 2)
            if keep:
                name = old_name
        tag = CanonicalTagIR(canonical_key="tia::" + symbol, symbolic_path=symbol, alias_locked=keep,
                             hmi_var_name=name if keep else "", mcgs_kind=2, canonical_type=kind,
                             container_kind="global_db", comment="原注释", access="RW",
                             external_accessible=True, external_writable=True)
        self.items.append(DiffItem(canonical_key=tag.canonical_key, symbolic_path=symbol, new_tag=tag,
                                   hmi_var_name=name, alias_locked=keep, native_channel_path=path))

    def reply(self, op, **kw):
        self.calls.append(op)
        session = dict(ok=True, op=op, read_only=True, write_attempted=False, engine_family="McgsStu",
            process_id=200, thread_id=11, creation_filetime=500, engine_sha256=ENGINE_SHA256,
            engineering_delivery_scope_sha256="a"*64, project_path=str(self.project),
            application_project_path=str(self.project))
        ui = "Siemens_S7plus_1200_1500_Tag.ui"
        if op == "device-catalog":
            channels = [dict(tag_name=p, var_name=n, vector_index=i, ch_index=i, var_type=k, data_type=1, rw_dir=d)
                        for i, (p, n, _, k, d) in enumerate(self.old.values())]
            dev = dict(name=self.binding.hmi_device, is_tag_device=True, ui_path=ui, channels=channels,
                       channel_count=len(channels), bound_channel_count=len(channels))
            devices = [dict(dev, full_path=[p, dev["name"]], depth=1, parent_name=p)
                       for p in self.parents] or [dev]
            return dict(session, devices=devices, device_doc_dirty=0, device_count=len(devices),
                        total_device_count=len(devices))
        if op == "data-catalog":
            rows = [dict(native_id=id_, name=name, index=i, native_type=k)
                    for i, (_, name, id_, k, _) in enumerate(self.old.values())]
            return dict(session, records=rows, data_count=len(rows), offset=0, next_offset=None, data_module_dirty=0)
        self.assertEqual(op, "device-s7plus-plan")
        self.spec = kw["spec"]
        self.assertFalse(self.spec["bind_variables"] or self.spec["auto_create_variables"])
        self.assertEqual(self.spec["tags"], [dict(tag=i.native_channel_path,
                                                  rw_dir=bridge._tia_direction(i.new_tag)) for i in self.items])
        self.assertEqual(self.spec["cpu"], self.binding.plc_cpu)
        self.assertIs(self.spec["import_all"], False)
        folder = self.root / "request"
        folder.mkdir()
        self.stu.last_evidence = folder
        rows = [dict(tag=t["tag"], native_type=2, data_type=1, rw_dir=t["rw_dir"],
                     native_rw_dir=self.native_direction, project_key=self.binding.plc_cpu,
                     existing_channel=t["tag"] in self.old,
                     create_variable=False, var_name=self.old[t["tag"]][1] if t["tag"] in self.old else "")
                for t in self.spec["tags"]]
        requested = {r["tag"] for r in rows}
        conflicts = [dict(tag=p, var_name=n, reason="existing_channel_type_mismatch" if p in requested
                          else "new_tree_would_orphan_channel") for p,n,*_ in self.old.values()]
        if self.parents:
            session.update(full_path=[self.parents[-1], self.binding.hmi_device])
        plan = dict(session, status="plan_conflicts", request_id=folder.name, automatic_retry=False,
                    persisted_project_key=self.binding.plc_cpu, live_project_key=self.binding.plc_cpu,
                    apply_available=False, replacement_apply_available=True,
                    publish_disposition="prepared", publish_detached_released=True,
                    queue_automatic_retry=False, queue_request_sha256="b"*64, driver_path=ui,
                    cache_sha256=bridge._sha(self.cache), root_aliases={"G2_PLC_1":"PLC"}, aglink_loaded=True,
                    channels_before_count=len(self.old), existing_channels_preserved=len(self.old),
                    planned_variables_created=0, selected_count=len(rows), channels=rows,
                    device=self.binding.hmi_device, saved=False, tree_published=False, native_result_may_be_partial=False,
                    unsupported_types=[], naming_conflicts=conflicts, operation_phase="build_channel_plan")
        if self.wrong:
            self.wrong(plan)
        if plan["status"] == "planned":
            return plan
        (folder / "stdout.json").write_text(json.dumps(plan), encoding="utf-8")
        # The installed CLI returns exit 2 even for a successful read with known conflicts.
        raise RuntimeError("read-only conflict")

    def preview(self, retiring=None):
        retiring = tuple(self.old.values()) if retiring is None else retiring
        self.stu = StuBridge.from_binding(self.binding, runner=self.reply)
        self.stu._connection_sha = None
        manifest = {"provenance":{"aglink_cache_sha256":bridge._sha(self.cache)}}
        mapping = {i.native_channel_path:i.symbolic_path for i in self.items}
        with (patch.object(StuBridge, "from_binding", return_value=self.stu),
              patch.object(bridge, "_verify_stu_project"), patch.object(bridge, "_manifest", return_value=manifest),
              patch("engine.adapters.hmi.s7_cache.match_catalog", return_value=mapping),
              patch("subprocess.Popen", side_effect=AssertionError("no editor or queue"))):
            return bridge.execute_real(self.binding, self.items, dry_run=True, raw_root=self.root,
                               expected_sha256=bridge._sha(self.project), retiring_channels=retiring)

    def test_native_array_retype_keep_alias_and_add_share_one_unbound_plan(self):
        self.select("DB.组[0].int", previous="DB.组[0].int")
        self.select("DB.组[1].real", previous="DB.组[1].real", kind="Float32")
        self.select("DB.改名", previous="DB.旧名", keep=True)
        self.select("DB.级联", previous="DB.级联前")
        self.select("DB.增加")
        output = self.preview()
        self.assertEqual(output.accepted_ids, {i.item_id for i in self.items})
        self.assertTrue(output.receipt["requires_replan"] and output.receipt["preflight_passed"])
        self.assertFalse(output.receipt["committed"] or output.receipt["project_closed"])
        self.assertEqual(self.calls, ["device-catalog", "data-catalog", "device-s7plus-plan"])
        scripts = bridge._skill_root() / "scripts"
        if (scripts / "stu_native_client.py").exists():
            # Parse the actual wire options without opening a connection.
            program = ("import sys,json;sys.path.insert(0,sys.argv[1]);"
                       "import stu_native_client as c;"
                       "c.validate_device_s7plus_options(json.load(sys.stdin),importing=False)")
            subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", program, str(scripts)],
                check=True, input=json.dumps(self.spec), capture_output=True, encoding="utf-8",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), cwd=self.root)

    def test_f3_l_project_key_and_preparation_required_even_for_approved_conflicts(self):
        self.select("DB.New", previous="DB.Old", keep=True)
        for field, value in (("persisted_project_key", None), ("persisted_project_key", ""),
                             ("persisted_project_key", "peer"), ("live_project_key", "peer"),
                             ("apply_available", True), ("replacement_apply_available", False),
                             ("publish_disposition", "failed"), ("publish_detached_released", False),
                             ("publish_cache_release_error", "failed")):
            self.calls.clear()
            self.wrong = lambda plan: plan.update({field: value})
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, "工程键|发布"):
                self.preview()
            self.assertEqual(self.calls, ["device-catalog", "data-catalog", "device-s7plus-plan"])
            self.assertEqual(self.project.read_bytes(), b"fixture")
            (self.root / "request/stdout.json").unlink()
            (self.root / "request").rmdir()

    def test_n11_existing_ro_target_rw_requires_native_write_before_detach(self):
        self.select("DB.A", previous="DB.A", keep=True)
        path, = self.old
        self.old[path] = (*self.old[path][:3], 2, 0)
        self.native_direction = 0
        with self.assertRaisesRegex(ValueError, "方向"):
            self.preview()
        self.assertEqual(self.spec["tags"], [{"tag": path, "rw_dir": 2}])
        self.assertIs(self.spec["skip_existing_channels"], False)
        self.assertEqual(self.calls, ["device-catalog", "data-catalog", "device-s7plus-plan"])
        self.assertEqual(self.project.read_bytes(), b"fixture")

    def test_n11_existing_ro_can_project_rw_when_native_supports_it(self):
        self.select("DB.A", previous="DB.A", keep=True)
        path, = self.old
        self.old[path] = (*self.old[path][:3], 2, 0)
        result = self.preview()
        self.assertTrue(result.receipt["preflight_passed"])
        self.assertEqual(self.spec["tags"], [{"tag": path, "rw_dir": 2}])
        self.assertIs(self.spec["skip_existing_channels"], False)
        self.assertEqual(self.old[path][-1], 0)

    def test_n11_new_path_keeps_alias_and_narrows_rw_to_ro(self):
        self.select("DB.New", previous="DB.Old", keep=True)
        item, = self.items
        self.items = [replace(item, new_tag=replace(item.new_tag, access="RO", external_writable=False))]
        result = self.preview()
        self.assertEqual(result.accepted_ids, {item.item_id})
        self.assertTrue(result.receipt["preflight_passed"])
        self.assertEqual(self.spec["tags"], [{"tag": "PLC.Blocks.DB.New", "rw_dir": 0}])
        self.assertEqual(item.hmi_var_name, self.old["PLC.Blocks.DB.Old"][1])

    def test_f3_m_sync_command_carries_segmented_path_before_and_after_pinning(self):
        for path in (["PLC"], ["COM2", "PLC"], ["COM2/PLC"]):
            binding = replace(self.binding, hmi_device=path[-1],
                              hmi_options=dict(self.binding.hmi_options, full_path=path))
            stu = StuBridge.from_binding(binding, runner=self.reply)
            for dry_run in (True, False):
                if not dry_run:
                    stu._pin_device_path(dict(name=path[-1], full_path=path))
                argv = stu.build_command(stu.SYNC, self.root, dry_run=dry_run)
                self.assertIn("--device=" + "/".join(path), argv)
                arg, = [a for a in argv if a.startswith("--stu-device-path=")]
                self.assertEqual(json.loads(arg.split("=", 1)[1]), path)

    def test_n20_replacement_uses_exact_parent_and_rejects_wrong_receipt(self):
        self.parents = ("COM1", "COM2")
        path = ["COM2", self.binding.hmi_device]
        self.binding = replace(self.binding, hmi_options=dict(self.binding.hmi_options, full_path=path))
        self.select("DB.A", previous="DB.A")
        self.wrong = lambda plan: plan.update(full_path=["COM1", self.binding.hmi_device])
        with self.assertRaisesRegex(ValueError, "设备"):
            self.preview()
        self.assertEqual(self.spec["full_path"], path)
        self.assertEqual(self.spec["device"], "/".join(path))
        self.assertEqual(self.calls, ["device-catalog", "data-catalog", "device-s7plus-plan"])

    def test_native_plan_uses_warm_direct_cli_and_original_request_id(self):
        self.select("DB.值", previous="DB.值")
        self.preview()
        receipt = json.loads((self.root / "request/stdout.json").read_bytes())
        stu = StuBridge.from_binding(self.binding, work_dir=self.root)
        script = self.root / "run.ps1"
        script.touch()
        stu.SCRIPT = script

        def exchange(op, timeout, *, cwd, args, env):
            self.assertEqual(op, "run")
            self.assertEqual(args[:6], ["native-engineering", "--family", "stu", "--connection",
                                        str(self.connection), "device-s7plus-plan"])
            req_id = args[args.index("--id")+1]
            self.assertEqual(req_id, Path(cwd).name)
            self.assertEqual(json.loads(Path(args[args.index("--spec")+1]).read_bytes()), self.spec)
            return dict(returncode=2, stdout=json.dumps(dict(receipt, request_id=req_id)), stderr="")

        with (patch("engine.adapters.hmi.stu_daemon._get") as get,
              patch("subprocess.Popen", side_effect=AssertionError("no external CLI"))):
            get.return_value.exchange.side_effect = exchange
            plan = bridge._replacement_plan(stu, self.spec["tags"], bridge._sha(self.project))
            get.return_value.exchange.assert_called_once()
            self.assertEqual(plan["status"], "plan_conflicts")
            self.assertEqual(plan["request_id"], stu.last_evidence.name)

    def test_never_free_unrelated_or_stale_name(self):
        self.select("DB.新名", previous="DB.旧名", keep=True)
        (p,n,i,k,d), = self.old.values()
        for retiring in ((), ((p,n,i+1,k,d),), ((p,n,i,k,0),), ((p,n,i,2,d),)):
            with self.subTest(retiring=retiring), self.assertRaisesRegex(ValueError, "冲突"):
                self.preview(retiring)
        self.assertNotIn("device-s7plus-plan", self.calls)

    def test_unapproved_conflict_alias_or_receipt_anomaly_cannot_defer(self):
        self.select("DB.值", previous="DB.值")
        changes = (lambda p: p.update(request_id="elsewhere"), lambda p: p.update(write_attempted=True),
                   lambda p: p["naming_conflicts"][0].update(reason="tag_not_found"),
                   lambda p: p["naming_conflicts"][0].update(var_name="未选变量"),
                   lambda p: p["channels"][0].update(native_type=1),
                   lambda p: p["channels"][0].update(rw_dir=0),
                   lambda p: p["channels"][0].update(project_key="Peer"),
                   lambda p: p["channels"][0].update(native_rw_dir=True),
                   lambda p: p["channels"][0].pop("native_rw_dir"),
                   lambda p: p["channels"][0].pop("project_key"),
                   lambda p: p.update(process_id=4), lambda p: p.update(root_aliases={"G2_PLC_1":"CPU"}),
                   lambda p: p.update(unsupported_types=["unsupported"]))
        for i, self.wrong in enumerate(changes):
            with self.subTest(i=i), self.assertRaises((RuntimeError, ValueError)):
                self.preview()
            (self.root / "request/stdout.json").unlink()
            (self.root / "request").rmdir()

    def test_verified_v2_save_proof_required_for_reimport(self):
        saved = dict(engine_sha256=ENGINE_SHA256, ids_reindexed=False, channel_obj_ids_verified=True)
        info = {}
        bridge._add_save_proof(saved, info)
        self.assertEqual(info, dict(ids_reindexed=False, channel_obj_ids_verified=True))
        for changes in (dict(channel_obj_ids_verified=False), dict(ids_reindexed=0),
                        dict(ids_reindexed=True, post_save_compile_ran=True, post_save_compile_verified=True,
                             post_save_compile_errors=0)):
            with self.assertRaises(ValueError):
                bridge._add_save_proof(dict(saved, **changes), {})


class ReimportCommentReadback(TestCase):
    """Final disk verification in a mixed ADD and retained-ID retype batch."""

    def check_batch(self, wanted, disk, *, accepted=True, **changes):
        for platform, path in (("tia_portal", "PLC.Blocks.DB.温度"),
                               ("inovance_ifa", "Application.GVL.温度")):
            with self.subTest(platform=platform, disk=disk):
                tag = CanonicalTagIR(canonical_key=platform + "::温度", platform=platform,
                    hmi_channel_path=path, hmi_var_name="温度", hmi_var_id=7, mcgs_kind=2, rw_dir=2,
                    canonical_type="Int32", access="RW", comment=wanted, comment_available=True)
                edit = DiffItem(item_id="retype", canonical_key=tag.canonical_key, action=DiffAction.UPDATE_TYPE,
                    native_channel_path=path, hmi_var_name="温度", old_tag=replace(tag, canonical_type="Int16"),
                    new_tag=tag)
                extra = [DiffItem(item_id="new", action=DiffAction.ADD, hmi_var_name="新增"),
                         replace(edit, action=DiffAction.ADD, old_tag=None)]
                saved = HmiChannelSnapshot(hmi_channel_path=path, hmi_var_name="温度", hmi_var_id=7,
                    mcgs_kind=2, rw_dir=2, canonical_type="Int32", comment=disk)
                tail = bridge.RealExecution([], [CanonicalTagIR(canonical_key="new"), tag], [],
                    [dict(item_id="retype")], dict(channel_obj_ids_verified=True, ids_reindexed=False))
                def verify():
                    _verify_reimports(extra, {"retype": edit}, tail, [replace(saved, **changes)], {},
                                      {"温度": (7, 5, 2)})
                if accepted:
                    verify()
                    self.assertTrue(tail.details[0]["variable_reused"])
                else:
                    with self.assertRaisesRegex(ValueError, "重导通道"):
                        verify()

    def test_native_line_ending_and_outer_space_match_plc(self):
        self.check_batch("上限\n下限", "  上限\r\n下限  ")
        self.check_batch("上限\n下限", "上限\r下限")
        self.check_batch("", " \r\n ")

    def test_missing_comment_is_not_an_empty_comment_and_identity_must_match(self):
        self.check_batch("", None, accepted=False)
        self.check_batch("上限", "另一个值", accepted=False)
        self.check_batch("上限", " 上限 ", hmi_var_id=8, accepted=False)
        self.check_batch("上限", " 上限 ", canonical_type="Float32", accepted=False)


class FreeTagReimport(TestCase):
    def test_disjoint_add_projects_only_exact_selected_old_bindings(self):
        f = ifa.OnlineContractTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.populate()
        old = f.item.symbolic_path + "_retired"
        f.rows[0].update(tag_name=old, var_name="旧变量")
        f.records[0].update(name="旧变量")
        retiring = (old, "旧变量", 7, 1, 2)

        def preview(*edges):
            return f.bridge.execute_online(f.binding, [f.item], retiring_channels=edges, **f.args)

        without_removal = preview()
        self.assertFalse(without_removal.receipt["requires_replan"])
        for approval in (((old, "旧变量", 8, 1, 2),), ((old, "旧变量", 7, 1, 0),)):
            with self.subTest(edges=approval), self.assertRaisesRegex(bridge.StuPlanConflict, "身份已改变"):
                preview(*approval)
        plan = preview(retiring)
        self.assertTrue(plan.receipt["requires_replan"])
        self.assertFalse(plan.receipt["committed"])
        f.rows.append(dict(f.rows[0], vector_index=1, ch_index=1, tag_name=old + "_2", var_name="未选变量"))
        f.records.append(dict(f.records[0], native_id=9, index=1, name="未选变量"))
        self.assertTrue(preview(retiring).receipt["requires_replan"])
        self.assertEqual(f.rows[1]["var_name"], "未选变量")
        self.assertFalse({"sync", "project-save"} & set(f.calls))

    def test_retype_frees_only_approved_variable_and_channel_for_preview(self):
        f = ifa.OnlineContractTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.populate()
        f.rows[0].update(data_type=3, var_type=2)
        f.records[0]["native_type"] = 2
        retiring = [(f.item.symbolic_path, f.item.hmi_var_name, 7, 2, 2)]
        result = f.bridge.execute_online(f.binding, [f.item], retiring_channels=retiring, **f.args)
        self.assertTrue(result.receipt["requires_replan"])
        self.assertEqual(f.calls, ["device-catalog", "data-catalog"])
        with self.assertRaisesRegex(ValueError, "冲突"):
            f.bridge.execute_online(f.binding, [f.item], **f.args)
        self.assertNotIn("sync", f.calls)
        f.rows, f.records = [], []
        f.identity.update(engine_sha256=ENGINE_SHA256)
        f.item.new_tag = replace(f.item.new_tag, comment="回读注释", comment_available=True)
        def with_comment(argv, *, cwd):
            result = f.reply(argv, cwd=cwd)
            if f.calls[-1] == "sync":
                f.records[0]["comment"] = f.item.new_tag.comment
            if f.calls[-1] == "project-save":
                result.update(channel_obj_ids_verified=True, ids_reindexed=False)
            return result
        f.bridge.runner = with_comment
        written = f.commit()
        self.assertTrue(written.receipt["committed"])
        self.assertTrue(written.receipt["channel_obj_ids_verified"])
        self.assertFalse(written.receipt["ids_reindexed"])
        self.assertEqual(written.receipt["comment_edits"], 0)
        self.assertEqual(written.channels[0].comment, "回读注释")
        self.assertEqual(f.calls.count("sync"), 1)
        self.assertEqual(f.calls.count("project-save"), 1)

    def test_native_rw_cannot_silently_claim_direction_override(self):
        f = ifa.OnlineContractTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        item = replace(f.item, new_tag=replace(f.item.new_tag, access="RO", external_writable=False))
        xml = [dict(f.leaf, rw_dir=0)]
        spec, = ft._selected([item], xml, online=True)
        self.assertEqual(spec["rw_dir"], 0)
        for variation in (dict(rw_dir=0), dict(external_writable=True), dict(external_writable=None)):
            candidate, = ft._selected([replace(item, new_tag=replace(item.new_tag, **variation))], xml, online=True)
            self.assertEqual(candidate["rw_dir"], 0)
        with self.assertRaisesRegex(ValueError, "方向"):
            ft._selected([replace(item, new_tag=replace(item.new_tag, rw_dir=2))], xml, online=True)
