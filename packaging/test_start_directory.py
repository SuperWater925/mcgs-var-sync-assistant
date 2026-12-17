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
POWERSHELL = shutil.which("powershell.exe") or shutil.which("pwsh.exe")


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(self.server.health, ensure_ascii=False).encode())

    def log_message(self, *args):
        pass


MOCKS = r"""
function Get-NetTCPConnection($LocalAddress, $LocalPort, $State) {
    if ($LocalAddress -ne '127.0.0.1' -or $LocalPort -ne $env:MOCK_PORT -or $State -ne 'Listen') {
        throw 'Unexpected listener query'
    }
    [pscustomobject]@{ OwningProcess = 424242 }
}
function Get-CimInstance($ClassName, $Filter) {
    if ($ClassName -ne 'Win32_Process' -or $Filter -ne 'ProcessId = 424242') { throw 'Unexpected PID' }
    Write-Host 'READ_COMMAND'
    [pscustomobject]@{ CommandLine = $env:MOCK_COMMAND }
}
function Get-WmiObject { throw 'No real WMI queries' }
function Get-Process($Id) {
    if ($Id -ne 424242) { throw 'Unexpected PID' }
    $proc = [pscustomobject]@{ StartTime = [datetime]::new(638000000000000000, [DateTimeKind]::Utc) }
    $proc | Add-Member ScriptMethod Dispose {} -PassThru
}
function Get-DesktopOutput($Root, [switch]$AllowDebug) {
    if (-not $AllowDebug) { throw 'Missing AllowDebug' }
    Join-Path $Root 'Debug'
}
function Resolve-EnginePython($Root, $PythonPath) { return $PythonPath }
function Start-Process { throw 'Unexpected Start-Process' }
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
        self.server.health = dict(ok=True, service="PlcMcgsSync.Engine")
        self.server.requests = []
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.port = port
        self.prefix = self.root / f"engine/state/engine.{port}"

    def launch(self, *args, command=""):
        state = self.prefix.parent
        before = {p: p.read_bytes() for p in state.iterdir()}
        proc = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", "run.ps1", *(args or ("-EngineOnly",))],
            env=dict(os.environ, MOCK_PORT=str(self.port), MOCK_COMMAND=command),
            cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15,
            encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(before, {p: p.read_bytes() for p in state.iterdir()})
        self.assertEqual(self.server.requests, [] if "-DryRun" in args else ["/api/health"], proc.stdout)
        return proc

    def assert_blocked(self, proc):
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        for message in ("旧目录", "停止旧服务", "停止-昆仑通态变量同步助手.cmd", "核对旧 python.exe",
                        str(self.port), str(self.root)):
            self.assertIn(message, proc.stdout)
        self.assertNotIn("已复用", proc.stdout)

    def assert_reused(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn('"Started":false', proc.stdout)
        self.assertIn("已复用", proc.stdout)

    def owner(self, ticks="638000000000000000", db=None):
        owner = dict(pid=424242, startTicks=ticks, project=str(self.root), port=self.port,
                     db=str(db or self.root / "engine/state/custom.sqlite3"), host="127.0.0.1")
        Path(f"{self.prefix}.owner.json").write_text(json.dumps(owner), encoding="utf-8")
        Path(f"{self.prefix}.pid").write_text("424242", encoding="ascii")

    def test_old_health_path_blocks_before_desktop(self):
        self.server.health["db_path"] = str(self.root / ".." / self.old.name / "engine/state/registry.sqlite3")
        proc = self.launch("-Minimized")
        self.assert_blocked(proc)
        self.assertIn(str(self.old), proc.stdout)

    def test_same_health_path_reuses_custom_db(self):
        self.server.health["db_path"] = (self.root / "engine/state/custom.sqlite3").as_posix().upper()
        self.assert_reused(self.launch("-EngineOnly", "-Host", "localhost"))

    def test_legacy_owner_matches_live_listener(self):
        self.owner()
        proc = self.launch()
        self.assert_reused(proc)
        self.assertNotIn("READ_COMMAND", proc.stdout)

    def test_verify_all_explicit_db_outside_state(self):
        db = self.root / "临时 台账.sqlite3"
        self.owner(db=db)
        self.assert_reused(self.launch("-EngineOnly", "-DbPath", str(db), "-PythonPath", "mock.exe"))

    def test_external_db_verified_owner_and_health(self):
        db = self.root.parent / "外部 台账.sqlite3"
        self.owner(db=db)
        self.server.health["db_path"] = str(db)
        self.assert_reused(self.launch("-EngineOnly", "-DbPath", str(db)))

    def test_matching_external_db_alone_does_not_prove_ownership(self):
        db = self.old / "engine/state/registry.sqlite3"
        self.server.health["db_path"] = str(db)
        self.assert_blocked(self.launch("-EngineOnly", "-DbPath", str(db)))

    def test_stale_owner_cannot_hide_old_db(self):
        self.owner(ticks="123")
        cmd = f'python.exe -B -m engine.cli serve --port {self.port} --db "{self.old}/engine/state/registry.sqlite3"'
        proc = self.launch(command=cmd)
        self.assert_blocked(proc)
        self.assertIn(str(self.old), proc.stdout)
        self.assertIn("READ_COMMAND", proc.stdout)

    def test_legacy_no_owner_same_db(self):
        cmd = (f'"C:\\Python 3\\python.exe" -B -X utf8 -m engine.cli serve --port {self.port} '
               f'--db "{self.root}\\engine\\state\\registry.sqlite3"')
        self.assert_reused(self.launch(command=cmd))

    def test_legacy_no_db_old_portable_python(self):
        cmd = f'"{self.old}\\runtime\\python\\python.exe" -B -X utf8 -m engine.cli serve --port {self.port}'
        proc = self.launch(command=cmd)
        self.assert_blocked(proc)
        self.assertIn(str(self.old), proc.stdout)

    def test_legacy_no_db_same_portable_python(self):
        cmd = f'"{self.root}\\runtime\\python\\python.exe" -B -X utf8 -m engine.cli serve --port {self.port}'
        self.assert_reused(self.launch(command=cmd))

    def test_old_portable_python_cannot_claim_current_db(self):
        cmd = (f'"{self.old}\\runtime\\python\\python.exe" -B -X utf8 -m engine.cli serve --port {self.port} '
               f'--db "{self.root}\\engine\\state\\registry.sqlite3"')
        proc = self.launch(command=cmd)
        self.assert_blocked(proc)
        self.assertIn(str(self.old), proc.stdout)

    def test_current_python_cannot_hide_old_db(self):
        cmd = (f'"{self.root}\\runtime\\python\\python.exe" -B -X utf8 -m engine.cli serve --port={self.port} '
               f'--db-path="{self.old}\\engine\\state\\registry.sqlite3"')
        proc = self.launch(command=cmd)
        self.assert_blocked(proc)
        self.assertIn(str(self.old), proc.stdout)

    def test_relative_path_does_not_use_launchers_working_directory(self):
        self.server.health["db_path"] = "engine/state/registry.sqlite3"
        self.assert_blocked(self.launch())

    def test_unknown_directory_fails_closed(self):
        self.assert_blocked(self.launch(command=f"python.exe -m engine.cli serve --port {self.port}"))

    def test_dry_run_keeps_debug_host_python_and_minimized(self):
        python = str(self.root / "mock python.exe")
        proc = self.launch("-DryRun", "-Minimized", "-Host", "[::1]", "-PythonPath", python)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        for token in ("Debug\\PlcMcgsSync.App.exe", "--host ::1", f'--python "{python}"', "--minimized"):
            self.assertIn(token, proc.stdout)


if __name__ == "__main__":
    unittest.main()
