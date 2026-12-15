"""Public error surfaces must not expose a child process's traceback or command line."""
from contextlib import redirect_stdout
from http.client import HTTPConnection
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from engine import cli, server
from engine.adapters.hmi import mcgs_stu_bridge
from engine.core.errors import user_message
from engine.ir.models import BindingConfig


TRACE = r"""Traceback (most recent call last):
  File "C:\fixture\mcgs-engineering\scripts\native\s7plus_aglink.py", line 147, in create_cache
    raise RuntimeError(
RuntimeError: AGLink helper timed out; the runtime can wait on an Activation dialog. Use a previously authorized --cache-receipt for the same project snapshot. Read C:\fixture\temp\private\receipt.json
"""
OTHER_TRACE = 'Traceback (most recent call last):\n  File "/tmp/private/test.py", line 28\nValueError: 数据块名称重复'


class MessageTests(unittest.TestCase):
    def test_known_causes_have_actionable_one_line_messages(self):
        for source, terms in (
            (TRACE, ("AGLink", "超时", "激活")),
            (FileNotFoundError(r"[WinError 2] 系统找不到指定的文件 C:\private\AGLink40.dll"), ("驱动", "安装")),
            (r"FileNotFoundError: S7Plus driver not found in C:\Drivers", ("驱动", "安装")),
            (r"PermissionError: [WinError 32] used by another process C:\private\a.MCS", ("占用", "关闭")),
            ("Inconsistent blocks and PLC data types (UDT) cannot be exported", ("博图", "Ctrl+B", "Ctrl+S")),
            (subprocess.TimeoutExpired(["python", "s7plus_aglink.py"], 30), ("AGLink", "超时")),
            (subprocess.CalledProcessError(1, ["python", "secret.py"], stderr=TRACE.encode()), ("AGLink", "超时")),
            (OTHER_TRACE, ("数据块名称重复",)),
        ):
            with self.subTest(source=source):
                message = user_message(source)
                for term in terms:
                    self.assertIn(term, message)
                self.assertNotRegex(message, r"\r|\n|Traceback|Error:|\.py|private|C:\\|--cache-receipt")
                self.assertEqual(user_message(message), message)

    def test_legacy_tail_unknown_trace_and_chained_exception(self):
        tail = '  File "C:\\private\\worker.py", line 8\nRuntimeError: failed (Read C:\\private\\notes.txt)'
        self.assertIn("日志", user_message(tail))
        self.assertEqual(user_message(TRACE + "\nDuring handling of the above exception:\n" + OTHER_TRACE),
                         "数据块名称重复")
        self.assertEqual(user_message(json.dumps({"ok": False, "error": TRACE})), user_message(TRACE))
        self.assertEqual(user_message(ValueError("通道名冲突，需手工确认")), "通道名冲突，需手工确认")
        self.assertEqual(user_message("逐项\r\n检查\t驱动"), "逐项 检查 驱动")
        self.assertEqual(user_message("ledger unavailable"), "ledger unavailable")

    def test_subprocess_reports_clean_failure_and_keeps_full_diagnostic_in_log(self):
        for code, stderr, stdout, expected in (
            (1, TRACE, "", "超时"), (1, "", OTHER_TRACE, "数据块名称重复"),
            (0, "", TRACE, "超时"), (2, "", '{"error": "请核实选点"}', "请核实选点"),
        ):
            proc = subprocess.CompletedProcess(["mock"], code, stdout, stderr)
            with (self.subTest(code=code, expected=expected),
                  patch.object(mcgs_stu_bridge.subprocess, "run", return_value=proc),
                  self.assertLogs("engine.core.errors", "WARNING") as log,
                  self.assertRaisesRegex(RuntimeError, expected) as failure):
                mcgs_stu_bridge._run(["mock"], cwd=".")
            self.assertNotRegex(str(failure.exception), r"Traceback|private|\.py")
            self.assertIn(stderr or stdout, "\n".join(log.output))

    def test_cli_reports_json_without_diagnostic_details(self):
        output = io.StringIO()
        with (patch.object(cli, "execute", side_effect=RuntimeError(TRACE)), redirect_stdout(output),
              self.assertLogs("engine.core.errors", "WARNING")):
            self.assertEqual(cli.main(["drivers"]), 1)
        self.assertEqual(json.loads(output.getvalue()), {"ok": False, "error": user_message(TRACE)})

    def test_missing_tool_and_timeout_hide_private_command_paths(self):
        for exc, expected in ((FileNotFoundError(r"C:\private\pwsh.exe"), "无法启动"),
                              (subprocess.TimeoutExpired([r"C:\private\s7plus_aglink.py"], 12), "AGLink")):
            with (patch.object(mcgs_stu_bridge.subprocess, "run", side_effect=exc),
                  self.assertLogs("engine.core.errors", "WARNING"),
                  self.assertRaisesRegex((FileNotFoundError, RuntimeError), expected) as failure):
                mcgs_stu_bridge._run(["mock"], cwd=".")
            self.assertNotIn("private", str(failure.exception))


class LedgerAndIpcTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.service = server.EngineServer(root / "test.sqlite", port=0)
        self.addCleanup(self.service.server_close)
        thread = Thread(target=self.service.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.service.shutdown)
        self.engine = self.service.engine
        self.db = self.engine.db
        self.binding = self.db.save_binding(BindingConfig(
            binding_id="err", name="单元测试", plc_project_path=str(root / "input.ap21"),
            hmi_project_path=str(root / "test.MCS")))

    def request(self, path, method="GET", status=200):
        conn = HTTPConnection(*self.service.server_address, timeout=5)
        try:
            conn.request(method, "/api/" + path, "{}" if method == "POST" else None,
                         {"Content-Type": "application/json"})
            reply = conn.getresponse()
            data = json.loads(reply.read())
            self.assertEqual(reply.status, status, data)
            self.assertNotRegex(str(data), r"Traceback|private|\.py|--cache-receipt")
            return data
        finally:
            conn.close()

    def test_http_scan_and_persisted_run_have_the_same_clean_failure(self):
        with (patch.object(self.engine, "_route", side_effect=RuntimeError(TRACE)),
              self.assertLogs("engine.core.errors", "WARNING")):
            response = self.request("bindings/err/scan", "POST", 409)
        self.assertEqual(response, {"ok": False, "error": user_message(TRACE)})
        run, = self.request("bindings/err/runs")["runs"]
        self.assertEqual(run["error_message"], response["error"])
        self.assertEqual(run["status"], "failed")
        with self.db.transaction() as db:
            stored = db.execute("SELECT error_message FROM sync_runs").fetchone()[0]
            self.assertEqual(stored, response["error"])

    def test_old_rows_cleaned_at_read_time_without_overwriting_ledger(self):
        self.db.begin_run(self.binding, "old", "manual")
        self.db.fail_run("err", "old", TRACE)
        self.db.add_event("err", "old", "watch_error", "试验", TRACE)
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT message FROM ui_events").fetchone()[0], user_message(TRACE))
            db.execute("UPDATE ui_events SET message=?", (TRACE,))
            db.execute("UPDATE sync_runs SET error_message=?", (TRACE,))
        self.assertEqual(self.db.get_run("err", "old")["error_message"], user_message(TRACE))
        self.assertEqual(self.request("bindings/err/runs")["runs"][0]["error_message"], user_message(TRACE))
        self.assertEqual(self.request("events?since_id=0")["events"][0]["message"], user_message(TRACE))
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT message FROM ui_events").fetchone()[0], TRACE)
            self.assertEqual(db.execute("SELECT error_message FROM sync_runs").fetchone()[0], TRACE)

    def test_watch_start_failure_is_only_exposed_as_single_line_event(self):
        self.db.set_watch("err", True)
        with (patch.object(self.engine, "start_watch", side_effect=ValueError(OTHER_TRACE)),
              self.assertLogs("engine.core.errors", "WARNING")):
            self.engine.resume_watchers()
        event, = self.request("events")["events"]
        self.assertEqual((event["kind"], event["message"]), ("watch_error", "数据块名称重复"))

    def test_invalid_request_keeps_400_and_chinese_reason(self):
        with (patch.object(server, "dispatch", side_effect=ValueError(OTHER_TRACE)),
              self.assertLogs("engine.core.errors", "WARNING")):
            self.assertEqual(self.request("health", status=400), dict(ok=False, error="数据块名称重复"))
