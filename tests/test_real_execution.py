"""Track W contract at the loopback IPC boundary, with no live editor calls."""
from dataclasses import replace
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from engine.core.execution import evidence
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig, CanonicalTagIR, HMI_MODES, SyncPlan
from engine.server import EngineServer
from tests.test_s7_cache import _AVAILABLE, _hashes, isolated_sample, s7_cache, stu


class NativeIPC(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="real-ipc-")
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.db = self.work / "execution.sqlite3"
        # This suite runs on a working machine. Never attach to a real editor.
        processes = patch("engine.adapters.hmi.auto_route._stu_processes", return_value={})
        self.processes = processes.start()
        self.addCleanup(processes.stop)

    def start(self):
        self.server = EngineServer(self.db, port=0)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)

    def request(self, suffix, data=None, status=200):
        client = HTTPConnection(*self.server.server_address, timeout=180)
        try:
            client.request("GET" if data is None else "POST", "/api/" + suffix,
                           None if data is None else json.dumps(data), {"Content-Type": "application/json"})
            response = client.getresponse()
            raw = response.read().decode()
            result = json.loads(raw)
            self.assertEqual(response.status, status, result.get("error"))
            self.assertNotIn('"simulated":true', raw)
            self.assertNotIn('tia_tags_manifest.json', raw)
            self.assertNotIn('symbols.aglink', raw)
            return result
        finally:
            client.close()

    def check(self, obj, mode, supported=True):
        for row in (obj, obj["receipt"]):
            self.assertEqual((row["hmi_mode"], row["execution_mode"]), ("auto", mode))
            self.assertIs(row["real_write_supported"], supported)
            self.assertIs(row["native_compile_verified"], False)

    def test_old_watch_and_fake_ids_cannot_write_a_real_project(self):
        self.assertEqual(HMI_MODES, ("auto", "offline_mcs", "online_stu", "offline_mcp", "online_pro"))
        with self.assertRaises(ValueError):
            BindingConfig(hmi_mode="simulation")
        db = RegistryDB(self.db)
        b = db.save_binding(BindingConfig(auto_watch_enabled=True, hmi_project_path="legacy.MCS"))
        db.save_mappings(b.binding_id, [CanonicalTagIR(canonical_key="tia::Old", hmi_var_id=42)])
        plan = SyncPlan(binding_id=b.binding_id)
        db.begin_run(b, plan.run_id, "watch")
        db.save_plan(plan, "pending_confirmation", "old")
        db.close()
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE project_bindings SET hmi_mode='simulation'")
        conn.close()
        self.start()
        saved, = self.request("bindings")["bindings"]
        self.check(saved, "auto")
        self.assertFalse(saved["auto_watch_enabled"])
        self.assertFalse(self.request("health")["active_watchers"])
        ledger = self.server.engine.db
        self.assertEqual(ledger.list_mappings(b.binding_id), [])
        self.assertIsNone(ledger.current_run_id(b.binding_id))
        self.assertEqual(ledger.get_run(b.binding_id, plan.run_id)["status"], "superseded")
        self.check(self.request("events")["events"][-1], "auto")
        self.processes.assert_not_called()

    def test_reject_paths_and_private_overrides_even_in_auto_mode(self):
        self.start()
        payload = dict(name="只读", plc_project_path="p.ap21", hmi_project_path="x.MCS")
        for key in ("collector_path", "ifa_tool", "ifa_addr", "skill_root"):
            self.request("bindings", dict(payload, plc_filter={key: "bad"}), 400)
        for key in ("connection", "scope_config", "aglink_cache", "cache_receipt"):
            self.request("bindings", dict(payload, hmi_options={key: "bad"}), 400)
        for path in (r"\\server\share\proj.MCS", r"\\.\NUL.MCS", "NUL.MCS", "dir/COM1/a.MCS"):
            for key in ("hmi_project_path", "plc_project_path"):
                self.request("bindings", dict(payload, **{key: path}), 400)
        b = self.request("bindings", dict(payload, hmi_options={"device_row": 1}, hmi_driver=None))["binding"]
        self.check(b, "auto")
        self.assertEqual(b["hmi_options"], {"device_row": 1})
        self.processes.assert_not_called()

    def test_compile_evidence_never_inferred_from_online_mode(self):
        for system, mode in (("mcgs_stu", "online_stu"), ("mcgs_pro", "online_pro")):
            config = BindingConfig(hmi_platform=system)
            route = replace(config, hmi_mode=mode)
            ok = dict(native_compile_verified=True, errors=0, committed=True)
            self.assertTrue(evidence(config, route, ok, committed=True)["native_compile_verified"])
            for bad in ({}, dict(native_compile_verified=True), dict(ok, errors=False), dict(ok, errors=1),
                        dict(ok, dry_run=True), dict(ok, committed=False)):
                self.assertFalse(evidence(config, route, bad, committed=True)["native_compile_verified"])
            self.assertFalse(evidence(config, route, ok)["native_compile_verified"])

    @unittest.skipUnless(_AVAILABLE, "需要空白 Stu 工程与已验证 V21 同源符号缓存")
    def test_zero_channels_auto_driver_http_add_readback_and_rollback(self):
        before = _hashes()
        self.addCleanup(lambda: self.assertEqual(before, _hashes()))
        # A Chinese MCS filename alone does not reproduce the hidden pwsh
        # transport bug. The ledger determines the ACE worker directory.
        self.work = self.work / "同步测试 中文"
        self.db = self.work / "ledger" / "registry.sqlite3"
        self.db.parent.mkdir(parents=True)
        cfg, raw = isolated_sample(self.work)
        project = Path(cfg.hmi_project_path)
        original = stu._sha(project)
        self.start()
        data = dict(name=cfg.name, plc_project_path=cfg.plc_project_path, plc_cpu="",
                    hmi_project_path=cfg.hmi_project_path, hmi_device=cfg.hmi_device,
                    plc_filter={"raw_root": str(raw)}, s7plus_direction_policy="tia",
                    hmi_mode="auto", hmi_driver=None, hmi_options=None)
        with patch("engine.adapters.hmi.s7_cache._generate", wraps=s7_cache._generate) as generator:
            saved = self.request("bindings", data)["binding"]
            self.check(saved, "auto")
            self.assertEqual(saved["hmi_options"], {})
            base = "bindings/" + saved["binding_id"] + "/"
            view = self.request(base + "scan", {})
            self.check(view, "offline_mcs")
            self.check(view["plan"], "offline_mcs")
            self.assertEqual((view["channel_count"], view["variable_count"]), (0, 4))
            names = {"Clock_Byte", "I8_7", "Q13_7"}
            ids = [i["item_id"] for i in view["plan"]["items"] if i["symbolic_path"] in names]
            self.assertEqual(len(ids), 3)
            self.assertEqual(stu._sha(project), original)
            cache, = self.server.engine.root.glob("cache/s7plus/*/symbols.aglink")
            saved_cache = cache.read_bytes()
            try:
                cache.write_bytes(saved_cache + b"stale")
                self.request(base + "apply", dict(run_id=view["run_id"], item_ids=ids), 400)
                self.assertEqual(self.request(base + "backups")["backups"], [])
                self.assertEqual(stu._sha(project), original)
            finally:
                cache.write_bytes(saved_cache)
            result = self.request(base + "apply", dict(run_id=view["run_id"], item_ids=ids))
            self.check(result, "offline_mcs")
            receipt = result["receipt"]
            self.assertEqual(result["applied_count"], 3)
            self.assertTrue(receipt["independent_readback"] and receipt["zero_dangling_channels"])
            self.assertEqual((receipt["table_count"], receipt["channel_count"], receipt["variable_count"],
                              receipt["dangling_channel_count"]), (12, 3, 7, 0))
            self.assertEqual(receipt["project_sha256"], stu._sha(project))
            print("Verified blank Stu HTTP import", original, "->", receipt["project_sha256"], flush=True)
            self.assertEqual({c.hmi_var_name for c in stu.read_offline(cfg)[0]},
                             {"设备0_PLC_Tags_默认变量表_" + n for n in names})
            run, = self.request(base + "runs")["runs"]
            self.check(run, "offline_mcs")
            self.check(run["plan"], "offline_mcs")
            self.assertEqual(run["receipt"]["project_sha256"], receipt["project_sha256"])
            for record in self.request("events")["events"]:
                self.check(record, "offline_mcs")
            self.check(self.request(base + "adopt-baseline", dict(run_id=view["run_id"])), "offline_mcs")
            # Replay a smaller PLC inventory from the same verified symbol tree.
            # Keep the real addresses, comments and native-selection checks.
            engine = self.server.engine
            plc = engine._plc(engine.db.get_binding(saved["binding_id"]))
            collect = plc.collect

            def second_inventory(*args, **kwargs):
                return [tag for tag in collect(*args, **kwargs)
                        if tag.symbolic_path in {"Clock_Byte", "Q13_6"}]

            with patch.object(plc, "collect", side_effect=second_inventory):
                edit = self.request(base + "scan", {})
            self.assertEqual(edit["plan"]["summary"]["by_action"], {"DELETE": 1, "RENAME_CANDIDATE": 1})
            selected = [i["item_id"] for i in edit["plan"]["items"]]
            updated = self.request(base + "apply", dict(run_id=edit["run_id"], item_ids=selected,
                                                        allow_static_cleanup=True))
            self.check(updated, "offline_mcs")
            mixed = updated["receipt"]
            self.assertTrue(mixed["references_rechecked"] and mixed["independent_readback"])
            self.assertEqual((mixed["table_count"], mixed["channel_count"], mixed["variable_count"],
                              mixed["dangling_channel_count"]), (12, 2, 6, 0))
            self.assertEqual(mixed["removed_var_ids"], [5])
            new, = mixed["renamed_variables"]
            self.assertEqual((new["var_id"], new["old_name"], new["new_name"]), (6, "设备0_PLC_Tags_默认变量表_Q13_7",
                                                                           "设备0_PLC_Tags_默认变量表_Q13_6"))
            self.assertEqual(len(self.request(base + "backups")["backups"]), 2)
            undo = self.request(base + "rollback/" + updated["backup_id"], {})
            self.assertEqual(undo["sha256"], receipt["project_sha256"])
            self.assertEqual(stu._sha(project), receipt["project_sha256"])
            restored = self.request(base + "rollback/" + result["backup_id"], {})
            self.check(restored, "offline_mcs")
            self.assertEqual(stu._sha(project), original)
            self.assertEqual(stu._sha(Path(str(project) + ".bak")), original)
            self.assertEqual(stu.read_offline(cfg)[0], [])
            generator.assert_called_once()
            self.assertTrue(self.processes.called)
