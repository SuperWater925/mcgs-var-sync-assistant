"""No real attach, list-sessions or export. These run only on a synthetic pipe."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch

from engine.adapters.plc.tia_daemon import TiaDaemonClient
from tests.external_samples import sample
from engine.adapters.plc.tia_portal import SCHEMA, TiaPortalAdapter
from engine.core.orchestrator import Orchestrator
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig
from engine.server import dispatch


_PIN = "7CED8714A4FA5D84D2463917631C480A457409B6DF5302C1CD2C2EEEF73F2CCF"
_POPEN = subprocess.Popen
_STUB = r'''
import json, os, sys
from pathlib import Path
log, kind = Path(sys.argv[1]), sys.argv[2]
schema = "tia-openness-collector/v1"
if kind == "legacy":
    print(json.dumps(dict(ok=False, error_code="INVALID_ARGUMENT", error="unknown command")))
    sys.exit(2)
print(json.dumps(dict(ok=True, command="daemon", schema=schema, event="ready", pid=os.getpid())))
for line in sys.stdin:
    fields=json.loads(line)
    with log.open("a",encoding="utf-8") as f:
        f.write(json.dumps(fields, ensure_ascii=False)+"\n")
    op=fields["command"]
    if kind == "die": os._exit(1)
    reply=dict(ok=True, command=op, id=fields["id"], schema=schema, pid=os.getpid())
    if kind == "wrong_id":
        reply["id"]="foreign"
    if op=="inspect":
        reply.update(access_mode="attach", project={"path":fields["project"],"is_modified":False},
                     cpus=[dict(name="控制器 A", db_inventory=[], tag_table_inventory=[],udt_inventory=[])])
    if op=="echo":
        reply["text"]=fields["text"]
    if op=="blocked":
        reply.update(ok=False,error_code="PROJECT_UNSAVED",error="unsaved")
    print(json.dumps(reply,ensure_ascii=False))
    if op=="shutdown": break
'''


class PipeTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.temp / "控制器" / "项目.ap21"
        self.project.parent.mkdir()
        self.project.write_bytes(b"test")
        self.collector = self.temp / "FakeCollector.exe"
        self.log = self.temp / "requests"
        self.kinds = []
        self.children = []
        self.enterContext(patch("subprocess.Popen", side_effect=self.start_stub))
        self.enterContext(patch("subprocess.run", side_effect=AssertionError("no native calls")))
        self.client = self.enterContext(TiaDaemonClient(self.collector, request_timeout=5))

    def start_stub(self, argv, **options):
        self.assertEqual(argv, [str(self.collector), "daemon"])
        self.assertFalse(options["shell"])
        kind = self.kinds.pop(0) if self.kinds else "ready"
        proc = _POPEN([sys.executable, "-I", "-B", "-X", "utf8", "-u", "-c",
                       _STUB, str(self.log), kind], **options)
        self.children.append(proc)
        return proc

    @property
    def requests(self):
        return [json.loads(line) for line in self.log.read_text("utf-8").splitlines()]

    def test_versioned_project_names_reach_the_same_pipe_without_rewriting(self):
        adapter = TiaPortalAdapter(collector_path=self.collector, daemon=self.client)
        for suffix in ("14", "15", "15_1", "16", "17", "18", "19", "20", "21"):
            path = self.project.with_name("Case.AP" + suffix)
            path.touch()
            self.assertEqual(adapter.inspect(path)["project"]["path"], str(path))
            self.assertEqual(self.requests[-1]["project"], str(path))
        self.assertEqual(len(self.children), 1)

    def test_lazily_started_shared_pipe_and_shutdown(self):
        self.assertIsNone(self.client.pid)
        self.assertEqual(self.children, [])
        first = self.client.request("ping")
        calls = [f"中文工程{i}\n台架" for i in range(20)]
        with ThreadPoolExecutor(5) as pool:
            replies = list(pool.map(lambda text: self.client.request("echo", text=text), calls))
        self.assertEqual([r["text"] for r in replies], calls)
        self.assertEqual({r["pid"] for r in replies}, {first["pid"]})
        self.assertEqual(len({r["id"] for r in replies}), len(calls))
        self.assertFalse(self.client.request("blocked")["ok"])
        self.assertEqual(self.client.request("ping")["pid"], first["pid"])
        self.client.close()
        self.assertEqual(self.requests[-1]["command"], "shutdown")
        self.assertEqual(len(self.children), 1)
        self.assertEqual(self.children[0].returncode, 0)
        with self.assertRaises(RuntimeError):
            self.client.request("ping")

    def test_transport_loss_rebuilds_once_with_new_id(self):
        self.kinds = ["die", "ready"]
        with self.assertLogs("engine.adapters.plc.tia_daemon", "WARNING"):
            reply = self.client.request("echo", text="重新连接")
        self.assertEqual(reply["text"], "重新连接")
        self.assertEqual(len(self.children), 2)
        self.assertNotEqual(self.requests[0]["id"], self.requests[1]["id"])
        self.assertEqual([r["text"] for r in self.requests], ["重新连接"] * 2)

    def test_two_bad_replies_cannot_fall_through_to_cli(self):
        self.kinds = ["wrong_id", "wrong_id"]
        with self.assertLogs("engine.adapters.plc.tia_daemon", "WARNING"), self.assertRaisesRegex(RuntimeError, "一次"):
            self.client.request("ping")
        self.assertEqual(len(self.children), 2)
        self.assertTrue(all(child.poll() is not None for child in self.children))

    def test_legacy_collector_uses_oneshot_without_repeated_daemon_attempts(self):
        self.kinds = ["legacy"]
        adapter = TiaPortalAdapter(collector_path=self.collector, daemon=self.client)
        one = dict(ok=True, command="inspect", schema=SCHEMA, cpus=[], access_mode="attach")
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, json.dumps(one), "")) as run:
            self.assertEqual(adapter.inspect(self.project), one)
            self.assertEqual(adapter.inspect(self.project), one)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[0][1:], ["inspect", "--project", str(self.project), "--attach"])
        self.assertEqual(len(self.children), 1)

    def test_engine_cpu_inspection_and_scan_adapter_share_daemon(self):
        db = RegistryDB(self.temp / "test.sqlite3")
        self.addCleanup(db.close)
        engine = Orchestrator(db, collector_path=self.collector)
        self.addCleanup(engine.close)
        config = BindingConfig(plc_project_path=str(self.project), hmi_project_path=str(self.temp / "test.MCS"))
        api = dispatch(engine, "POST", "/api/plc/inspect-cpus", {"plc_project_path": str(self.project)})
        self.assertEqual(api["recommended_cpu"], "控制器 A")
        result = engine._plc(config).inspect(self.project, allow_headless_open=True)
        self.assertEqual(result["pid"], engine.tia_daemon.pid)
        self.assertEqual(len(self.children), 1)
        self.assertNotIn("allow_headless_open", self.requests[0])
        self.assertTrue(self.requests[1]["allow_headless_open"])
        engine.close()
        self.assertEqual(self.requests[-1]["command"], "shutdown")

    def test_export_keeps_v1_disk_contract_and_never_skips_live_unsaved_check(self):
        db = RegistryDB(self.temp / "test.sqlite3")
        self.addCleanup(db.close)
        binding = db.save_binding(BindingConfig(name="同步", plc_project_path=str(self.project), plc_cpu="控制器 A",
                                               hmi_project_path=str(self.temp / "test.MCS")))
        adapter = TiaPortalAdapter(db, self.temp / "cache", self.collector, daemon=self.client)
        xml = Path(__file__).parent / "fixtures/tag_tables/默认变量表.xml"
        calls = []

        def export(command, **options):
            calls.append(options)
            self.assertEqual(command, "export")
            self.assertEqual(options["cpu"], binding.plc_cpu)
            self.assertEqual(options["project"], str(self.project))
            if len(calls) == 3:
                return dict(ok=False, error_code="PROJECT_UNSAVED", error="unsaved")
            root = Path(options["out_dir"])
            target = root / "tag_tables" / xml.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(xml.read_bytes())
            row = dict(name=xml.stem, collection="tag_tables", modified_utc="2026-12-10T09:00:00Z",
                       sha256=hashlib.sha256(xml.read_bytes()).hexdigest())
            disk = dict(ok=True, schema=SCHEMA, command=command, cpu_name=binding.plc_cpu, raw_root=str(root),
                        project=dict(path=str(self.project), is_modified=False), access_mode="attach",
                        cache_index={"tag_tables/" + xml.name: row}, capture={
                            "saved_revision_stable": True, "complete": True,
                            "preview_only": False, "save_state_known": True})
            (root / "collector_receipt.json").write_text(json.dumps(disk), "utf-8")
            if len(calls) == 5:
                disk["cpu_name"] = "mismatched"
            return dict(disk, id=str(len(calls)), reused_connection=len(calls)>1, connect_ms=1, collection_ms=3)

        with patch.object(self.client, "request", side_effect=export):
            # Export-only checks use a single table so unsupported fixture
            # references cannot be mistaken for a complete CPU inventory.
            first = adapter.export(binding)
            self.assertFalse(first["reused_connection"])
            self.assertNotIn("cache_index", calls[0])
            self.assertTrue(adapter.export(binding)["reused_connection"])
            self.assertEqual(Path(calls[1]["cache_index"]), Path(first["raw_root"]) / "collector_receipt.json")
            with self.assertRaisesRegex(RuntimeError, "Ctrl\\+S"):
                adapter.collect(binding)
            self.assertEqual(len(calls), 3)
            adapter.export(binding, force_full=True)
            self.assertTrue(calls[3]["force_full"])
            self.assertNotIn("cache_index", calls[3])
            with self.assertRaisesRegex(ValueError, "collector_receipt.json"):
                adapter.export(binding)


@unittest.skipUnless(sample("TIA_COLLECTOR").is_file(), "需要 PLCMCGSSYNC_TEST_TIA_COLLECTOR")
class NativeDaemonProtocol(unittest.TestCase):
    def test_ping_invalid_command_ping_shutdown_only(self):
        executable = sample("TIA_COLLECTOR")
        digest = hashlib.sha256(executable.read_bytes()).hexdigest().upper()
        self.assertEqual(digest, _PIN)
        start = perf_counter()
        with TiaDaemonClient(executable) as client:
            first = client.request("ping")
            cold = (perf_counter() - start) * 1000
            self.assertEqual(first["attached_sessions"], [])
            self.assertEqual(first["pid"], client.pid)
            rejected = client.request("invalid-test-command")
            self.assertFalse(rejected["ok"])
            self.assertEqual(rejected["error_code"], "INVALID_ARGUMENT")
            times = []
            for _ in range(30):
                t = perf_counter()
                reply = client.request("ping")
                times.append((perf_counter() - t) * 1000)
                self.assertEqual(reply["pid"], first["pid"])
                self.assertEqual(reply["attached_sessions"], [])
            child = client._process
        self.assertEqual(child.returncode, 0)
        self.assertEqual(hashlib.sha256(executable.read_bytes()).hexdigest().upper(), digest)
        print(f"TIA daemon cold ready+ping {cold:.2f} ms, 30 warm pings median {median(times):.3f} ms, "
              f"shutdown exit={child.returncode}", flush=True)
