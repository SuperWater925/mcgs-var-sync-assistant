"""Black-box tests against an actual loopback ThreadingHTTPServer on an OS-assigned port."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from tests.fake_hmi import install_fakes
from engine.server import EngineServer

HERE = Path(__file__).parent
BASE = "/api/bindings"


class IPCTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=HERE)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.raw = shutil.copytree(HERE / "fixtures", self.root / "模拟源")
        self.hmi = self.root / "不可改动.MCS"
        self.hmi.write_bytes(b"MCS sentinel")
        self.addCleanup(self.assert_source_intact)
        self.config = dict(name="多温区炉", plc_platform="tia_portal", plc_cpu="PLC_1",
                           plc_project_path=str(self.root / "PLC" / "炉.ap21"), plc_filter={"raw_root": str(self.raw)},
                           hmi_platform="mcgs_stu", hmi_device="设备0", hmi_project_path=str(self.hmi),
                           sync_policy="option_a", s7plus_direction_policy="native", auto_watch_enabled=False)
        self.server = EngineServer(self.root / "registry.db", port=0, poll_interval=0.01, debounce_seconds=0.04)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)
        self.engine = install_fakes(self.server.engine)
        self.bid = self.post(BASE, self.config)["binding"]["binding_id"]
        self.path = BASE + "/" + self.bid

    def assert_source_intact(self):
        self.assertEqual(self.hmi.read_bytes(), b"MCS sentinel")
        self.assertFalse(Path(str(self.hmi) + ".bak").exists())

    def request(self, method, path, data=None, expected=200, headers=None):
        conn = HTTPConnection(*self.server.server_address, timeout=8)
        try:
            raw = json.dumps(data, ensure_ascii=False).encode() if data is not None else None
            conn.request(method, path, raw, headers or {"Content-Type": "application/json; charset=utf-8"})
            response = conn.getresponse()
            self.assertEqual(response.getheader("Content-Type"), "application/json; charset=utf-8")
            value = json.loads(response.read().decode())
            self.assertEqual(response.status, expected, value)
            self.assertIs(value["ok"], expected == 200)
            if expected != 200:
                self.assertIsInstance(value["error"], str)
            return value
        finally:
            conn.close()

    def get(self, path, expected=200):
        return self.request("GET", path, expected=expected)

    def post(self, path, data=None, expected=200):
        return self.request("POST", path, data, expected)

    def scan(self, **kwargs):
        return self.post(self.path + "/scan", dict(raw_root=str(self.raw), **kwargs))

    def change_db(self):
        shutil.copyfile(self.raw / "changed_DB.xml.input", self.raw / "db/DB_工艺.xml")

    def tags(self):
        return {t.symbolic_path: t for t in self.engine.db.list_mappings(self.bid)}

    def test_legacy_incompatible_route_does_not_hide_other_bindings(self):
        from engine.ir.models import BindingConfig
        old = BindingConfig(binding_id="历史.站点", hmi_platform="mcgs_pro", hmi_mode="online_stu")
        self.engine.db.save_binding(old)
        self.engine.db.save_binding(BindingConfig(binding_id="future", hmi_mode="online_future"))
        visible = {b["binding_id"]: b for b in self.get(BASE)["bindings"]}
        self.assertIn(self.bid, visible)
        for key in (old.binding_id, "future"):
            self.assertEqual(visible[key]["execution_mode"], "read_only")
            self.assertFalse(visible[key]["real_write_supported"])

    def test_chunked_csv_future_alias_and_ipv6_host(self):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        self.addCleanup(conn.close)
        table = "canonical_key;hmi_var_name;辅助列\r\ntia::DB.Future;将来_名称;ignored\r\n".encode("utf-16")
        conn.request("POST", self.path + "/aliases/preview", iter([table[:7], table[7:]]),
                     headers={"Host": "[::1]", "Content-Type": "text/csv"}, encode_chunked=True)
        response = conn.getresponse()
        data = json.loads(response.read())
        self.assertEqual(response.status, 200, data)
        self.assertTrue(data["valid"], data)
        self.post(self.path + "/aliases/apply", dict(preview=data["preview"]))
        self.assertIn("tia::db.future", self.engine.db.pending_aliases(self.bid))
        conn.request("GET", "/api/drivers?future_field=1", headers={"Host": "LoCaLhOsT"})
        response = conn.getresponse()
        self.assertTrue(json.loads(response.read())["ok"])

    def test_option_a_seven_changes_one_automatic_backup_and_restore(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        health = self.get("/api/health")
        self.assertEqual((health["service"], health["version"], health["active_watchers"]),
                         ("PlcMcgsSync.Engine", "0.1.0", []))
        binding, = self.get(BASE)["bindings"]
        self.assertEqual(binding["binding_id"], self.bid)
        self.assertTrue(dict(self.config, plc_filter={}).items() <= binding.items())
        self.assertNotIn("raw_root", binding["plc_filter"])
        first = self.scan(auto_execute_safe=True)
        self.assertEqual(first["plan"]["summary"]["by_action"], {"ADD": len(first["plan"]["items"])})
        self.assertEqual(first["auto_applied_result"]["applied_count"], len(first["plan"]["items"]))
        self.assertNotIn("simulated", first["auto_applied_result"])
        self.assertFalse(first["auto_applied_result"]["native_compile_verified"])
        original = self.tags()["DB_工艺.旧名称"]
        clean = self.scan()
        self.assertEqual(clean["plan"]["items"], [])
        self.assertEqual(clean["collection"]["xml_cache_hits"], 4)
        cursor = self.get("/api/events?since_id=0")["events"][-1]["id"]

        # Simulate a user edit and record the observed alias before the PLC comment changes.
        b = self.engine.db.get_binding(self.bid)
        channels = self.engine.hmi.snapshot(b)
        channel = next(c for c in channels if c.symbolic_path == "DB_工艺.温度设定")
        channel.hmi_var_name, channel.alias_locked = "工程师自定别名", True
        self.engine.hmi.store(b, channels)
        self.engine.db.set_alias(self.bid, channel.canonical_key, channel.hmi_var_name)
        self.change_db()
        changed = self.scan(trigger="watch", auto_execute_safe=True)
        plan = changed["plan"]
        self.assertEqual((changed["collection"]["exported_count"], changed["collection"]["reused_count"]), (1, 3))
        self.assertEqual(plan["run_id"], changed["run_id"])
        self.assertEqual(plan["binding_id"], self.bid)
        self.assertEqual(plan["policy"], "option_a")
        self.assertEqual((plan["summary"]["auto_apply_count"], plan["summary"]["require_confirm_count"]), (7, 0))
        actions = {i["action"]: i for i in plan["items"] if i["execution_tier"] == "auto_apply"}
        self.assertEqual(set(actions), {"ADD", "UPDATE_METADATA", "DELETE", "VISIBILITY_REVOKED",
                                        "UPDATE_TYPE", "UPDATE_ACCESS", "RENAME_CANDIDATE"})
        for action in ("DELETE", "VISIBILITY_REVOKED"):
            self.assertIs(actions[action]["requires_reference_check"], True)
            self.assertEqual(actions[action]["hmi_references"], [])
        applied = changed["auto_applied_result"]
        self.assertEqual(applied["applied_count"], 7)
        final = self.tags()
        self.assertEqual(len(final), len(first["plan"]["items"]) - 1)
        self.assertIn("DB_工艺.新增项", final)
        self.assertEqual(final["DB_工艺.温度设定"].comment, "一区温度设定值")
        self.assertEqual(final["DB_工艺.温度设定"].hmi_var_name, channel.hmi_var_name)
        self.assertTrue(final["DB_工艺.温度设定"].alias_locked)
        self.assertEqual(final["DB_工艺.新名称"].hmi_var_id, original.hmi_var_id)
        self.assertEqual(final["DB_工艺.新名称"].hmi_var_name, "设备0_PLC_1_Blocks_DB_工艺_新名称")
        self.assertEqual(final["DB_工艺.类型项"].canonical_type, "Float32")
        self.assertEqual(final["DB_工艺.权限项"].access, "RO")
        events = self.get(f"/api/events?since_id={cursor}")["events"]
        self.assertEqual([e["kind"] for e in events], ["auto_synced"])
        self.assertEqual(events[-1]["run_id"], plan["run_id"])
        self.assertEqual(self.get(f"/api/events?since_id={events[-1]['id']}")["events"], [])
        run = self.get(self.path + "/runs")["runs"][0]
        self.assertEqual(run["status"], "applied")
        self.assertEqual(run["plan"], plan)
        self.assertNotIn("new_tag", plan["items"][0])
        request = dict(run_id=plan["run_id"], item_ids=[i["item_id"] for i in actions.values()])
        self.assertEqual(self.post(self.path + "/apply", request)["skipped_count"], 7)
        self.assertEqual(self.scan()["plan"]["items"], [])
        backups = self.get(self.path + "/backups")["backups"]
        self.assertEqual(len(backups), 2)
        self.assertEqual(backups[0]["backup_id"], applied["backup_id"])
        receipt = self.post(self.path + "/rollback/" + applied["backup_id"], {})
        self.assertNotIn(str(self.engine.root), receipt["restored_path"])
        self.assertEqual(receipt["sha256"], sha256(self.engine.hmi.path(b).read_bytes()).hexdigest())
        self.assertEqual(receipt["sha256"], backups[0]["source_sha256"])
        self.assertEqual(self.tags()["DB_工艺.旧名称"], original)
        self.assertEqual(self.scan()["plan"]["summary"]["auto_apply_count"], 7)
        self.assertTrue(self.get(self.path + "/backups")["backups"][0]["restored_at"])

    def test_option_b_manual_only_and_stale_plans(self):
        out = self.post(BASE, dict(self.config, binding_id=self.bid, sync_policy="option_b"))
        self.assertEqual(out["binding"]["binding_id"], self.bid)
        self.assertEqual(len(self.get(BASE)["bindings"]), 1)
        first = self.scan(auto_execute_safe=True)
        self.assertIsNone(first["auto_applied_result"])
        self.assertEqual(first["plan"]["summary"]["require_confirm_count"], len(first["plan"]["items"]))
        self.assertFalse(self.tags())
        second = self.scan()
        self.post(self.path + "/apply", dict(run_id=first["run_id"], item_ids=["diff_001"]), 400)
        self.post(self.path + "/apply", dict(run_id=second["run_id"], item_ids=["unknown"]), 400)
        self.assertFalse(self.tags())
        self.post(self.path + "/apply", dict(run_id=second["run_id"], item_ids=["diff_001"]))
        self.assertEqual(len(self.tags()), 1)
        self.assertEqual(self.get(self.path + "/runs")["runs"][0]["status"], "pending_confirmation")

    def test_references_block_automatic_removal_until_explicit_selection(self):
        self.scan(auto_execute_safe=True)
        binding = self.engine.db.get_binding(self.bid)
        channels = self.engine.hmi.snapshot(binding)
        for c in channels:
            if c.symbolic_path.endswith(".删除项"):
                c.references = ["主画面/输入框", "报警/温度"]
            if c.symbolic_path.endswith(".可见项"):
                c.references = None
        self.engine.hmi.store(binding, channels)
        self.change_db()
        out = self.scan(auto_execute_safe=True)
        risk = {i["action"]: i for i in out["plan"]["items"] if i["execution_tier"] == "require_confirm"}
        self.assertEqual(set(risk), {"DELETE", "VISIBILITY_REVOKED"})
        self.assertIn("主画面/输入框", risk["DELETE"]["hmi_references"])
        self.assertIsNone(risk["VISIBILITY_REVOKED"]["hmi_references"])
        self.assertEqual(out["auto_applied_result"]["applied_count"], 5)
        self.assertEqual(self.tags()["DB_工艺.新名称"].hmi_var_name, "设备0_PLC_1_Blocks_DB_工艺_新名称")
        self.assertIn("DB_工艺.删除项", self.tags())
        self.assertIn("DB_工艺.可见项", self.tags())
        request = dict(run_id=out["run_id"], item_ids=[i["item_id"] for i in risk.values()])
        preview = self.post(self.path + "/apply", dict(request, dry_run=True))
        self.assertEqual(preview["status"], "dry_run")
        self.assertIsNone(preview["backup_id"])
        self.assertEqual(self.post(self.path + "/apply", dict(run_id=out["run_id"]))["applied_count"], 0)
        result = self.post(self.path + "/apply", request)
        self.assertEqual((result["status"], result["applied_count"], result["skipped_count"]), ("applied", 2, 0))
        self.assertNotIn("DB_工艺.删除项", self.tags())
        self.assertNotIn("DB_工艺.可见项", self.tags())
        self.assertEqual(self.post(self.path + "/apply", request)["skipped_count"], 2)

    def test_concurrent_confirmation_is_idempotent(self):
        out = self.scan()
        req = dict(run_id=out["run_id"], item_ids=["diff_001"])
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: self.post(self.path + "/apply", req), range(4)))
        self.assertEqual(sum(r["applied_count"] for r in results), 1)
        self.assertEqual(len(self.get(self.path + "/backups")["backups"]), 1)
        self.assertEqual(len(self.tags()), 1)

    def wait_event(self, kind, since=0):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            for event in self.get(f"/api/events?since_id={since}")["events"]:
                if event["kind"] == kind:
                    return event
            time.sleep(0.025)
        self.fail(f"没有收到 {kind} 事件")

    def test_watch_restart_stop_delete_and_failed_capture(self):
        folder = self.root / "PLC" / "System"
        folder.mkdir(parents=True)
        self.post(BASE, dict(self.config, binding_id=self.bid, plc_filter={"raw_root": str(self.raw)}))
        self.assertTrue(self.post(self.path + "/watch/start", {})["watching"])
        self.assertEqual(self.get("/api/health")["active_watchers"], [self.bid])
        (folder / "PEData.idx").write_bytes(b"save")
        event = self.wait_event("auto_synced")
        observed = self.tags()
        self.assertIn("DB_工艺.批次号", observed)
        (self.raw / "db/DB_工艺.xml").write_bytes(b"<invalid>")
        (folder / "PEData.idx").write_bytes(b"save2")
        self.wait_event("watch_error", event["id"])
        self.assertEqual(self.tags(), observed)
        self.assertEqual(self.get(self.path + "/runs")["runs"][0]["status"], "failed")
        self.assertFalse(self.post(self.path + "/watch/stop", {})["watching"])
        self.assertEqual(self.get("/api/health")["active_watchers"], [])
        self.assertTrue(self.post(self.path + "/watch/start", {})["watching"])
        self.assertEqual(self.request("DELETE", self.path)["deleted_id"], self.bid)
        self.assertEqual(self.get("/api/health")["active_watchers"], [])
        self.assertEqual(self.get(BASE)["bindings"], [])
        self.get(self.path + "/runs", 404)

    def test_json_errors_untrusted_options_and_binding_isolation(self):
        self.post(BASE, dict(self.config, binding_id="../bad"), 400)
        self.post(BASE, dict(self.config, sync_policy="option_unknown"), 400)
        self.post(self.path + "/scan", {"auto_execute_safe": "false"}, 400)
        self.post(self.path + "/scan", {"raw_root": str(self.raw), "collector_path": "x"}, 400)
        self.post(self.path + "/apply", [], 400)
        self.get("/api/events?since_id=-1", 400)
        self.get("/api/missing", 404)
        self.request("GET", "/api/health", expected=403, headers={"Origin": "https://invalid.example"})
        self.request("POST", BASE, self.config, 400, {"Content-Type": "text/plain"})
        other = BASE + "/" + self.post(BASE, self.config)["binding"]["binding_id"]
        out = self.scan(auto_execute_safe=True)
        self.post(other + "/apply", dict(run_id=out["run_id"], item_ids=["diff_001"]), 404)
        self.post(other + "/rollback/" + out["auto_applied_result"]["backup_id"], {}, 404)
        self.assertEqual(self.get(other + "/backups")["backups"], [])


@unittest.skipUnless(__import__("os").name == "nt", "Windows named event")
class CooperativeShutdownTests(unittest.TestCase):
    def test_private_engine_exits_on_its_own_event(self):
        import ctypes as ct
        from ctypes import wintypes as wt
        import subprocess
        import sys

        api = ct.WinDLL("kernel32", use_last_error=True)
        api.OpenEventW.argtypes = wt.DWORD, wt.BOOL, wt.LPCWSTR
        api.OpenEventW.restype = wt.HANDLE
        api.SetEvent.argtypes = api.CloseHandle.argtypes = (wt.HANDLE,)
        with TemporaryDirectory() as temp:
            with subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-m", "engine.cli",
                                   "--db", str(Path(temp) / "isolated.db"), "serve", "--port", "0"],
                                  cwd=HERE.parent, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                try:
                    ready = json.loads(child.stdout.readline())
                    self.assertTrue(ready["ok"])
                    self.assertGreater(ready["port"], 0)
                    event = api.OpenEventW(2, False, rf"Local\PlcMcgsSync.Stop.{child.pid}")
                    self.assertTrue(event)
                    try:
                        self.assertTrue(api.SetEvent(event))
                    finally:
                        api.CloseHandle(event)
                    self.assertEqual(child.wait(timeout=12), 0)
                finally:
                    if child.poll() is None:
                        child.terminate()
