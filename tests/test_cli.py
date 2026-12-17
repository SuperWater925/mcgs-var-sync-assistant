"""Run the public CLI in separate interpreters. All artifacts are temporary."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

HERE = Path(__file__).resolve().parent

_FIXTURE_CLI = """
from engine import cli
from tests.fake_hmi import install_fakes
native = cli.Orchestrator
cli.Orchestrator = lambda *args, **kw: install_fakes(native(*args, **kw))
raise SystemExit(cli.main())
"""


class CliTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory(dir=HERE)
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.db = self.root / "临时台账.db"

    def call(self, *cmd, code=0, direct=False):
        entry = ["engine/cli.py"] if direct else ["-m", "engine.cli"]
        if cmd[0] in {"scan", "apply", "rollback", "watch"}:
            entry = ["-c", _FIXTURE_CLI]
        options = ["--db", str(self.db)]
        args = [*cmd, *options] if direct else [*options, *cmd]
        result = subprocess.run([sys.executable, "-B", *entry, *map(str, args)], cwd=HERE.parent,
                                capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        lines = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertIs(lines[-1]["ok"], not code)
        return lines[-1]

    def test_cli_persistence_preview_apply_events_and_rollback(self):
        made = self.call("binding-add", "--name", "临时测试", "--plc-project", self.root / "模拟.ap21",
                         "--hmi-project", self.root / "模拟.MCS", "--device", "设备0", direct=True)
        bid = made["binding"]["binding_id"]
        self.assertEqual(made["binding"]["hmi_mode"], "auto")
        self.assertTrue(made["binding"]["real_write_supported"])
        self.assertEqual(self.call("binding-list")["bindings"], [made["binding"]])
        plan = self.call("scan", "--binding-id", bid, "--raw-root", HERE / "fixtures",
                         "--force-full")["plan"]
        self.assertTrue(plan["items"])
        self.assertEqual(plan["summary"]["auto_apply_count"], len(plan["items"]))
        cmd = ["apply", bid, "--run-id", plan["run_id"]]
        preview = self.call(*cmd, "--dry-run")
        self.assertEqual(preview["status"], "dry_run")
        self.assertFalse(preview["native_compile_verified"])
        self.assertEqual(preview["execution_mode"], "offline_mcs")
        self.assertEqual(self.call("backups", bid)["backups"], [])
        result = self.call(*cmd)
        self.assertEqual(result["applied_count"], len(plan["items"]))
        self.assertEqual(self.call("runs", bid)["runs"][0]["status"], "applied")
        self.assertEqual(self.call("scan", bid, "--raw-root", HERE / "fixtures")["plan"]["items"], [])
        restored = self.call("rollback", bid, "--backup-id", result["backup_id"])
        self.assertTrue(Path(restored["restored_path"]).is_file())
        self.assertFalse((self.root / "模拟.MCS").exists())
        self.assertFalse(self.call("watch", bid, "--seconds", "0.02")["watching"])
        self.assertFalse(self.call("binding-list")["bindings"][0]["auto_watch_enabled"])
        self.call("scan", bid, "--raw-root", HERE / "fixtures", "--auto-execute-safe")
        self.assertEqual(self.call("events")["events"][-1]["kind"], "auto_synced")
        self.assertEqual(self.call("binding-delete", bid)["deleted_id"], bid)
        self.assertIn("error", self.call("runs", bid, code=1))

    def test_json_config_and_confirm_selection(self):
        config = self.root / "binding.json"
        config.write_text(json.dumps(dict(name="仅确认", hmi_device="设备0", plc_project_path="模拟.ap21",
                                          plc_filter=dict(raw_root=str(HERE / "fixtures")),
                                          hmi_project_path="模拟.MCS", sync_policy="option_b")), encoding="utf-8")
        bid = self.call("binding-add", "--config", config)["binding"]["binding_id"]
        scan = self.call("scan", bid, "--auto-execute-safe")
        self.assertIsNone(scan["auto_applied_result"])
        args = ["apply", bid, "--run-id", scan["run_id"]]
        self.assertEqual(self.call(*args)["applied_count"], 0)
        result = self.call(*args, "--item-ids", "diff_001", "diff_002")
        self.assertEqual(result["applied_count"], 2)
