"""Hidden PowerShell must not transcode machine-readable project paths."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from engine.adapters.hmi import mcgs_stu_bridge as stu, mcgs_stu_freetag as free
from engine.core.errors import user_message


class OfflineToolTransport(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.work = Path(root).resolve() / "mcgs变量同步助手 中文"
        self.work.mkdir()
        self.project = self.work / "示例工程.MCS"
        self.project.write_bytes(b"test")
        self.out = self.work / "before"
        self.export = self.out / "export"
        self.export.mkdir(parents=True)
        self.snapshot = self.out / "project.MCS"
        self.snapshot.write_bytes(b"test")
        (self.export / "index.json").write_text("{}", "utf-8")
        (self.export / "fingerprints.json").write_text("{}", "utf-8")
        self.base = dict(input=str(self.project), snapshot=str(self.snapshot),
                         export_directory=str(self.export), table_count=12,
                         fingerprints=str(self.export / "fingerprints.json"))
        self.cmd = ["pwsh", "-File", self.work / "run.ps1"]
        self.args = ["-Project", self.project, "-Out", self.out]

    def reply(self, argv, **kwargs):
        self.assertNotIn("encoding", kwargs)
        report = Path(argv[argv.index("-Report") + 1])
        self.assertEqual(report.parent, self.work)
        self.assertFalse(report.exists())
        if self.receipt is not None:
            report.write_bytes(self.receipt)
        # A syntactically valid JSON stdout with a now corrupt path used
        # to pass json.loads(stdout.decode('utf-8', errors='replace')).
        stdout = json.dumps(self.base, ensure_ascii=False).encode("cp936")
        return subprocess.CompletedProcess(argv, 0, stdout, b"")

    def test_stu_and_cleanup_freetag_use_unique_utf8_reports_even_with_gbk_stdout(self):
        self.receipt = json.dumps(self.base, ensure_ascii=False).encode("utf-8-sig")
        with patch("subprocess.run", side_effect=self.reply) as invoke:
            for bridge in (stu, free):
                result = bridge._run([*self.cmd, "baseline", *self.args], cwd=self.work)
                self.assertEqual(result, self.base)
                self.assertTrue((Path(result["export_directory"]) / "index.json").is_file())
            self.assertNotEqual(*(call.args[0][-1] for call in invoke.call_args_list))

    def test_untrusted_missing_or_incomplete_baseline_cannot_fall_back_to_stdout(self):
        for bad in (None, b'{"input":', b'[]', b'"\xff"',
                    json.dumps(dict(self.base, snapshot="different.MCS")).encode(),
                    json.dumps(dict(self.base, export_directory="unrelated")).encode()):
            self.receipt = bad
            with (self.subTest(bad=bad), patch("subprocess.run", side_effect=self.reply) as invoke,
                  self.assertRaisesRegex(RuntimeError, "基线导出.*核验失败")):
                stu._ps(self.work, "baseline", *self.args)
            invoke.assert_called_once()
        self.receipt = json.dumps(self.base).encode()
        (self.export / "index.json").unlink()
        with patch("subprocess.run", side_effect=self.reply), self.assertRaisesRegex(RuntimeError, "index.json"):
            stu._ps(self.work, "baseline", *self.args)

    def test_apply_preflight_commit_and_compare_all_use_their_own_reports(self):
        result = dict(input=str(self.project), target=str(self.out), committed=False)
        with patch("subprocess.run", side_effect=self.reply):
            self.receipt = json.dumps(result).encode()
            self.assertEqual(stu._ps(self.work, "apply", *self.args), result)
            result.update(committed=True, export_directory=str(self.export))
            self.receipt = json.dumps(result).encode()
            self.assertEqual(stu._ps(self.work, "apply", *self.args, "-Commit", "-ExportAfter", self.export),
                             result)
            self.receipt = b'{"equal": false, "count": 2}'
            self.assertEqual(stu._ps(self.work, "compare"), dict(equal=False, count=2))
        self.receipt = None
        with (patch("subprocess.run", side_effect=self.reply) as invoke,
              self.assertRaisesRegex(RuntimeError, "离线写入.*回执")):
            stu._ps(self.work, "apply", *self.args, "-Commit", "-ExportAfter", self.export)
        invoke.assert_called_once()

    def test_isolated_worker_uses_utf8_bytes_and_turnkey_does_not_get_ace_flags(self):
        payload = '{"变量":"温度 🌡"}'
        proc = subprocess.CompletedProcess([], 0, payload.encode(), b"")
        with patch("subprocess.run", return_value=proc) as invoke:
            self.assertEqual(free._run(["worker"], payload=payload, cwd=self.work), json.loads(payload))
            self.assertEqual(invoke.call_args.kwargs["input"], payload.encode())
            self.assertEqual(stu._ps(self.work, "turnkey", "prepare-online"), json.loads(payload))
            self.assertNotIn("-Report", invoke.call_args.args[0])
            proc.stdout = '{"变量":"中文"}'.encode("cp936")
            with self.assertRaisesRegex(RuntimeError, "UTF-8"):
                free._run(["worker"], cwd=self.work)

    def test_gbk_diagnostic_has_ace_stage_and_detail_without_leaking_private_path(self):
        detail = json.dumps({"error": r"无法读取设备窗口 C:\private\工程1"}, ensure_ascii=False)
        proc = subprocess.CompletedProcess([], 1, b"", detail.encode("cp936"))
        with (patch("subprocess.run", return_value=proc), self.assertLogs("engine.core.errors", "ERROR") as log,
              self.assertRaisesRegex(RuntimeError, "离线基线导出.*退出码 1.*无法读取设备窗口") as failure):
            stu._ps(self.work, "baseline", *self.args)
        self.assertNotIn("private", str(failure.exception))
        self.assertIn("private", log.output[0])

    def test_old_index_error_and_unknown_worker_errors_remain_actionable(self):
        stack = 'Traceback (most recent call last):\n  File "C:\\private\\worker.py", line 12\n'
        for tail, clue in (
            (r"FileNotFoundError: [Errno 2] No such file or directory: 'D:\\private\\mcgs\ufffd\\export\\index.json'",
             "路径编码异常"),
            ("ValueError: bad row boundary", "bad row boundary"),
            ("RuntimeError: invalid field --token abc123", "invalid field"),
        ):
            proc = subprocess.CompletedProcess([], 1, b"", (stack + tail).encode())
            with (self.subTest(tail=tail), patch("subprocess.run", return_value=proc),
                  self.assertRaisesRegex(RuntimeError, "离线设备与实时库核验.*" + clue) as error):
                free._run(["python", "mcgs_stu_cleanup.py"], cwd=self.work)
            msg = str(error.exception)
            self.assertNotRegex(msg, r"private|Traceback|\.py|Error:|[\r\n]|token|abc123")
            self.assertEqual(user_message(msg), msg)
