"""Collector failures must be useful to operators in live responses and old history."""
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engine.adapters.plc.tia_portal import TiaPortalAdapter, _validate
from engine.core.errors import user_message
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig


UNSAVED = "An unsaved project cannot supply a stable export."
OLD = "TIA export PROJECT_UNSAVED: " + UNSAVED
HINT = "博图工程存在未保存更改，请先在博图按 Ctrl+S 保存后再扫描同步。"


class TiaErrorTranslation(unittest.TestCase):
    def test_error_code_precedes_arbitrary_keywords_in_path_or_detail(self):
        from engine.core.errors import report_tia_error, user_message
        import json
        for text in ("Expected exactly one Pro PLC", "AGLink timeout", "WinError 32",
                     "PROJECT_UNSAVED", "S7Plus driver not found"):
            path = f"X:/{text}/Branch.ap24"
            for msg in (report_tia_error("export", "PROJECT_NOT_OPEN", text, 7, open_projects=[path]),
                        user_message(json.dumps(dict(error_code="PROJECT_NOT_OPEN", error=text, open_projects=[path])))):
                self.assertIn(path, msg)
                self.assertIn("实际打开", msg)
            self.assertIn("权限不足", report_tia_error("export", "TIA_ACCESS_DENIED", text, 3))


    def failure(self, code, detail, command="export"):
        payload = json.dumps(dict(ok=False, error_code=code, error=detail))
        response = CompletedProcess([], 1, payload, "")
        with patch("subprocess.run", return_value=response) as run, self.assertRaises(RuntimeError) as caught:
            TiaPortalAdapter(collector_path="mock.exe")._invoke(command)
        run.assert_called_once()
        message = str(caught.exception)
        self.assertEqual(user_message(message), message)
        self.assertNotRegex(message, r"[\r\n]|private|Traceback|--token")
        return message

    def test_unsaved_receipt_known_code_and_legacy_text(self):
        for detail in (UNSAVED, "", "C:\\private\\source.ap21", "localized message"):
            self.assertEqual(self.failure("PROJECT_UNSAVED", detail), HINT)
        for raw in (OLD, "RuntimeError: " + OLD, UNSAVED, "PROJECT_UNSAVED",
                    json.dumps(dict(ok=False, error_code="PROJECT_UNSAVED", error=""))):
            self.assertEqual(user_message(raw), HINT)
        with self.assertRaisesRegex(ValueError, r"Ctrl\+S"):
            _validate(dict(ok=True, schema="tia-openness-collector/v1", command="export",
                           project={"is_modified": True}), "export")

    def test_known_collector_codes_hide_raw_paths_and_have_actionable_hints(self):
        for code, hint in (
            ("PROJECT_CHANGED", "重新扫描"), ("PROJECT_MISMATCH", "工程路径"),
            ("PROJECT_NOT_OPEN", "后台只读打开"), ("TIA_ACCESS_DENIED", "权限不足"), ("PROJECT_NOT_FOUND", "工程文件"),
            ("PROJECT_INCOMPLETE", "PEData.plf"), ("CPU_NOT_FOUND", "探测 CPU"),
            ("CPU_AMBIGUOUS", "选择"), ("OPENNESS_NOT_FOUND", "博图版本"),
            ("OPENNESS_UNAVAILABLE", "访问权限"), ("API_VERSION_MISMATCH", "接口版本"),
            ("ACCESS_DENIED", "授权"), ("UNSAFE_PATH", "路径重叠"),
            ("INVALID_CACHE_INDEX", "全量采集"), ("UNMANAGED_CACHE", "缓存"),
            ("NAME_COLLISION", "重名"),
        ):
            with self.subTest(code=code):
                detail = r"C:\private\test.ap21"
                message = self.failure(code, detail, "inspect")
                self.assertIn(hint, message)
                self.assertEqual(user_message(f"TIA inspect {code}: {detail}"), message)

    def test_other_failures_keep_clean_diagnostic_and_do_not_impersonate_unsaved_project(self):
        for code, word in (("IO_ERROR", "读写"), ("OPENNESS_ERROR", "采集"),
                           ("EXPORT_FAILED", "导出"), ("INVALID_ARGUMENT", "参数"),
                           ("NEW_ERROR_42", "采集")):
            with self.subTest(code=code):
                reason = self.failure(code, r"source unavailable --token private")
                self.assertIn(word, reason)
                self.assertIn(code, reason)
                self.assertIn("source unavailable", reason)
                self.assertNotIn("Ctrl+S", reason)

    def test_old_runs_and_watch_events_translate_without_mutating_ledger(self):
        with TemporaryDirectory() as folder:
            db = RegistryDB(Path(folder) / "test.sqlite3")
            try:
                b = db.save_binding(BindingConfig(name="测试", plc_project_path="example.ap21",
                                                  hmi_project_path="example.MCS"))
                db.begin_run(b, "old", "watch")
                db.fail_run(b.binding_id, "old", OLD)
                db.add_event(b.binding_id, "old", "watch_error", b.name, OLD)
                with db.transaction() as conn:
                    for table, column in (("sync_runs", "error_message"), ("ui_events", "message")):
                        self.assertEqual(conn.execute(f"SELECT {column} FROM {table}").fetchone()[0], HINT)
                        conn.execute(f"UPDATE {table} SET {column}=?", (OLD,))
                self.assertEqual(db.get_run(b.binding_id, "old")["error_message"], HINT)
                self.assertEqual(db.list_events()[0]["message"], HINT)
                with db.transaction() as conn:
                    self.assertEqual(conn.execute("SELECT error_message FROM sync_runs").fetchone()[0], OLD)
                    self.assertEqual(conn.execute("SELECT message FROM ui_events").fetchone()[0], OLD)
            finally:
                db.close()
