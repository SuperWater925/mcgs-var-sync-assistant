"""Subprocess isolation tests. No PID discovery, attachment, native client or editor."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from engine.adapters.hmi import stu_python as cli


class FastStuClientTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.folder = root / "回执"
        self.folder.mkdir()
        self.dispatcher = root / "run.ps1"
        self.dispatcher.write_text("throw 'must not call PowerShell'")
        self.scripts = root / "scripts"
        self.scripts.mkdir()
        (self.scripts / "trusted_sibling.py").write_text("origin = 'trusted'")
        (self.folder / "trusted_sibling.py").write_text("raise RuntimeError('untrusted cwd')")
        self.key = os.urandom(32)

    def _run(self, *args):
        env = {**os.environ, "PYTHONPATH": str(self.folder), "PLCMCGSSYNC_STU_KEY": self.key.hex()}
        env.pop("PLCMCGSSYNC_STU_REVIEW", None)
        return subprocess.run(cli.direct_argv(self.dispatcher, *args), cwd=self.folder,
                              capture_output=True, env=env, timeout=10, check=True,
                              encoding="utf-8-sig", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def test_native_client_preserves_argv_and_only_imports_trusted_siblings(self):
        (self.scripts / "stu_native_client.py").write_text("""
import json, sys, trusted_sibling
def main():
    print(json.dumps([trusted_sibling.origin, sys.argv[1:], sys.flags.isolated]))
    return 0
""")
        args = ["--connection", "连接文件.json", "inspect", "--id", "one"]
        result = self._run("native-engineering", "--family", "stu", *args)
        self.assertEqual(json.loads(result.stdout), ["trusted", args, 1])
        self.assertFalse((self.scripts / "__pycache__").exists())

    def test_sync_returns_the_cli_output_and_binds_only_verified_receipts(self):
        (self.scripts / "sync_plc_to_hmi_online.py").write_text("""
import json, sys
class OnlineStuBridge:
    def call(self, op, project, **kwargs):
        return dict(op=op, request_id='unique', ok=True)
def main():
    row = OnlineStuBridge().call("capabilities", "fixture", attest_engine=True)
    print(json.dumps([sys.argv[1:], row]))
    return 0
""")
        args = ["sync", "--dry-run", "--tags-file", "中文 路径"]
        result = self._run("sync-plc-online", *args)
        actual, row = json.loads(result.stdout)
        self.assertEqual(actual, args)
        signature = json.loads((self.folder / "stu_commands.json").read_bytes())["seal"]
        self.assertEqual(signature, cli.seal(self.key, {"unique": cli.digest(row)}))

    def test_dispatcher_subset_cannot_be_changed_by_unrelated_commands(self):
        for args in (("native-engineering", "--family", "pro"), ("sync-plc-online", "other"),
                     ("turnkey", "prepare-online")):
            with self.assertRaises(ValueError):
                cli.direct_argv(self.dispatcher, *args)
