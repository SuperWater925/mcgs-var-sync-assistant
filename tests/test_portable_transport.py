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
        self.shells = {path for name in ("pwsh", "powershell.exe") if (path := shutil.which(name))}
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
        for module in (*source.rglob("*.py"), *source.joinpath("native").glob("*.json")):
            destination = self.scripts / module.relative_to(source)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(module, destination)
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
            for vector in (command, actual):
                self.assertEqual(vector[0], str(ps))
                options = vector[1:vector.index("-File")]
                self.assertIn("-NoProfile", options)
                self.assertEqual(options.count("-ExecutionPolicy"), 1)
                self.assertEqual(options[options.index("-ExecutionPolicy") + 1], "Bypass")
            self.assertEqual(actual[-3:], ["-File", str(self.scripts / "stu_project.ps1"), action])
            self.assertEqual(env["MCGS_PYTHON"], sys.executable)
        if os.name == "nt":
            # Compare synthetic fingerprints only. No project, COM provider or editor.
            self.enterContext(patch.dict(os.environ, PSExecutionPolicyPreference="Restricted"))
            sample = self.work / "指纹 样例.json"
            sample.write_text(json.dumps(dict(sha256="a" * 64, fingerprints={"System": {"ObjData": {}}})))
            for provider in ("auto", "Microsoft.Jet.OLEDB.4.0", "Microsoft.ACE.OLEDB.23.0"):
                with self.subTest(provider=provider):
                    result = mcgs_stu_bridge._ps(self.work, "compare", "-Left", sample, "-Right", sample,
                                                 "-Provider", provider)
                    self.assertTrue(result["equal"])
                    self.assertFalse(result["source_written"])
                    self.assertEqual(os.environ["PSExecutionPolicyPreference"], "Restricted")

    @unittest.skipUnless(os.name == "nt", "Windows ACE worker dispatch")
    def test_cross_bitness_probe_sets_policy_before_encoded_command(self):
        runtime = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts/ace-runtime.ps1"
        worker = self.work / "示例 运行时.ps1"
        worker.write_text(
            "[IO.File]::WriteAllLines($env:ARGV_CAPTURE, [string[]]$args)\n"
            "$global:LASTEXITCODE=0\n"
            "'{\"process_bits\":32,\"providers\":[\"Stub\"]}'\n", encoding="utf-8-sig")
        self.assertTrue(self.shells)
        for shell in self.shells:
            with self.subTest(shell=shell):
                capture = self.work / (Path(shell).name + ".txt")
                env = dict(os.environ, ARGV_CAPTURE=str(capture), MCGS_ACE_PWSH=str(worker),
                           ACE_SCRIPT=str(runtime), PSExecutionPolicyPreference="Restricted")
                script = (". $env:ACE_SCRIPT; function Get-McgsAceProviders { @() }; "
                          "if ((Get-McgsAceWorker).path -ne $env:MCGS_ACE_PWSH) { exit 1 }")
                subprocess.run([shell, "-NonInteractive", "-NoProfile", "-ExecutionPolicy", "Bypass",
                                "-Command", script], cwd=self.work, env=env, capture_output=True, check=True,
                               timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
                args = capture.read_text(encoding="utf-8-sig").splitlines()
                self.assertEqual(args[:-1], ["-NonInteractive", "-NoProfile", "-ExecutionPolicy",
                                             "Bypass", "-EncodedCommand"])
                self.assertTrue(args[-1])

    def test_local_pointer_takes_precedence_over_unrelated_bundles(self):
        source = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering"
        launcher = self.skill / "run.ps1"
        shutil.copyfile(source / "run.ps1", launcher)
        script = self.scripts / "turnkey.py"
        script.write_text("import os,sys,json; print(json.dumps([os.environ['MCGS_BUNDLE_ROOT'],sys.argv[1:]]))")
        unrelated = self.work / "other"
        unrelated.mkdir()
        for directory in (self.bundle, unrelated):
            (directory / "bundle.json").write_text(json.dumps({"schema": "mcgs-turnkey-bundle/v1", "portable": True}))
        env = dict(os.environ, MCGS_BUNDLE_ROOT=str(unrelated), MCGS_PYTHON=sys.executable)
        expected = self.bundle.resolve()
        if os.name == "nt":
            self.assertTrue(self.shells)
        for shell in self.shells:
            with self.subTest(shell=shell):
                command = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-File", str(launcher), "turnkey", "--help"]
                result = subprocess.run(command, capture_output=True, env=env, cwd=self.work, timeout=20,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.assertEqual(result.returncode, 0, result.stderr)
                selected, arguments = json.loads(result.stdout)
                self.assertEqual(Path(selected).resolve(), expected)
                self.assertEqual(arguments, ["--help"])
                invalid = subprocess.run([*command, "--bundle-root", str(unrelated)], capture_output=True,
                                         env=env, cwd=self.work, timeout=20,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.assertNotEqual(invalid.returncode, 0)
                self.assertFalse(invalid.stdout.strip())

    def test_missing_portable_script_never_invokes_the_legacy_launcher(self):
        command = [*tool_runner.bridge_command(self.skill), "baseline"]
        with patch.object(subprocess, "run") as child, self.assertRaises(ValueError):
            tool_runner.run_json(command, cwd=self.work)
        child.assert_not_called()
        self.bundle_gate.return_value = None
        env = {}
        self.assertEqual(tool_runner.bridge_transport(command, env), (command, "baseline"))
        self.assertEqual(env, {})
