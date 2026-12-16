"""Exercise the ZIP's interpreters without an editor, a project or an installed skill."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engine import bridge_paths
from engine.adapters.hmi import auto_route, mcgs_stu_bridge, mcgs_stu_freetag
from engine.adapters.hmi import stu_daemon, stu_python, tool_runner


class PortableTransport(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory())).resolve() / "便携 中文"
        self.skill = self.work / "bridges/mcgs-engineering"
        self.scripts = self.skill / "scripts"
        self.scripts.mkdir(parents=True)
        self.bundle = self.skill / "bundle"
        self.bundle.mkdir()
        self.pointer = self.skill / "turnkey-location.json"
        self.pointer.write_text('{"bundle_root":"bundle"}', encoding="utf8")
        # Exercise the transport independently of the separate release/digest tests.
        self.bundle_gate = self.enterContext(patch.object(tool_runner, "portable_bundle", return_value=self.bundle))
        self.enterContext(patch.dict(os.environ, HOME=str(self.work), USERPROFILE=str(self.work),
                                     LOCALAPPDATA=str(self.work), MCGS_ENGINEERING_ROOT=str(self.skill),
                                     MCGS_BUNDLE_ROOT="stale", MCGS_PYTHON="stale", PATH=""))
        (self.work / "portable_sibling.py").write_text("raise RuntimeError('untrusted cwd')")
        (self.scripts / "portable_sibling.py").write_text("trusted = True")

    def test_prepare_and_pro_sync_use_isolated_current_interpreter_without_path(self):
        stub = """
import json, os, portable_sibling, sys
print(json.dumps([sys.flags.isolated, portable_sibling.trusted, sys.argv[1:],
                  os.environ['MCGS_BUNDLE_ROOT'], os.environ['MCGS_PYTHON']]))
"""
        for name in ("turnkey.py", "sync_plc_to_hmi_online.py"):
            (self.scripts / name).write_text(stub)
        for family in ("stu", "pro"):
            args = ["prepare-online", "--family", family, "--pid", "38", "--no-download"]
            receipt = auto_route._ps(self.work, "turnkey", *args)
            self.assertEqual(receipt, [1, True, args, str(self.bundle), sys.executable])
        pro = ["sync", "--family", "pro", "--tags-file", "中文 清单.json", "--dry-run"]
        env = dict(os.environ)
        argv, action = tool_runner.bridge_transport(
            [*tool_runner.bridge_command(self.skill), "sync-plc-online", *pro], env)
        self.assertIsNone(action)
        self.assertEqual(argv[:5], [sys.executable, "-I", "-B", "-X", "utf8"])
        result = subprocess.run(argv, cwd=self.work, env=env, capture_output=True, check=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=15)
        self.assertEqual(json.loads(result.stdout), [1, True, pro, str(self.bundle), sys.executable])
        self.assertFalse(list(self.scripts.rglob("*.pyc")))

    def test_stu_worker_uses_verified_pointer_when_launcher_is_not_shipped(self):
        self.enterContext(patch.object(bridge_paths, "portable_bundle", return_value=self.bundle))
        (self.scripts / "stu_native_client.py").write_text("""
import json, portable_sibling, sys
def main():
    print(json.dumps([portable_sibling.trusted, sys.argv[1:]]))
""")
        self.addCleanup(stu_daemon.close_stu)
        pid = stu_daemon.warm_stu()
        for arg in ("示例一", "示例二"):
            argv = stu_python.direct_argv(self.skill / "run.ps1", "native-engineering", "--family", "stu", arg)
            result = stu_daemon.run_stu(argv, cwd=self.work, env=None, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), [True, [arg]])
            self.assertEqual(stu_daemon.warm_stu(), pid)

    def test_repository_clients_can_parse_help_with_no_vendor_or_installed_interpreter(self):
        source = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts"
        for name in ("turnkey.py", "turnkey_installation.py", "sync_plc_to_hmi_online.py",
                     "stu_native_client.py", "stu_project_lifecycle.py"):
            shutil.copyfile(source / name, self.scripts / name)
        commands = [
            ["turnkey", "prepare-online", "--family", "stu", "--no-download", "--help"],
            ["sync-plc-online", "sync", "--family", "pro", "--help"],
        ]
        for command in commands:
            env = dict(os.environ)
            argv, _ = tool_runner.bridge_transport([*tool_runner.bridge_command(self.skill), *command], env)
            result = subprocess.run(argv, env=env, cwd=self.work, capture_output=True, timeout=15,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(b"--family", result.stdout)
        self.enterContext(patch.object(bridge_paths, "portable_bundle", return_value=self.bundle))
        self.addCleanup(stu_daemon.close_stu)
        for args in (("native-engineering", "--family", "stu"), ("sync-plc-online", "sync")):
            cmd = stu_python.direct_argv(self.skill / "run.ps1", *args, "--help")
            result = stu_daemon.run_stu(cmd, cwd=self.work, env=None, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--connection", result.stdout)

    def test_ace_uses_system_host_and_explicit_embedded_archive_python(self):
        source = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts"
        (self.scripts / "native").mkdir()
        for name in ("stu_project.ps1", "ace-runtime.ps1", "project-family.ps1", "native/project_family.json"):
            shutil.copyfile(source / name, self.scripts / name)
        ps = Path(os.environ.get("SystemRoot", ".")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        self.enterContext(patch.dict(os.environ, MCGS_PWSH=str(ps)))
        for action in ("baseline", "apply", "compare"):
            env = dict(os.environ)
            command = [*mcgs_stu_freetag._ps(self.skill), action]
            actual, kind = tool_runner.bridge_transport(command, env)
            self.assertEqual(kind, action)
            self.assertEqual(actual[0], str(ps))
            self.assertEqual(actual[-3:], ["-File", str(self.scripts / "stu_project.ps1"), action])
            self.assertEqual(env["MCGS_PYTHON"], sys.executable)
        if os.name == "nt":
            # Compare synthetic fingerprints only. No project, COM provider or editor.
            sample = self.work / "指纹 样例.json"
            sample.write_text(json.dumps(dict(sha256="a" * 64, fingerprints={"System": {"ObjData": {}}})))
            result = mcgs_stu_bridge._ps(self.work, "compare", "-Left", sample, "-Right", sample)
            self.assertTrue(result["equal"])
            self.assertFalse(result["source_written"])

    def test_missing_portable_script_never_invokes_the_legacy_launcher(self):
        command = [*tool_runner.bridge_command(self.skill), "baseline"]
        with patch.object(subprocess, "run") as child, self.assertRaises(ValueError):
            tool_runner.run_json(command, cwd=self.work)
        child.assert_not_called()
        self.bundle_gate.return_value = None
        env = {}
        self.assertEqual(tool_runner.bridge_transport(command, env), (command, "baseline"))
        self.assertEqual(env, {})
