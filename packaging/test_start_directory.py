"""Exercise the launcher in a disposable package with a loopback health stub."""
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer


LAUNCHER = Path(__file__).resolve().parents[1] / "scripts/Start-PlcMcgsSync.ps1"
POWERSHELL = (os.environ.get("PLCMCGSSYNC_TEST_POWERSHELL") or
              shutil.which("powershell.exe") or shutil.which("pwsh.exe"))
SYSTEM_PYTHON = r"C:\Python 3\python.exe"


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(self.path)
        self.send_response(200)
        self.end_headers()
        body = dict(self.server.health)
        if len(self.server.requests) > 1:
            body.update(self.server.changes)
        self.wfile.write(json.dumps(body, ensure_ascii=False).encode())

    def log_message(self, *args):
        pass


MOCKS = r"""
function Get-NetTCPConnection($LocalAddress, $LocalPort, $State) {
    if ($LocalAddress -ne '127.0.0.1' -or $LocalPort -ne $env:MOCK_PORT -or $State -ne 'Listen') {
        throw 'Unexpected listener query'
    }
    foreach ($number in $env:MOCK_LISTENERS.Split(',')) {
        [pscustomobject]@{ OwningProcess = [int]$number }
    }
}
function Get-CimInstance($ClassName, $Filter) {
    if ($ClassName -ne 'Win32_Process' -or $Filter -ne 'ProcessId = 424242') { throw 'Unexpected PID' }
    Write-Host 'READ_COMMAND'
    [pscustomobject]@{ CommandLine = $env:MOCK_COMMAND }
}
function Get-WmiObject { throw 'No real WMI queries' }
function Get-Process($Id) {
    if ($Id -ne 424242) { throw 'Unexpected PID' }
    $proc = [pscustomobject]@{
        StartTime = [datetime]::new(638000000001234567, [DateTimeKind]::Utc)
        Handle = 100
        Path = $env:MOCK_IMAGE
        HasExited = $env:MOCK_EXITED -eq '1'
    }
    $proc | Add-Member ScriptMethod Dispose {} -PassThru
}
function Get-DesktopOutput($Root, [switch]$AllowDebug) {
    if (-not $AllowDebug) { throw 'Missing AllowDebug' }
    Join-Path $Root 'Debug'
}
function Resolve-EnginePython($Root, $PythonPath) { return $PythonPath }
function Start-Process($FilePath, $ArgumentList) {
    if ($FilePath -notlike '*\Debug\PlcMcgsSync.App.exe') { throw 'Unexpected Start-Process' }
    Write-Host "MOCK_DESKTOP $ArgumentList"
}
function Stop-Process { throw 'Unexpected Stop-Process' }
"""

RUN = r"""
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Stop'
try {
    $result = & .\scripts\Start-PlcMcgsSync.ps1 -Port ([int]$env:MOCK_PORT) @args
    if ($result) { $result | ConvertTo-Json -Compress }
} catch {
    [Console]::WriteLine($_.Exception.Message)
    exit 1
}
"""


@unittest.skipUnless(os.name == "nt" and POWERSHELL, "Windows launcher")
class StartDirectory(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = tmp / "同步 助手"
        self.old = tmp / "同步 助手-old"
        for folder in ("scripts", "packaging", "engine/state"):
            (self.root / folder).mkdir(parents=True)
        shutil.copyfile(LAUNCHER, self.root / "scripts" / LAUNCHER.name)
        (self.root / "packaging/Portable-Inventory.ps1").write_text(MOCKS, encoding="utf-8-sig")
        (self.root / "run.ps1").write_text(RUN, encoding="utf-8-sig")
        (self.root / "engine/cli.py").touch()
        for _ in range(20):
            port = 49152 + secrets.randbelow(16384)
            try:
                self.server = HTTPServer(("127.0.0.1", port), Health, bind_and_activate=False)
                self.server.allow_reuse_address = False
                self.server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                self.server.server_bind()
                self.server.server_activate()
                break
            except OSError:
                self.server.server_close()
        else:
            self.fail("No free loopback test port")
        self.addCleanup(self.server.server_close)
        self.db = self.root / "engine/state/registry.sqlite3"
        self.server.health = dict(
            ok=True, service="PlcMcgsSync.Engine", version="0.1.3", active_watchers=[],
            code_root=str(self.root), db_path=str(self.db), pid=424242, instance_id="abc123",
            python_executable=SYSTEM_PYTHON, process_started_at="2022-09-28T22:13:20.123456+00:00",
        )
        self.server.changes = {}
        self.server.requests = []
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.port = port
        self.prefix = self.root / f"engine/state/engine.{port}"

    def command(self, image=SYSTEM_PYTHON, db=None):
        return f'"{image}" -B -X utf8 -m engine.cli serve --port {self.port} --db "{db or self.db}"'

    def launch(self, *args, command=None, image=SYSTEM_PYTHON, listeners="424242", exited=False, requests=None):
        state = self.prefix.parent
        self.server.requests.clear()
        before = {p: p.read_bytes() for p in state.iterdir()}
        proc = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", "run.ps1", *(args or ("-EngineOnly",))],
            env=dict(os.environ, MOCK_PORT=str(self.port), MOCK_COMMAND=self.command(image) if command is None else command,
                     MOCK_IMAGE=image, MOCK_LISTENERS=listeners, MOCK_EXITED=str(int(exited))),
            cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15,
            encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(before, {p: p.read_bytes() for p in state.iterdir()})
        if requests is None:
            requests = 0 if "-DryRun" in args else (1 if proc.returncode else 2)
        self.assertEqual(self.server.requests, ["/api/health"] * requests, proc.stdout)
        return proc

    def assert_blocked(self, proc, reason):
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        for message in ("旧目录", "停止旧服务", "停止-昆仑通态变量同步助手.cmd", "核对旧 python.exe",
                        str(self.port), str(self.root), reason):
            self.assertIn(message, proc.stdout)
        self.assertNotIn("已复用", proc.stdout)
        self.assertNotIn("MOCK_DESKTOP", proc.stdout)

    def assert_reused(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn('"Started":false', proc.stdout)
        self.assertIn('"ProcessId":424242', proc.stdout)
        self.assertIn('"InstanceId":"abc123"', proc.stdout)
        self.assertIn("READ_COMMAND", proc.stdout)
        self.assertIn("已复用", proc.stdout)

    def owner(self, ticks="638000000000000000", db=None):
        owner = dict(pid=424242, startTicks=ticks, project=str(self.root), port=self.port,
                     db=str(db or self.root / "engine/state/custom.sqlite3"), host="127.0.0.1")
        Path(f"{self.prefix}.owner.json").write_text(json.dumps(owner), encoding="utf-8")
        Path(f"{self.prefix}.pid").write_text("424242", encoding="ascii")

    def test_standard_system_python_and_default_db(self):
        self.assert_reused(self.launch(command=f'python.exe -B -m engine.cli serve --port={self.port}'))

    def test_cli_common_options_on_either_side_of_serve(self):
        db = self.root.parent / "外置 = 台账.sqlite3"
        self.server.health["db_path"] = str(db)
        collector = self.root / "采集器 --db=example.exe"
        for options in (
            ["--db", db, "serve", "--port", self.port],
            ["--collector", collector, f"--db-path={db}", "serve", "--host=localhost", "--port", self.port],
            ["--db-path", db, "serve", f"--collector={collector}", f"--port={self.port}"],
            ["--collector=serve", "serve", "--port", self.port, "--db", db],
            ["serve", "--allow-real-binding", '编号 "甲"', "--port", self.port, "--collector", collector,
             "--db", db, "--allow-real-binding=--db", "--host", "127.0.0.1"],
            ["--coll", collector, "serve", "--po", self.port, "--db-pa", db, "--ho", "LOCALHOST"],
            ["serve", "--db", db, "--allow-real-binding", "末尾反斜杠 \\", f"--port=+{self.port:_}"],
        ):
            cmd = subprocess.list2cmdline([SYSTEM_PYTHON, "-B", "-Xutf8", "-m", "engine.cli", *map(str, options)])
            with self.subTest(cmd=cmd):
                self.assert_reused(self.launch("-EngineOnly", "-DbPath", str(db), command=cmd))

    def test_cli_ephemeral_port_still_requires_unique_listener(self):
        cmd = f'python -m engine.cli --db="{self.db}" serve --port 0'
        self.assert_reused(self.launch(command=cmd))
        self.assert_blocked(self.launch(command=cmd, listeners="777"), "监听 PID")

    def test_cli_global_db_and_alias_must_agree_with_identity(self):
        cmd = f'python -m engine.cli --db "{self.db}" serve --port {self.port}'
        self.assert_blocked(self.launch(command=cmd.replace(str(self.db), str(self.old / "old.db"))), "命令行台账")
        for extra in (f'--db-path="{self.db}"', f"--port={self.port}", "--host localhost --host localhost",
                      "--collector a --collector b"):
            with self.subTest(extra=extra):
                self.assert_blocked(self.launch(command=f"{cmd} {extra}"), "重复指定")

    def test_cli_unknown_or_misplaced_arguments_are_named(self):
        for tail, reason in (
            ("--unexpected x serve", "--unexpected"), ("serve --debug=yes", "--debug"),
            ("serve --HOST localhost", "--HOST"), ("serve extra", "extra"), ("serve serve", "重复"),
            (f"serve --po\u00adrt {self.port}", "无法识别"), ("serve --help", "只显示帮助"),
            ("--port 1234 serve", "--port 只能在 serve 后"),
            ("--host localhost serve", "--host 只能在 serve 后"),
            ("--allow-real-binding a serve", "--allow-real-binding 只能在 serve 后"),
            ("--d=x serve", "歧义"), ("serve --h=localhost", "歧义"),
        ):
            with self.subTest(tail=tail):
                self.assert_blocked(self.launch(command=f"python -m engine.cli {tail}"), reason)

    def test_cli_missing_values_and_invalid_syntax(self):
        for tail, reason in (
            ("--db --collector tool serve", "--db 缺少参数值"),
            ("serve --collector --port 1234", "--collector 缺少参数值"),
            ("serve --collector=", "--collector 缺少参数值"),
            ('serve --allow-real-binding ""', "--allow-real-binding 缺少参数值"),
            ("serve --port", "--port 缺少参数值"),
            ("serve --port=65536", "--port 无效"), ("serve --port=xyz", "--port 无效"),
            ("serve --port=-1", "--port 无效"), ("serve --port=2147483648", "--port 无效"),
            ('serve --db "unterminated', "引号"), ("--collector serve", "缺少 serve"),
        ):
            with self.subTest(tail=tail):
                self.assert_blocked(self.launch(command=f"python -m engine.cli {tail}"), reason)

    def test_case_and_directory_separator_normalization(self):
        self.server.health.update(code_root=self.root.as_posix().upper() + "//",
                                  db_path=self.db.as_posix().upper(),
                                  python_executable=SYSTEM_PYTHON.upper(),
                                  process_started_at="2022-09-28T22:13:20.123456Z")
        self.server.changes.update(code_root=str(self.root) + "\\", db_path=str(self.db))
        self.assert_reused(self.launch("-EngineOnly", "-Host", "localhost", "-DbPath", str(self.db)))

    def test_same_directory_implicit_custom_db_passed_to_desktop(self):
        db = self.root / "engine/state/custom.sqlite3"
        self.server.health["db_path"] = str(db)
        proc = self.launch("-Minimized", command=self.command(db=db))
        self.assert_reused(proc)
        self.assertIn(f'MOCK_DESKTOP --port {self.port} --minimized --host 127.0.0.1 --db "{db}"', proc.stdout)

    def test_relative_caller_path_and_external_db(self):
        db = self.root.parent / "外部 台账.sqlite3"
        self.server.health["db_path"] = str(db)
        cmd = f'"{SYSTEM_PYTHON}" -B -m engine.cli serve --db-path="{db}" --port={self.port}'
        self.assert_reused(self.launch("-EngineOnly", "-DbPath", r"..\外部 台账.sqlite3", command=cmd))

    def test_portable_external_db_and_matching_record(self):
        image = str(self.root / "runtime/python/python.exe")
        db = self.root.parent / "外部 台账.sqlite3"
        self.owner(db=db, ticks="638000000001234567")
        self.server.health.update(python_executable=image, db_path=str(db))
        self.assert_reused(self.launch("-EngineOnly", "-DbPath", str(db), image=image,
                                       command=self.command(image, db)))

    def test_old_code_root_cannot_claim_current_db_before_desktop(self):
        self.server.health["code_root"] = str(self.root / ".." / self.old.name)
        proc = self.launch("-Minimized")
        self.assert_blocked(proc, "code_root")
        self.assertIn(self.old.name, proc.stdout)

    def test_shared_external_db_cannot_prove_root(self):
        db = self.root.parent / "外部 台账.sqlite3"
        self.server.health.update(code_root=str(self.old), db_path=str(db))
        self.assert_blocked(self.launch("-EngineOnly", "-DbPath", str(db), command=self.command(db=db)), "code_root")

    def test_explicit_db_change_is_not_silent(self):
        other = self.root / "engine/state/other.sqlite3"
        proc = self.launch("-Minimized", "-DbPath", str(other))
        self.assert_blocked(proc, "-DbPath")
        self.assertIn(str(other), proc.stdout)
        self.assertIn(str(self.db), proc.stdout)

    def test_invalid_caller_db_before_health_and_desktop(self):
        for path in (str(self.root), "missing\\", "missing/", "invalid?.db", f"{self.prefix}.owner.json"):
            with self.subTest(path=path):
                proc = self.launch("-Minimized", "-DbPath", path, requests=0)
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertNotIn("MOCK_DESKTOP", proc.stdout)
                self.assertIn("台账" if path.endswith(".json") else "DbPath", proc.stdout)

    def test_legacy_owner_and_command_never_replace_code_root(self):
        self.owner(ticks="638000000001234567", db=self.db)
        del self.server.health["code_root"]
        self.assert_blocked(self.launch(), "code_root")
        self.server.health = dict(ok=True, service="PlcMcgsSync.Engine")
        for folder in self.root, self.old:
            with self.subTest(folder=folder):
                image = str(folder / "runtime/python/python.exe")
                cmd = f'"{image}" -B -X utf8 -m engine.cli serve --port {self.port}'
                self.assert_blocked(self.launch(command=cmd, image=image), "code_root")

    def test_missing_identity_fields(self):
        for field in ("code_root", "db_path", "pid", "instance_id", "python_executable", "process_started_at", "version"):
            with self.subTest(field=field):
                saved = self.server.health.pop(field)
                self.assert_blocked(self.launch(), field)
                self.server.health[field] = saved

    def test_malformed_fields(self):
        for field, bad in (
            ("code_root", "."), ("db_path", "engine/state/registry.sqlite3"),
            ("db_path", str(self.root)), ("db_path", str(self.db) + "\\"),
            ("db_path", str(self.root / "NUL.db")), ("db_path", f"{self.prefix}.pid"),
            ("db_path", r"\\.\local\file.db"), ("db_path", r"C:\..\file.db"),
            ("python_executable", "python.exe"),
            ("pid", "424242"), ("pid", -1), ("pid", 424242.0), ("instance_id", "  "), ("version", ""),
            ("process_started_at", "not-a-date"), ("process_started_at", "2022-09-28T22:13:20.123456"),
            ("process_started_at", "2022-09-29T06:13:20.123456+08:00"),
        ):
            with self.subTest(field=field, bad=bad):
                saved = self.server.health[field]
                self.server.health[field] = bad
                self.assert_blocked(self.launch(), field)
                self.server.health[field] = saved

    def test_listener_pid_must_match_uniquely(self):
        for listeners in ("1234", "424242,1234"):
            with self.subTest(listeners=listeners):
                self.assert_blocked(self.launch(listeners=listeners), "监听 PID")

    def test_pid_reused_even_one_microsecond_later(self):
        self.owner(db=self.db)
        self.server.health["process_started_at"] = "2022-09-28T22:13:20.123455Z"
        self.assert_blocked(self.launch(), "process_started_at")

    def test_interpreter_mismatch_with_real_process(self):
        self.assert_blocked(self.launch(image=str(self.root / "python.exe")), "python_executable")

    def test_old_portable_python_cannot_claim_current_root(self):
        image = str(self.old / "runtime/python/python.exe")
        self.server.health["python_executable"] = image
        self.assert_blocked(self.launch(image=image), str(self.old))

    def test_conflicting_command_line(self):
        self.owner(ticks="123")
        for cmd, reason in (
            (self.command(image=str(self.old / "python.exe")), "命令行解释器"),
            (self.command(db=self.old / "engine/state/registry.sqlite3"), "命令行台账"),
            (self.command(db="engine/state/registry.sqlite3"), "命令行台账"),
            (self.command().replace(str(self.port), "4321"), "端口不符"),
            (self.command() + " --host ::1", "地址或端口"),
            (self.command() + f' --db-path="{self.db}"', "重复指定"),
            ("python.exe -m other.cli serve", "启动格式"),
            ("", "启动格式"),
        ):
            with self.subTest(cmd=cmd):
                proc = self.launch(command=cmd)
                self.assert_blocked(proc, reason)
                self.assertIn("READ_COMMAND", proc.stdout)

    def test_instance_changes_during_verification(self):
        for changes in ({"instance_id": "ABC123"}, {"pid": 4321}, {"python_executable": str(self.old / "python.exe")},
                        {"process_started_at": "2022-09-28T22:13:20.123457Z"}):
            with self.subTest(changes=changes):
                self.server.changes = changes
                self.assert_blocked(self.launch(requests=2), "instance_id")
        self.server.changes = {}
        self.assert_blocked(self.launch(exited=True, requests=2), "instance_id")

    def test_dry_run_keeps_debug_host_python_and_minimized(self):
        python = str(self.root / "mock python.exe")
        proc = self.launch("-DryRun", "-Minimized", "-Host", "[::1]", "-PythonPath", python)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        for token in ("Debug\\PlcMcgsSync.App.exe", "--host ::1", f'--python "{python}"', "--minimized"):
            self.assertIn(token, proc.stdout)


if __name__ == "__main__":
    unittest.main()
