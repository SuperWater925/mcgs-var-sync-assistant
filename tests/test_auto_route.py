"""Route discovery tests never enumerate running editors or invoke a live CLI."""
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from engine.adapters.hmi import auto_route as route, readonly_inventory as inventory
from engine.adapters.hmi.mcgs_pro_bridge import ProBridge
from engine.adapters.hmi.mcgs_stu_bridge import _skill_root
from engine.core.hmi_reference_scanner import VariableReferenceReport
from engine.core.reconciler import ReconcileAction, reconcile
from engine.ir.models import BindingConfig, CanonicalTagIR


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.root / "现场.MCS"
        self.project.write_bytes(b"test target")
        self.binding = BindingConfig(hmi_device="设备0", hmi_project_path=str(self.project))
        self.processes = self.enterContext(patch.object(route, "_stu_processes", return_value={}))
        self.transport, self.owner_query = route._ps, route._peer_has_handle
        self.cli = self.enterContext(patch.object(route, "_ps", side_effect=self.receipt))
        self.pro_processes = self.enterContext(patch.object(route, "_pro_processes", return_value={}))
        self.pro = self.enterContext(patch.object(ProBridge, "from_binding"))
        self.release = self.enterContext(patch.object(route, "_released", return_value=True))
        self.peer = self.enterContext(patch.object(route, "_peer_has_handle", return_value=False))
        self.opened = {}

    def connect(self, pid, path, created=1234):
        self.opened[pid] = path
        self.processes.return_value[pid] = created

    def receipt(self, work, cli, *args):
        self.assertTrue(Path(work).is_relative_to(self.root))
        if cli == "turnkey":
            pid = int(args[4])
            self.assertEqual(args, ("prepare-online", "--family", "stu", "--pid", str(pid), "--no-download"))
            return dict(status="connected", family="stu", project_written=False,
                        target=dict(pid=pid, creation_filetime=self.processes.return_value[pid],
                                    editor=str(self.root / "McgsSetStu.exe")))
        self.assertEqual(cli, "native-engineering")
        self.assertEqual(args[:3], ("--family", "stu", "--connection"))
        self.assertEqual(args[4:8], ("inspect", "--project", str(self.project), "--id"))
        target = json.loads(Path(args[3]).read_bytes())["target"]
        actual = str(self.opened[target["pid"]])
        return dict(op="inspect", engine_family="McgsStu", ok=True, read_only=True,
                    process_id=target["pid"], creation_filetime=target["creation_filetime"],
                    project_path=actual, application_project_path=actual, request_id=args[-1])

    def resolve(self, **changes):
        return route.resolve_route(replace(self.binding, **changes), self.root)

    def test_auto_uses_file_when_closed_online_rejects_and_offline_never_attaches(self):
        self.assertEqual(self.resolve().hmi_mode, "offline_mcs")
        with self.assertRaisesRegex(ValueError, "打开"):
            self.resolve(hmi_mode="online_stu")
        self.processes.reset_mock()
        self.assertEqual(self.resolve(hmi_mode="offline_mcs").hmi_mode, "offline_mcs")
        self.processes.assert_not_called()
        self.cli.assert_not_called()

    def test_lock_sidecar_and_actual_share_violation_block_offline_routes(self):
        sidecar = self.project.with_suffix(".ldb")
        sidecar.write_bytes(b"existing lock")
        for mode in ("auto", "offline_mcs"):
            with self.assertRaisesRegex(ValueError, route._BUSY):
                self.resolve(hmi_mode=mode)
        self.assertEqual(sidecar.read_bytes(), b"existing lock")
        self.release.assert_not_called()
        sidecar.unlink()
        self.release.return_value = False
        with self.assertRaisesRegex(ValueError, "占用"):
            self.resolve()
        if sys.platform == "win32":
            from engine.adapters.hmi.mcgs_stu_bridge import _released
            self.release.side_effect = _released
            with self.project.open("rb"), self.assertRaisesRegex(ValueError, "占用"):
                self.resolve(hmi_mode="offline_mcs")
            self.assertEqual(self.resolve(hmi_mode="offline_mcs").hmi_mode, "offline_mcs")

    def test_exact_open_project_preferred_over_sidecar_and_cache_revalidated(self):
        self.project.with_suffix(".ldb").touch()
        self.connect(41, self.root / "别的.MCS")
        self.connect(42, self.project)
        auto = self.resolve()
        self.assertEqual(auto.hmi_mode, "online_stu")
        connection = auto.hmi_options["connection"]
        self.assertEqual(json.loads(Path(connection).read_bytes())["target"]["pid"], 42)
        self.assertEqual(self.binding.hmi_options, {})
        self.cli.reset_mock()
        second = self.resolve(hmi_mode="online_stu")
        self.assertEqual(second.hmi_options["connection"], connection)
        self.assertEqual([c.args[1] for c in self.cli.call_args_list], ["native-engineering"])
        self.assertEqual(self.cli.call_args.args[5], connection)
        self.peer.assert_called_once_with(self.project, {41})
        self.opened[42] = self.root / "切换工程.MCS"
        with self.assertRaisesRegex(ValueError, "占用"):
            self.resolve()
        self.release.assert_not_called()

    def test_same_run_pinned_reuse_never_dispatches_another_tool(self):
        self.connect(20, self.root / "无工程.MCS")
        self.connect(42, self.project)
        chosen = self.resolve()
        path = Path(chosen.hmi_options["connection"])
        data = path.read_bytes()
        digest = sha256(data).hexdigest()
        self.cli.reset_mock()
        checked = route.verify_stu_reuse(chosen, self.root, digest)
        self.assertIs(checked, chosen)
        path.write_bytes(data + b"\n")
        for sha in (digest, sha256(path.read_bytes()).hexdigest()):
            with self.assertRaisesRegex(ValueError, "身份变化"):
                route.verify_stu_reuse(chosen, self.root, sha)
        path.write_bytes(data)
        self.peer.return_value = True
        with self.assertRaisesRegex(ValueError, "其他实例"):
            route.verify_stu_reuse(chosen, self.root, digest)
        self.peer.return_value = False
        self.connect(11, self.project)
        self.assertEqual(route.verify_stu_reuse(chosen, self.root, digest), chosen)
        del self.processes.return_value[11]
        self.connect(42, self.project, created=3456)
        with self.assertRaisesRegex(ValueError, "身份变化"):
            route.verify_stu_reuse(chosen, self.root, digest)
        self.cli.assert_not_called()

    def test_changed_roster_or_new_project_handle_forces_duplicate_check(self):
        self.connect(40, self.root / "其他.MCS")
        self.connect(42, self.project)
        self.resolve()
        self.opened[40] = self.project
        self.peer.return_value = True
        self.cli.reset_mock()
        with self.assertRaisesRegex(ValueError, "多个"):
            self.resolve()
        ids = [json.loads(Path(call.args[5]).read_bytes())["target"]["pid"] for call in self.cli.call_args_list]
        self.assertEqual(ids, [42, 40])
        self.peer.return_value = False
        self.opened[40] = self.root / "其他.MCS"
        self.resolve()
        self.connect(43, self.project)
        with self.assertRaisesRegex(ValueError, "多个"):
            self.resolve()

    def test_inspect_in_isolated_python_without_powershell(self):
        args = ("native-engineering", "--family", "stu", "--connection", str(self.root / "c.json"),
                "inspect", "--project", str(self.project), "--id", "inspect-000")
        with patch.object(route, "run_json", return_value={"ok": True}) as run, \
                patch.object(route, "_prepare_ps", side_effect=AssertionError("pwsh")):
            self.assertEqual(self.transport(self.root, *args), {"ok": True})
        argv = run.call_args.args[0]
        self.assertEqual(run.call_args.kwargs["cwd"], self.root)
        self.assertEqual(argv[:5], [sys.executable, "-I", "-B", "-X", "utf8"])
        self.assertEqual(argv[-len(args):], list(args))
        self.assertFalse(any(Path(part).name in ("pwsh", "pwsh.exe") for part in argv))

    def test_empty_instance_fails_once_then_target_is_probed_first(self):
        self.connect(20, "")
        self.connect(42, self.project)
        inspected = []

        def cli(work, command, *args):
            if command == "native-engineering":
                pid = json.loads(Path(args[3]).read_bytes())["target"]["pid"]
                inspected.append(pid)
                if pid == 20:
                    raise RuntimeError("未打开工程")
            return self.receipt(work, command, *args)

        self.cli.side_effect = cli
        self.resolve()
        self.resolve()
        self.assertEqual(inspected, [20, 42, 42])

    def test_file_ownership_query_checks_only_isolated_copy(self):
        self.assertFalse(self.owner_query(self.project, set()))
        with self.project.open("rb"):
            self.assertTrue(self.owner_query(self.project, {os.getpid()}))
            if sys.platform == "win32":
                self.assertFalse(self.owner_query(self.project, {0x7fffffff}))

    def test_explicit_connection_is_pinned_to_process_start_and_project(self):
        self.connect(41, self.project)
        connection = self.resolve().hmi_options
        self.cli.reset_mock()
        self.assertEqual(self.resolve(hmi_options=connection).hmi_mode, "online_stu")
        self.cli.assert_called_once()
        self.connect(41, self.project, created=999)
        self.cli.reset_mock()
        with self.assertRaisesRegex(ValueError, "打开"):
            self.resolve(hmi_options=connection, hmi_mode="online_stu")
        self.cli.assert_not_called()
        self.assertNotEqual(self.resolve().hmi_options, connection)

    def test_two_confirmed_instances_block_rather_than_choose_first(self):
        self.connect(21, self.project)
        self.connect(22, self.project)
        with self.assertRaisesRegex(ValueError, "多个"):
            self.resolve()
        self.release.assert_not_called()

    def test_unverified_inspect_receipts_never_select_online(self):
        self.connect(21, self.project)
        for bad in (dict(request_id="other"), dict(ok=False), dict(read_only=False),
                    dict(process_id=22), dict(creation_filetime=8), dict(application_project_path=""),
                    dict(native_outcome_unknown=True), dict(write_attempted=True)):
            def invalid(*args):
                report = self.receipt(*args)
                return dict(report, **bad) if report.get("op") == "inspect" else report
            self.cli.side_effect = invalid
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "打开"):
                self.resolve(hmi_mode="online_stu")

    def test_pro_scope_native_identity_and_offline_fallback(self):
        project = self.root / "现场.MCP"
        project.write_bytes(b"Pro")
        self.binding = BindingConfig(hmi_device="设备0", hmi_platform="mcgs_pro", hmi_project_path=str(project))
        self.assertEqual(self.resolve().hmi_mode, "offline_mcp")
        with self.assertRaisesRegex(ValueError, "打开"):
            self.resolve(hmi_mode="online_pro")
        self.pro.assert_not_called()
        scope = self.root / "p.scope.json"
        scope.write_text("{}")
        conn = self.root / "pro.json"
        target = dict(pid=33, creation_filetime=555, editor=str(self.root / "McgsSetPro.exe"))
        conn.write_text(json.dumps(dict(family="pro", status="connected", target=target,
                                        scope_config=str(scope), scope_sha256="a" * 64)))
        opts = {"connection": str(conn)}
        self.pro.return_value.project = project
        self.pro.return_value.editor = dict(process_id=33, creation_filetime=555)
        self.assertEqual(self.resolve(hmi_options=opts).hmi_mode, "online_pro")
        self.pro.return_value.catalog.assert_called_once()
        self.pro.return_value.editor["creation_filetime"] += 1
        with self.assertRaisesRegex(ValueError, "PID"):
            self.resolve(hmi_options=opts, hmi_mode="online_pro")
        project.with_suffix(".ldb").touch()
        with self.assertRaisesRegex(ValueError, "占用"):
            self.resolve(hmi_options=opts)

    def test_invalid_target_and_readonly_driver_never_discover_processes(self):
        for changes in (dict(hmi_project_path=r"\\server\public\p.MCS"), dict(plc_platform="tabular_plc"),
                        dict(hmi_project_path=str(self.root / "missing.MCS"))):
            with self.assertRaises((ValueError, FileNotFoundError)):
                self.resolve(**changes)
        self.processes.assert_not_called()
        self.cli.assert_not_called()

    def test_installed_argparse_definitions_accept_both_commands_without_dispatch(self):
        scripts = _skill_root() / "scripts"
        if not (scripts / "turnkey.py").is_file():
            # The command/receipt tests above also cover machines without the optional skill.
            return
        self.connect(31, self.project)
        self.resolve()
        # Compile only argument declarations. Neither CLI entry point is called.
        code = """
import ast, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import turnkey, stu_native_client
for module, argv in [(turnkey, sys.argv[2:8]), (stu_native_client, sys.argv[8:])]:
    source = Path(module.__file__).read_text(encoding='utf-8-sig')
    main = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == 'main')
    end = next(i for i, n in enumerate(main.body) if isinstance(n, ast.Assign)
               and isinstance(n.value, ast.Call) and getattr(n.value.func, 'attr', '') == 'parse_args')
    ns = vars(module).copy()
    exec(compile(ast.Module(body=main.body[:end], type_ignores=[]), module.__file__, 'exec'), ns)
    ns['parser'].parse_args(argv)
"""
        prepare, inspect = self.cli.call_args_list
        subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(scripts),
                        *prepare.args[2:], *inspect.args[4:]], cwd=self.root, check=True, timeout=10,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


class ProDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.target = self.work / "selected.MCP"
        self.target.write_bytes(b"Pro")
        self.lock = self.target.with_suffix(".ldb")
        self.lock.write_bytes(b"busy")
        self.binding = BindingConfig(hmi_device="设备0", hmi_platform="mcgs_pro", hmi_project_path=str(self.target))
        self.running = {41: 1234}
        self.opened = {41: self.target}
        self.discover_pro = route._pro_processes
        self.enumerate = self.enterContext(patch.object(route, "_pro_processes", return_value=self.running))
        self.prepare = self.enterContext(patch.object(route, "_ps", side_effect=self.receipt))
        self.catalog = self.enterContext(patch.object(ProBridge, "_run", autospec=True, side_effect=self.report))
        self.enterContext(patch.object(route, "_stu_processes", side_effect=AssertionError("no Stu")))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("no native tools")))

    def receipt(self, work, *args):
        self.assertEqual(work, self.work / "connections")
        pid = int(args[-2])
        self.assertEqual(args, ("turnkey", "prepare-online", "--family", "pro", "--pid", str(pid), "--no-download"))
        scope = self.work / f"{pid}.json"
        scope.write_text(json.dumps({"pid": pid}))
        return dict(family="pro", status="connected", scope_config=str(scope),
                    scope_sha256=sha256(scope.read_bytes()).hexdigest(), project_written=False,
                    target=dict(pid=pid, creation_filetime=self.running[pid], editor=str(self.work / "McgsSetPro.exe")))

    def report(self, client, command):
        self.assertEqual(command, "catalog")
        pid = json.loads(client.scope.read_bytes())["pid"]
        editor = dict(process_id=pid, creation_filetime=self.running[pid], native_thread_id=1,
                      engine_sha256="a"*64, editor_image_sha256="b"*64, bridge_bootstrap_scope_sha256="c"*64)
        return dict(ok=True, scope_sha256=client.pin, project=str(self.opened[pid]), editor=editor,
                    project_sha256_before=client.expected_sha, project_sha256_after=client.expected_sha,
                    channels={}, variables={}, cpu="CPU",
                    target=dict(path=[client.device], uid="Siemens_S7plus_1200_1500_Tag.ui"))

    def resolve(self, mode="auto", **opts):
        return route.resolve_route(replace(self.binding, hmi_mode=mode, hmi_options=opts), self.work)

    def test_worker_reports_different_project_as_no_match(self):
        self.catalog.side_effect = RuntimeError("PRO_OTHER_PROJECT")
        self.assertIsNone(route._online_pro(self.binding, Path(self.binding.hmi_project_path),
                                             self.work / "connections"))

    def test_single_process_reuses_receipt_but_always_checks_current_document(self):
        cfg = self.resolve()
        self.assertEqual(cfg.hmi_mode, "online_pro")
        self.assertEqual(self.binding.hmi_options, {})
        self.assertEqual(self.resolve("online_pro"), cfg)
        self.prepare.assert_called_once()
        self.assertEqual(self.catalog.call_count, 2)
        self.opened[41] = self.target.parent / "other" / self.target.name
        with self.assertRaisesRegex(ValueError, "占用.*McgsPro"):
            self.resolve()
        self.assertEqual(self.lock.read_bytes(), b"busy")

    def test_explicit_adapter_without_scope_discovers_before_reading(self):
        from engine.adapters.hmi.mcgs_pro import McgsProAdapter
        client = McgsProAdapter(self.work)
        self.assertEqual(client.snapshot(replace(self.binding, hmi_mode="online_pro")), [])
        self.prepare.assert_called_once()
        self.assertEqual(self.catalog.call_count, 2)

    def test_unique_match_cannot_hide_unresolved_pro_instance(self):
        self.running[42] = 4321
        def check(client, command):
            if json.loads(client.scope.read_bytes())["pid"] == 42:
                raise PermissionError("Access denied")
            return self.report(client, command)
        self.catalog.side_effect = check
        for mode in ("auto", "online_pro"):
            with self.assertRaisesRegex(route._AmbiguousProject, "未决.*42.*权限不足"):
                self.resolve(mode)

    def test_multiple_instances_select_only_matching_document_and_block_duplicates(self):
        self.running[42] = 4321
        self.opened.update({41: self.target.parent / "other" / self.target.name, 42: self.target})
        selected = self.resolve()
        conn = Path(selected.hmi_options["connection"])
        self.assertEqual(json.loads(conn.read_bytes())["target"]["pid"], 42)
        self.opened[41] = self.target
        for mode in ("online_pro", "auto"):
            with self.assertRaisesRegex(route._AmbiguousProject, "多个 McgsPro"):
                self.resolve(mode)
        self.assertEqual(self.prepare.call_count, 2)

    def test_explicit_scope_or_connection_does_not_discover(self):
        opts = self.resolve().hmi_options
        self.enumerate.reset_mock()
        self.prepare.reset_mock()
        self.assertEqual(self.resolve("online_pro", connection=opts["connection"]).hmi_options, opts)
        scope = {k: opts[k] for k in ("scope_config", "scope_sha256")}
        self.assertEqual(self.resolve(**scope).hmi_mode, "online_pro")
        with self.assertRaisesRegex(ValueError, "不一致"):
            self.resolve("online_pro", connection=opts["connection"], scope_sha256="f"*64)
        self.enumerate.assert_not_called()
        self.prepare.assert_not_called()

    def test_denial_or_broken_bridge_does_not_offer_mode_loop(self):
        for exc, hint in ((PermissionError("Access is denied"), "权限不足"), (RuntimeError("服务不可用"), "服务不可用")):
            self.prepare.side_effect = exc
            for mode in ("online_pro", "auto"):
                with self.assertRaisesRegex(ValueError, "McgsPro.*" + hint) as caught:
                    self.resolve(mode)
                self.assertNotIn("自动选择", str(caught.exception))
        self.enumerate.side_effect = PermissionError("denied")
        with self.assertRaisesRegex(ValueError, "权限不足"):
            self.resolve("online_pro")
        self.catalog.assert_not_called()

    def test_changed_receipt_identity_or_scope_is_never_admitted(self):
        data = self.receipt(self.work / "connections", "turnkey", "prepare-online", "--family", "pro",
                            "--pid", "41", "--no-download")
        for changes in (dict(target=dict(data["target"], pid=42)), dict(scope_sha256="0"*64),
                        dict(scope_config=None), dict(project_written=True), dict(family="stu")):
            self.prepare.side_effect = None
            self.prepare.return_value = dict(data, **changes)
            with self.assertRaisesRegex(ValueError, "McgsPro"):
                self.resolve("online_pro")
        self.catalog.assert_not_called()

    def test_pid_reuse_after_catalog_is_rejected(self):
        self.enumerate.side_effect = [dict(self.running), {41: 9999}]
        with self.assertRaisesRegex(ValueError, "进程已变化"):
            self.resolve("online_pro")

    def test_closed_and_offline_only_routes(self):
        self.running.clear()
        self.lock.unlink()
        with patch.object(route, "_released", return_value=True):
            self.assertEqual(self.resolve("offline_mcp").hmi_mode, "offline_mcp")
            self.enumerate.assert_not_called()
            self.assertEqual(self.resolve().hmi_mode, "offline_mcp")
            with self.assertRaisesRegex(ValueError, "未检测到 McgsPro"):
                self.resolve("online_pro")
        self.prepare.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Win32 Toolhelp mock")
    def test_process_names_limited_rights_filetime_and_handle_release(self):
        import ctypes as ct
        from engine.core.orchestrator import _stu_processes
        # Patch the API factory itself. No Windows process snapshot is taken.
        for discover, pid in ((self.discover_pro, 41), (_stu_processes, 42)):
            api = Mock()
            api.CreateToolhelp32Snapshot.return_value = 40
            api.OpenProcess.return_value = 52
            rows = iter(((41, "MCGSSetPRO.exe"), (42, "McgsSetStu.exe"), (43, "other.exe")))

            def advance(handle, pointer):
                row = next(rows, None)
                if row is None:
                    return False
                pointer._obj.pid, pointer._obj.name = row
                return True

            def times(handle, created, *unused):
                created._obj.dwLowDateTime, created._obj.dwHighDateTime = 17, 9
                return True

            api.Process32FirstW.side_effect = api.Process32NextW.side_effect = advance
            api.GetProcessTimes.side_effect = times
            with patch.object(ct, "WinDLL", return_value=api), patch.object(ct, "get_last_error", return_value=18):
                self.assertEqual(discover(), {pid: (9 << 32) | 17})
            api.OpenProcess.assert_called_once_with(0x1000, False, pid)
            self.assertEqual([c.args for c in api.CloseHandle.call_args_list], [(52,), (40,)])


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.binding = BindingConfig(plc_platform="tabular_plc", hmi_driver="modbus_tcp")
        entry = dict(path="40001", name="温度", kind=2, obj_id=17, bound=1, rw_dir=None)
        self.row = dict(name="设备0", ui_path="Modbus_TCP.ui", count=1, channels=[entry],
                        status=dict(name="", path="状态"))
        self.proof = VariableReferenceReport("温度", 17, False, ("设备0:40001",), ("画面1",), False)
        self.raw = dict(rows=[self.row], references={"温度": self.proof},
                        objects=[dict(name="温度", obj_id=17, kind=2, comment="数据")])
        self.enterContext(patch.object(inventory, "_read_copy", return_value=(None, None, None, self.raw)))

    def test_unique_address_matches_tag_without_inferring_from_alias(self):
        tag = CanonicalTagIR(canonical_key="tabular_plc::modbus::Temp@40001:", platform="tabular_plc",
                             symbolic_path="Temp", logical_address="40001", mcgs_kind=2)
        channels, variables, refs = inventory.read_inventory(self.binding, plc_tags=[tag])
        ch, = channels
        self.assertEqual((ch.hmi_channel_path, ch.symbolic_path, ch.hmi_var_id), ("40001", "Temp", 17))
        self.assertEqual(ch.references, ["画面1"])
        self.assertEqual(variables[0].bound_channels, ("40001",))
        result = reconcile([tag], channels, variables, refs)
        self.assertEqual(result.items[0].action, ReconcileAction.MATCHED)
        second = replace(tag, canonical_key="tabular_plc::modbus::Temp2@40001:", symbolic_path="Temp2")
        ambiguous = inventory.read_inventory(self.binding, plc_tags=[tag, second])[0][0]
        self.assertEqual(ambiguous.canonical_key, "")

    def test_invalid_driver_or_incomplete_inventory_raises(self):
        with self.assertRaisesRegex(ValueError, "驱动不匹配"):
            inventory.read_inventory(replace(self.binding, hmi_driver="xinje_plc"))
        self.row["count"] = 2
        with self.assertRaisesRegex(ValueError, "通道清单"):
            inventory.read_inventory(self.binding)
        self.raw["references"].clear()
        with self.assertRaisesRegex(ValueError, "ObjData"):
            inventory.read_inventory(self.binding)

    def test_codesys_symbolic_channels_preserve_iec_path(self):
        self.row["ui_path"] = "OPCUAClient.ui"
        self.row["channels"][0]["path"] = "GVL.Temp"
        b = replace(self.binding, plc_platform="codesys_plcopen", hmi_driver="auto")
        channels, _, refs = inventory.read_inventory(b)
        self.assertEqual(channels[0].canonical_key, "codesys_plcopen::GVL.Temp")
        self.assertFalse(refs["温度"].scan_complete)
