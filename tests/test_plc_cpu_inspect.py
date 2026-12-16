"""§6.4 CPU discovery. No TIA, iFA or HMI process is started by these tests."""
from contextlib import redirect_stdout
from dataclasses import replace
from hashlib import sha256
from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
import shutil
import stat
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from engine import cli
from tests.fake_hmi import install_fakes
from tests.external_samples import native_enabled, sample
from engine.adapters.hmi.base import Execution
from engine.adapters.plc.cpu_inspection import inspect_plc_cpus
from engine.adapters.plc.tia_portal import SCHEMA
from engine.core.orchestrator import Orchestrator
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig
from engine.server import EngineServer


FIXTURES = Path(__file__).resolve().parent / "fixtures"
CSV = FIXTURES / "generic_plc/siemens.csv"
TC6 = FIXTURES / "generic_plc/tc6.xml"
IFA = sample("IFA_PROJECT")
RUN = "engine.adapters.plc.tia_portal.subprocess.run"
ROUTE = "/api/plc/inspect-cpus"


class CpuInspectionTests(unittest.TestCase):
    def setUp(self):
        # These cases inspect one-shot command spelling through a mocked run().
        # Never let the default service daemon reach an installed TIA session.
        self.enterContext(patch("engine.adapters.plc.tia_daemon.TiaDaemonClient.request", return_value=None))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.project = self.root / "PLC/试验.ap21"
        self.project.parent.mkdir()
        self.project.write_bytes(b"saved TIA project")
        self.ledger = self.root / "ledger.sqlite"

    def engine(self, native=False):
        db = RegistryDB(self.ledger)
        self.addCleanup(db.close)
        engine = Orchestrator(db)
        self.addCleanup(engine.close)
        return engine if native else install_fakes(engine)

    def binding(self, platform="tia_portal", project=None, **kwargs):
        return BindingConfig(name="示例工程", plc_platform=platform,
                             plc_project_path=str(project or self.project),
                             hmi_project_path=str(self.root / ("test.MCP" if kwargs.get("hmi_platform") == "mcgs_pro" else "test.MCS")), **kwargs)

    def inspect_receipt(self, *names, mode="attach"):
        cpus = [dict(name=name, db_inventory=[{"name": "DB1"}], udt_inventory=[],
                     tag_table_inventory=[{"name": "表1"}, {"name": "表2"}]) for name in names]
        return dict(ok=True, schema=SCHEMA, command="inspect", access_mode=mode,
                    project={"path": str(self.project), "is_modified": False}, cpus=cpus)

    @staticmethod
    def completed(response):
        return CompletedProcess([], 0 if response["ok"] else 1, json.dumps(response), "")

    def collector(self, args, **options):
        self.assertFalse(options.get("shell"))
        if args[1] == "inspect":
            return self.completed(self.inspect_receipt("机组 A"))
        self.assertEqual(args[1], "export")
        self.assertEqual(args[args.index("--cpu") + 1], "机组 A")
        dest = Path(args[args.index("--out-dir") + 1])
        shutil.copytree(FIXTURES, dest, ignore=shutil.ignore_patterns("generic_plc", "ifa"))
        index = {p.relative_to(dest).as_posix(): dict(collection=p.parent.name, name=p.stem,
                 modified_utc="2026-12-01T00:00:00Z", sha256=sha256(p.read_bytes()).hexdigest())
                 for p in dest.glob("*/*.xml")}
        data = dict(ok=True, schema=SCHEMA, command="export", access_mode="attach", raw_root=str(dest),
                    cpu_name="机组 A", exported_count=len(index), reused_count=0,
                    project={"path": str(self.project), "is_modified": False},
                    capture=dict(saved_revision_stable=True, db_inventory=["DB_工艺"],
                                 tag_table_inventory=["默认变量表"], udt_inventory=["UDT_温区"]),
                    cache_index=index)
        (dest / "collector_receipt.json").write_text(json.dumps(data), encoding="utf-8")
        return self.completed(data)

    def start_server(self):
        server = EngineServer(self.ledger, port=0)
        install_fakes(server.engine)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        self.addCleanup(thread.join, 3)
        thread.start()
        self.addCleanup(server.shutdown)
        self.address = server.server_address

    def post(self, data, status=200, route=ROUTE):
        conn = HTTPConnection(*self.address, timeout=15)
        try:
            conn.request("POST", route, json.dumps(data), {"Content-Type": "application/json"})
            response = conn.getresponse()
            body = json.loads(response.read())
            self.assertEqual(response.status, status, body)
            self.assertIs(body["ok"], status == 200)
            return body
        finally:
            conn.close()

    def command(self, *args, code=0):
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(["--db", str(self.ledger), *map(str, args)]), code)
        return json.loads(output.getvalue())

    def test_blank_cpu_is_persisted_on_every_platform(self):
        self.start_server()
        for platform, source in (("tia_portal", self.project), ("inovance_ifa", self.root / "PLC.fasln"),
                                 ("tabular_plc", CSV), ("codesys_plcopen", TC6)):
            payload = self.binding(platform, source, plc_cpu="").to_dict()
            saved = self.post(payload, route="/api/bindings")["binding"]
            self.assertEqual(saved["plc_cpu"], "")
        self.assertEqual(BindingConfig(plc_cpu="  ").plc_cpu, "")
        with self.assertRaises(ValueError):
            BindingConfig(plc_cpu=False)

    def test_cli_inspect_never_creates_ledger_and_binding_add_cpu_is_optional(self):
        info = self.command("inspect-plc", CSV)
        self.assertEqual((info["plc_platform"], info["recommended_cpu"]), ("tabular_plc", "siemens"))
        bad = self.command("inspect-plc", CSV, "--plc-platform", "tia_portal", code=1)
        self.assertFalse(bad["ok"])
        self.assertFalse(self.ledger.exists())
        for override in ([], ["--cpu", ""], ["--plc-cpu", "Main"]):
            b = self.command("binding-add", "--name", "站1", "--plc-project", self.project,
                             "--hmi-project", self.root / "site.MCS", *override)["binding"]
            self.assertEqual(b["plc_cpu"], override[-1] if override else "")

    def test_tia_attach_headless_and_cli_exact_options(self):
        self.start_server()
        for headless in (False, True):
            mode = "headless" if headless else "attach"
            receipt = self.completed(self.inspect_receipt("CPU-1", mode=mode))
            body = dict(plc_platform="tia_portal", plc_project_path=str(self.project), plc_filter={})
            if headless:
                body["allow_headless_open"] = True
            with patch(RUN, return_value=receipt) as run:
                reply = self.post(body)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0][1:], ["inspect", "--project", str(self.project), "--attach"]
                                 + (["--allow-headless-open"] if headless else []))
                self.assertEqual(set(reply), {"ok", "plc_platform", "plc_project_path", "access_mode",
                                              "cpu_count", "recommended_cpu", "cpus", "elapsed_ms", "note"})
                self.assertEqual((reply["access_mode"], reply["recommended_cpu"], reply["cpu_count"]),
                                 (mode, "CPU-1", 1))
                self.assertEqual(reply["cpus"], [dict(name="CPU-1", db_count=1, tag_table_count=2, udt_count=0,
                                                      summary="1 个 DB · 2 个变量表 · 0 个 UDT")])
                self.assertGreaterEqual(reply["elapsed_ms"], 0)
                if headless:
                    self.assertEqual(self.command("inspect-plc", self.project, "--allow-headless-open")
                                     ["access_mode"], "headless")
                    self.assertIn("--allow-headless-open", run.call_args.args[0])
        self.assertEqual(self.project.read_bytes(), b"saved TIA project")

    def test_not_open_has_guidance_and_no_implicit_retry(self):
        self.start_server()
        result = dict(ok=False, error_code="PROJECT_NOT_OPEN", error="Closed")
        with patch(RUN, return_value=self.completed(result)) as run:
            error = self.post(dict(plc_project_path=str(self.project)), 409)["error"]
        self.assertEqual(run.call_count, 1)
        self.assertNotIn("--allow-headless-open", run.call_args.args[0])
        for hint in ("请先在博图中打开", "未打开工程时，允许在后台只读打开"):
            self.assertIn(hint, error)
        self.assertNotRegex(error, "PROJECT_NOT_OPEN|无头|留空 CPU|实际打开")

    def test_permission_and_other_open_copies_are_translated_over_http(self):
        self.start_server()
        paths = [r"E:\B\Demo.ap15_1", r"E:\A\Demo.ap15_1", r"e:\b\demo.AP15_1", "", None]
        for code, expected in (
            ("TIA_ACCESS_DENIED", "无法访问博图进程（权限不足）。请右键「以管理员身份运行」启动同步助手，或以普通权限打开博图后重试。"),
            ("PROJECT_NOT_OPEN", "未检测到博图已打开该工程。当前博图实际打开的是：" + paths[1] + "、" + paths[0] +
             "；请核对是否选错了同名副本，或勾选「未打开工程时，允许在后台只读打开」。"),
        ):
            result = dict(ok=False, error_code=code, error="Closed", open_projects=paths)
            with patch(RUN, return_value=self.completed(result)) as run:
                self.assertEqual(self.post(dict(plc_project_path=str(self.project)), 409)["error"], expected)
                run.assert_called_once()

    def test_every_tia_release_and_case_and_invalid_suffix(self):
        from engine.adapters.plc.tia_portal import check_tia_version
        from engine.core.watcher import ProjectWatcher
        versions = ["14sp1", "15", "15.1", "16", "17", "18", "19", "20", "21"]
        for suffix, key in zip(("14", "15", "15_1", "16", "17", "18", "19", "20", "21"), versions, strict=True):
            self.project = self.project.with_suffix(".AP" + suffix)
            self.project.write_bytes(b"metadata")
            data = self.inspect_receipt("CPU")
            data["project"].update(tia_version_key=key, tia_major_version=int(suffix[:2]))
            with self.subTest(key=key), patch(RUN, return_value=self.completed(data)):
                self.assertEqual(inspect_plc_cpus(self.project)["recommended_cpu"], "CPU")
                self.assertEqual(ProjectWatcher(self.project, lambda: None).targets[0].parent,
                                 self.project.parent / "System")
                check_tia_version(self.project, {"tia_major_version": int(suffix[:2])}, require_major=True)
                with self.assertRaisesRegex(ValueError, "版本"):
                    check_tia_version(self.project, dict(data["project"], tia_version_key="15" if key != "15" else "15.1"))
        for suffix in (".ap15_0", ".ap14_1", ".ap15_2", ".ap21.tmp", ".ap22"):
            path = self.project.with_suffix(suffix)
            path.touch()
            with self.assertRaisesRegex(ValueError, "扩展名"):
                inspect_plc_cpus(path)

    def test_mismatched_response_or_source_change_is_rejected(self):
        receipt = self.inspect_receipt("A")
        wrong = dict(receipt, project={"path": str(self.root / "other.ap21")})
        for invalid in (wrong, dict(receipt, access_mode="headless"), dict(receipt, cpus=[{"name": "A"}])):
            with patch(RUN, return_value=self.completed(invalid)), self.assertRaises(ValueError):
                inspect_plc_cpus(self.project)

        def external_save(*args, **kwargs):
            self.project.write_bytes(b"external save")
            return self.completed(receipt)
        with patch(RUN, side_effect=external_save), self.assertRaisesRegex(ValueError, "变化"):
            inspect_plc_cpus(self.project)

    def test_zero_and_multiple_controllers_do_not_export(self):
        engine = self.engine()
        b = engine.save_binding(self.binding())
        for names in ((), ("PLC A", "PLC B", "PLC C")):
            with patch(RUN, return_value=self.completed(self.inspect_receipt(*names))) as run:
                view = inspect_plc_cpus(self.project)
                self.assertEqual(view["recommended_cpu"], "")
                self.assertEqual([c["name"] for c in view["cpus"]], list(names))
                with self.assertRaisesRegex(ValueError, "CPU") as error:
                    engine.scan(b.binding_id)
                for name in names:
                    self.assertIn(name, str(error.exception))
                self.assertEqual([c.args[0][1] for c in run.call_args_list], ["inspect", "inspect"])
                self.assertEqual(engine.db.list_runs(b.binding_id)[0]["status"], "failed")

    def test_tia_auto_cpu_pinned_in_ledger_and_reused_on_apply_after_reopen(self):
        engine = self.engine()
        for target in ("mcgs_stu", "mcgs_pro"):
            b = engine.save_binding(self.binding(hmi_platform=target))
            hmi = engine._hmi(b)
            with patch(RUN, side_effect=self.collector) as run, \
                    patch.object(hmi, "snapshot_full", wraps=hmi.snapshot_full) as read:
                result = engine.scan(b.binding_id)
                self.assertEqual([c.args[0][1] for c in run.call_args_list], ["inspect", "export"])
                self.assertEqual(read.call_args.args[0].plc_cpu, "机组 A")
            self.assertEqual(result["collection"]["resolved_cpu"], "机组 A")
            self.assertEqual(result["resolved_cpu"], "机组 A")
            reopened = self.engine()
            self.assertEqual(reopened.db.get_binding(b.binding_id).plc_cpu, "")
            self.assertEqual(reopened.db.list_runs(b.binding_id)[0]["resolved_cpu"], "机组 A")
            hmi = reopened._hmi(b)
            with patch.object(hmi, "execute", wraps=hmi.execute) as execute:
                applied = reopened.apply(b.binding_id, result["run_id"])
                self.assertGreater(applied["applied_count"], 0)
                self.assertTrue(all(c.args[0].plc_cpu == "机组 A" for c in execute.call_args_list))

    def test_explicit_cpu_skips_inspection_and_replay_uses_receipt(self):
        engine = self.engine()
        b = engine.save_binding(self.binding(plc_cpu="机组 A"))
        with patch(RUN, side_effect=self.collector) as run:
            view = engine.scan(b.binding_id)
        self.assertEqual([c.args[0][1] for c in run.call_args_list], ["export"])
        raw = engine.db.get_run(b.binding_id, view["run_id"])["raw_root"]
        engine.save_binding(replace(b, plc_cpu=""))
        with patch(RUN, side_effect=AssertionError("unexpected collector")):
            self.assertEqual(engine.scan(b.binding_id, raw_root=raw)["resolved_cpu"], "机组 A")

    def test_native_bridge_read_and_preflight_receive_same_cpu(self):
        engine = self.engine(native=True)
        engine._prepare_source = lambda binding, raw, **kw: binding
        for platform, mode, ext, reader, inventory in (
                ("mcgs_stu", "offline_mcs", ".MCS", "read_offline", ([], {})),
                ("mcgs_pro", "offline_mcp", ".MCP", "read_inventory", ([], [], {}))):
            path = self.root / ("mock" + ext)
            path.write_bytes(b"disposable fixture")
            b = engine.save_binding(replace(self.binding(), hmi_platform=platform, hmi_mode=mode,
                                            hmi_project_path=str(path)))
            bridge = "engine.adapters.hmi." + platform + "_bridge."
            with (patch(RUN, side_effect=self.collector),
                  patch("engine.adapters.hmi.driver_registry.verify_project_driver",
                        side_effect=lambda binding, **kw: binding),
                  patch(bridge + reader, return_value=inventory) as read,
                  patch(bridge + "execute_real", return_value=Execution([], [], [], [])) as apply):
                scan = engine.scan(b.binding_id)
                result = engine.apply(b.binding_id, scan["run_id"], dry_run=True)
            self.assertEqual(result["status"], "dry_run")
            self.assertEqual(read.call_args.args[0].plc_cpu, "机组 A")
            self.assertEqual(apply.call_args.args[0].plc_cpu, "机组 A")
            self.assertTrue(apply.call_args.kwargs["dry_run"])
            self.assertEqual(path.read_bytes(), b"disposable fixture")

    def test_detached_xml_without_cpu_evidence_allows_diff_but_not_native_apply(self):
        engine = self.engine(native=True)
        engine._prepare_source = lambda binding, raw, **kw: binding
        b = engine.save_binding(self.binding(hmi_mode="offline_mcs"))
        Path(b.hmi_project_path).write_bytes(b"disposable fixture")
        with (patch("engine.adapters.hmi.driver_registry.verify_project_driver", return_value=b),
              patch("engine.adapters.hmi.mcgs_stu_bridge.read_offline", return_value=([], {})),
              patch.object(engine.hmi, "execute") as execute):
            scan = engine.scan(b.binding_id, raw_root=FIXTURES)
            self.assertEqual(scan["resolved_cpu"], "")
            self.assertGreater(scan["plan"]["summary"]["total_items"], 0)
            with self.assertRaisesRegex(ValueError, "CPU"):
                engine.apply(b.binding_id, scan["run_id"])
            execute.assert_not_called()

    def test_http_rejects_remote_links_devices_extensions_and_tool_injection(self):
        self.start_server()
        base = dict(plc_platform="tia_portal", plc_project_path=str(self.project))
        invalid = [dict(plc_project_path=p) for p in (
            "", r"\\server\share\station.ap21", "//host/share/x.ap21", r"\\?\C:\station.ap21",
            r"\\.\pipe\control", r"C:station.ap21", "CON.ap21", str(self.project) + ":stream",
            str(self.project.parent / "../PLC/试验.ap21"), str(self.root / "missing.ap21"),
            str(self.root), str(CSV))]
        invalid.extend([dict(allow_headless_open=v) for v in (1, "false", None)])
        invalid.extend([dict(collector_path="fake"), dict(plc_platform="bad"),
                        dict(plc_filter=[]), dict(plc_filter=None)])
        for key in ("collector_path", "ifa_tool", "tool", "skill-root", "raw_root", "ifa_mode"):
            invalid.append(dict(plc_filter={key: "untrusted"}))
        with patch(RUN, side_effect=AssertionError("collector must not run")):
            for fields in invalid:
                with self.subTest(fields=fields):
                    self.assertTrue(self.post({**base, **fields}, 400)["error"])
            self.post(base, 400, ROUTE + "?allow_headless_open=true")
            for component in (self.project.parent, self.project):
                link = self.root / ("linked" + component.suffix)
                try:
                    link.symlink_to(component, target_is_directory=component.is_dir())
                except OSError:
                    # Windows may withhold link creation privilege. Exercise
                    # the same lstat branch without requesting that privilege.
                    original = Path.lstat

                    def linked(p, *a, **kw):
                        if p == component:
                            return type("Link", (), {"st_mode": stat.S_IFLNK})()
                        return original(p, *a, **kw)
                    with patch.object(Path, "lstat", linked):
                        self.assertIn("链接", self.post(base, 400)["error"])
                else:
                    name = link if component.is_file() else link / self.project.name
                    self.assertIn("链接", self.post(dict(base, plc_project_path=str(name)), 400)["error"])

    def test_offline_inspection_and_scan_agree(self):
        self.start_server()
        for platform, source, cpu, expected in (
                ("tabular_plc", CSV, "siemens", "11 个标签"),
                ("codesys_plcopen", TC6, "PLC", "CODESYS"),
                ("codesys_plcopen", TC6.with_name("codesys.xml"), "codesys", "GVL")):
            info = self.post(dict(plc_project_path=str(source), plc_platform=platform))
            self.assertEqual((info["access_mode"], info["recommended_cpu"], info["cpu_count"]),
                             ("offline", cpu, 1))
            entry, = info["cpus"]
            self.assertEqual(set(entry), {"name", "db_count", "tag_table_count", "udt_count", "summary"})
            self.assertIn(expected, entry["summary"])
            binding = self.binding(platform, source)
            self.post(binding.to_dict(), route="/api/bindings")
            result = self.post({}, route=f"/api/bindings/{binding.binding_id}/scan")
            self.assertEqual(result["collection"]["resolved_cpu"], cpu)

    def test_multi_target_csv_and_plcopen_require_selection_and_isolate_same_symbol(self):
        engine = self.engine()
        csv = self.root / "multi.csv"
        csv.write_text("CPU,Name,Address\nLeft,Pump,MW2\nRight,Pump,MW4\n", encoding="utf-8")
        xml = self.root / "multi.xml"
        resources = "".join(
            f'<resource name="{name}"><globalVars name="G"><variable name="Pump" type="INT"/>'
            '</globalVars></resource>' for name in ("Left", "Right"))
        xml.write_text('<project><instances><configurations><configuration name="Cfg">' + resources
                       + '</configuration></configurations></instances></project>', encoding="utf-8")
        for platform, source in (("tabular_plc", csv), ("codesys_plcopen", xml)):
            view = inspect_plc_cpus(source)
            self.assertEqual([c["name"] for c in view["cpus"]], ["Left", "Right"])
            self.assertEqual(view["recommended_cpu"], "")
            b = engine.save_binding(self.binding(platform, source))
            with self.assertRaisesRegex(ValueError, "Left.*Right"):
                engine.scan(b.binding_id)
            engine.save_binding(replace(b, plc_cpu="Right"))
            result = engine.scan(b.binding_id)
            self.assertEqual((result["resolved_cpu"], result["plan"]["summary"]["total_items"]), ("Right", 1))
            if source == csv:
                tag = engine.db.get_run(b.binding_id, result["run_id"])["plan"].items[0].new_tag
                self.assertIn("MW4", tag.logical_address)

    def test_ifa_multi_controller_not_selected_by_file_order(self):
        engine = self.engine()
        for name in ("上料", "下料"):
            path = self.root / "line/PLC" / name / "logic.inoapp"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"two separate targets")
        b = engine.save_binding(self.binding("inovance_ifa", self.root / "line"))
        with patch("engine.adapters.plc.inovance_ifa.subprocess.run",
                   side_effect=AssertionError("ambiguous export")), self.assertRaises(ValueError) as error:
            engine.scan(b.binding_id)
        self.assertIn("上料", str(error.exception))
        self.assertIn("下料", str(error.exception))

    def test_ifa_manifest_replay_auto_cpu(self):
        engine = self.engine()
        source = FIXTURES / "ifa/raw"
        b = engine.save_binding(self.binding("inovance_ifa", source))
        view = engine.scan(b.binding_id, raw_root=source)
        self.assertEqual(view["collection"]["resolved_cpu"], "PLC_1")

    @unittest.skipUnless(native_enabled() and IFA.is_file(),
                         "需要启用实物验证并将 PLCMCGSSYNC_TEST_IFA_PROJECT 指向 .fasln 工程")
    def test_real_ifa_isolated_offline_project_and_application(self):
        solution = IFA
        self.assertEqual(solution.suffix.casefold(), ".fasln")
        application, = solution.parent.glob("PLC/*/*.inoapp")
        before = {p: sha256(p.read_bytes()).digest() for p in (application, solution)}
        local = self.root / "isolated"
        copies = {p: local / p.relative_to(solution.parent) for p in before}
        for source, copy in copies.items():
            copy.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(source, copy)
        try:
            self.start_server()
            with patch("engine.adapters.plc.inovance_ifa.subprocess.run",
                       side_effect=AssertionError("offline inventory must not start an editor")):
                for path in (local, copies[application], copies[solution]):
                    info = self.post(dict(plc_project_path=str(path), plc_platform="inovance_ifa"))
                    self.assertEqual((info["cpu_count"], info["recommended_cpu"], info["access_mode"]),
                                     (1, "PLC_1", "offline"))
                    cpu, = info["cpus"]
                    self.assertEqual((cpu["tag_table_count"], cpu["udt_count"]), (12, 19))
                    self.assertIn("1264", cpu["summary"])
            b = self.binding("inovance_ifa", copies[solution])
            self.post(b.to_dict(), route="/api/bindings")
            result = self.post({}, route=f"/api/bindings/{b.binding_id}/scan")
            self.assertEqual(result["resolved_cpu"], "PLC_1")
        finally:
            for source, copy in copies.items():
                self.assertEqual(sha256(source.read_bytes()).digest(), before[source])
                self.assertEqual(sha256(copy.read_bytes()).digest(), before[source])
