"""Exercise only isolated stub clients. No editor, native queue or user project."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from engine.adapters.hmi import stu_daemon as daemon, stu_python as cli


class StuDaemonTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.addCleanup(daemon.close_stu)
        self.script = self.home / "run.ps1"
        self.script.write_text("throw 'must never execute'")
        self.scripts = self.home / "scripts"
        self.scripts.mkdir()
        (self.scripts / "stu_native_client.py").write_text("""
import json, os, sys, tempfile, time
from pathlib import Path
def main():
    cmd = sys.argv[-1]
    if cmd in ('exit', 'timeout'):
        with Path('journal').open('a') as out:
            out.write('once')
        if cmd == 'exit':
            os._exit(23)
        time.sleep(60)
    if cmd == 'error':
        print('validation failed', file=sys.stderr)
        raise SystemExit(2)
    print(json.dumps([os.getpid(), str(Path.cwd()), sys.argv[1:], os.environ.get('TOKEN'),
                      os.environ.get('STALE'), tempfile.gettempdir(), sys.flags.isolated]))
    os.environ['STALE'] = 'invalid'
    return 0
""", encoding="utf-8")
        (self.scripts / "sync_plc_to_hmi_online.py").write_text("""
import json, os
class OnlineStuBridge:
    def call(self, op, project):
        return dict(op=op, request_id='per_invocation', ok=True, project=project)
def main():
    print(json.dumps(OnlineStuBridge().call("capabilities", os.environ["TOKEN"])))
    return 0
""", encoding="utf-8")
        self.native = cli.direct_argv(self.script, "native-engineering", "--family", "stu")
        self.pid = daemon.warm_stu(self.script)

    def run_cli(self, argv, work=None, timeout=5, **kwargs):
        work = work or self.home
        env = dict(os.environ, TMPDIR=str(work), TEMP=str(work), TMP=str(work))
        for key in ("STALE", "TOKEN", "PLCMCGSSYNC_STU_REVIEW", "PLCMCGSSYNC_STU_KEY"):
            env.pop(key, None)
        return daemon.run_stu(argv, cwd=work, env=dict(env, **kwargs), timeout=timeout)

    def test_serializes_callers_without_crossing_environment_or_workdirs(self):
        def one(i):
            name = f"回执 {i}"
            work = self.home / name
            work.mkdir()
            p = self.run_cli(self.native + ["inspect", name], work, TOKEN=name)
            self.assertEqual(p.returncode, 0)
            self.assertEqual(json.loads(p.stdout), [self.pid, str(work), ["inspect", name],
                                                   name, None, str(work), 1])
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(one, range(12)))
        self.assertFalse((self.scripts / "__pycache__").exists())
        self.assertEqual(daemon.warm_stu(self.script), self.pid)

    def test_each_sync_has_an_independent_seal_and_no_nested_wrapper(self):
        cmd = cli.direct_argv(self.script, "sync-plc-online", "sync")
        for i in range(3):
            key = os.urandom(32)
            proc = self.run_cli(cmd, TOKEN=f"项目{i}", PLCMCGSSYNC_STU_KEY=key.hex())
            self.assertEqual(proc.returncode, 0, proc.stderr)
            result = json.loads(proc.stdout)
            self.assertEqual(result["project"], f"项目{i}")
            signature = json.loads((self.home / "stu_commands.json").read_bytes())
            self.assertEqual(signature, {"seal": cli.seal(key, {"per_invocation": cli.digest(result)}),
                                         "reused": []})
        self.assertEqual(daemon.warm_stu(self.script), self.pid)

    def test_connection_receipt_change_rotates_before_dispatch(self):
        connection = self.home / "连接.json"
        cmd = self.native + ["--connection", str(connection), "inspect"]
        connection.write_text("one")
        self.assertEqual(json.loads(self.run_cli(cmd).stdout)[0], self.pid)
        sync = cli.direct_argv(self.script, "sync-plc-online", "sync", "--connection", connection)
        self.assertEqual(self.run_cli(sync, TOKEN="test").returncode, 0)
        self.assertEqual(daemon.warm_stu(self.script), self.pid)
        self.assertEqual(json.loads(self.run_cli(cmd).stdout)[0], self.pid)
        connection.write_text("two")
        self.assertNotEqual(json.loads(self.run_cli(cmd).stdout)[0], self.pid)

    def test_no_replay_on_timeout_or_lost_response(self):
        for command, error in (("exit", RuntimeError), ("timeout", subprocess.TimeoutExpired)):
            pid = daemon.warm_stu(self.script)
            with self.assertRaisesRegex(error, "禁止重放"):
                self.run_cli(self.native + [command], timeout=.25)
            self.assertNotEqual(daemon.warm_stu(self.script), pid)
            self.assertEqual((self.home / "journal").read_text(), "once")
            (self.home / "journal").unlink()

    def test_cli_errors_and_shutdown(self):
        proc = self.run_cli(self.native + ["error"])
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (2, "", "validation failed\n"))
        self.assertEqual(daemon.warm_stu(self.script), self.pid)
        with self.assertRaises(ValueError):
            self.run_cli(["cmd.exe", *self.native[1:]])
        child = daemon._client.child
        daemon.close_stu()
        daemon.close_stu()
        self.assertEqual(child.returncode, 0)

    def test_fast_review_checks_pinned_files_and_rejects_conflicts_before_import(self):
        project = self.home / "fixture.MCS"
        project.write_bytes(b"unchanged")
        bak = self.home / "fixture.MCS.bak"
        common = dict(ok=True, read_only=True, **dict.fromkeys(cli.SESSION_KEYS, "verified"))
        devices = [dict(name="D", channels=[], channel_count=0, is_tag_device=True)]
        receipts = [
            dict(common, op="capabilities"),
            dict(common, op="device-catalog", devices=devices, device_doc_dirty=0,
                 total_device_count=1, device_count=1),
            dict(common, op="data-catalog", records=[], data_count=0, data_module_dirty=0,
                 offset=0, next_offset=None),
            dict(common, op="device-s7plus-plan", device="D", live_project_key="G2", status="planned",
                 operation_phase="complete", apply_available=True, aglink_loaded=True,
                 selected_existing_bindings_preserved=0, existing_channels_preserved=0, channels_before_count=0,
                 native_result_may_be_partial=False, write_attempted=False, unsupported_types=[],
                 naming_conflicts=[], root_aliases={"G2": "PLC"}, cache_sha256=cli.file_sha(project),
                 selected_count=1, planned_channels_added=1, planned_variables_created=1,
                 selected_project_keys=["G2"],
                 channels=[dict(tag="PLC.Blocks.DB.X", project_key="G2", var_name="N", native_type=1, rw_dir=2,
                                create_variable=True, existing_channel=False)])]
        review = dict(fast=True, device="D", cpu="G2", session=list("verified" for _ in cli.SESSION_KEYS),
                      count=0, records=cli.digest([]), devices=cli.digest(devices), aliases={"G2": "PLC"},
                      channel_count=0, selected={"PLC.Blocks.DB.X": ["N", 1, 2]}, connection=project, cache=project,
                      project_sha=cli.file_sha(project), connection_sha=cli.file_sha(project),
                      cache_sha=cli.file_sha(project), pins=[dict(path=str(bak), sha256=None)])
        cli._pre_write(review, receipts, project)
        for invalid in (dict(project_key="Other"), dict(project_key=None), dict(tag="X"),
                        dict(tag="Other.Blocks.DB.X")):
            bad = dict(receipts[-1], channels=[dict(receipts[-1]["channels"][0], **invalid)])
            with self.subTest(invalid=invalid), self.assertRaisesRegex(RuntimeError, "CPU"):
                cli._pre_write(review, [*receipts[:-1], bad], project)
        for field, value in (("status", "plan_conflicts"), ("naming_conflicts", ["X"]),
                             ("unsupported_types", ["X"]), ("write_attempted", None),
                             ("existing_channels_preserved", 2), ("selected_existing_bindings_preserved", 1)):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                cli._pre_write(review, [*receipts[:-1], dict(receipts[-1], **{field: value})], project)
        bak.write_bytes(b"late")
        with self.assertRaisesRegex(RuntimeError, "关联文件"):
            cli._pre_write(review, receipts, project)
        review["pins"][0]["sha256"] = cli.file_sha(bak)
        cli._pre_write(review, receipts, project)
        bak.write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "关联文件"):
            cli._pre_write(review, receipts, project)
        bak.unlink()
        with self.assertRaisesRegex(RuntimeError, "关联文件"):
            cli._pre_write(review, receipts, project)
