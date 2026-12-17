"""No live session or PLC. Real CLI validation stops at the spec parser."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from engine.adapters.hmi import stu_comments as notes
from engine.adapters.hmi.mcgs_stu import StuBridge
from engine.adapters.hmi.mcgs_stu_bridge import RealExecution, _sha
from engine.core.comments import checked_comment
from engine.core.diff_engine import build_plan
from engine.core.orchestrator import Orchestrator
from engine.core.rollback import create_backup
from engine.ir.models import DiffAction
from tests import test_stu_lifecycle as fixture
from tests.test_diff_engine import snapshot, tag


class TestSpecification(TestCase):
    def test_real_parser_only(self):
        scripts = StuBridge.SCRIPT.parent / "scripts"
        if not (scripts / "stu_native_client.py").is_file():
            return
        with TemporaryDirectory() as tmp:
            path = Path(tmp, "spec.json")
            data = dict(name="设备0_轴", native_id=501, native_type=2,
                        before={"comment": "  中文\r\n注释/\"±℃\"  "}, after={"comment": ""})
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            batch = dict(items=[dict(name=data["name"], native_type=2, comment=data["before"]["comment"])])
            Path(tmp, "create.json").write_text(json.dumps(batch), encoding="utf-8")
            # Stop the real CLI strictly at argparse, before Connection.read/bind.
            code = """
import argparse, json, sys
sys.path.insert(0, sys.argv[1])
import stu_native_client as cli
class Parsed(Exception): pass
parse = argparse.ArgumentParser.parse_args
def capture(self, *args, **kw):
    spec = parse(self, *args, **kw)
    assert spec.command == 'data-edit' and spec.id == 'comment-01'
    print(json.dumps(cli.data_specification(spec.spec, spec.command)))
    raise Parsed()
argparse.ArgumentParser.parse_args = capture
try: cli.main(sys.argv[2:])
except Parsed: pass
else: raise AssertionError()
assert cli.data_create_batch_specification('create.json')['items'][0]['comment']
"""
            bridge = notes._Notes(None)
            bridge.connection, bridge.project = str(Path(tmp, "never.json")), str(Path(tmp, "never.MCS"))
            command = bridge.build_command("data-edit", tmp, spec=data)
            output = subprocess.check_output([sys.executable, "-I", "-B", "-X", "utf8", "-c",
                code, str(scripts), *command[command.index("--connection"):], "--id", "comment-01"],
                cwd=tmp, timeout=12, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.assertEqual(json.loads(output), data)

    def test_blank_and_missing_source_have_distinct_semantics(self):
        old = tag(hmi_var_id=9, hmi_var_name="温度", hmi_channel_path="PLC.DB.Temp", comment="A\nB")
        channel = snapshot(old, comment="  A\r\nB\r\n", references=[])
        for new in (tag(comment="A\rB"), tag(comment_available=False)):
            self.assertEqual(build_plan([old], [new], [channel]).items, [])
        item, = build_plan([old], [tag(comment="")], [channel]).items
        self.assertEqual(item.action, DiffAction.UPDATE_METADATA)
        self.assertEqual(item.new_comment, "")
        self.assertEqual(build_plan([old], [tag(comment="")], [replace(channel, comment="")]).items, [])

    def test_text_uses_only_warm_worker_and_records_request_id(self):
        from engine.ir.models import BindingConfig
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            connection = root / "fixture.json"
            connection.write_text("{}", encoding="utf-8")
            bridge = notes._Notes.from_binding(BindingConfig(hmi_device="设备0",
                hmi_project_path=str(root / "copy.MCS"), hmi_mode="online_stu",
                hmi_options={"connection": str(connection)}), work_dir=root)
            def reply(argv, *, cwd, **kw):
                self.assertIn("data-edit", argv)
                self.assertNotIn("pwsh", argv)
                self.assertEqual(json.loads(Path(cwd, "spec.json").read_bytes())["after"]["comment"], "校验")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"request_id": argv[-1]}), "")
            with patch("engine.adapters.hmi.stu_daemon.run_stu", side_effect=reply) as worker, \
                    patch("subprocess.run", side_effect=AssertionError("禁止访问外部进程")):
                result = bridge._run("data-edit", spec=dict(after={"comment": "校验"}))
                self.assertEqual(result["request_id"], bridge.last_evidence.name)
                worker.assert_called_once()
                with self.assertRaisesRegex((ValueError, RuntimeError), "注释"):
                    bridge._run(StuBridge.CLOSE)

    def test_unicode_boundaries(self):
        self.assertEqual(checked_comment(" a\r\n中\r🌡 \r"), "a\n中\n🌡")
        self.assertEqual(checked_comment("🌡" * 16384), "🌡" * 16384)
        self.assertEqual(checked_comment("🌡" * 16384 + "字"), "🌡" * 16384)
        self.assertEqual(checked_comment("a\0b"), "ab")
        self.assertEqual(checked_comment("\ud800"), "?")

    def test_only_text_representation_can_differ_between_disk_and_catalog(self):
        disk = ([], {3: ("A", 2, "第一行\r\n第二行")})
        self.assertTrue(notes._same_notes(disk, ([], {3: ("A", 2, "第一行\n第二行")}), ()))
        for row in (("A", 2, "不同"), ("A", 1, "第一行\n第二行"), ("B", 2, "第一行\n第二行")):
            self.assertFalse(notes._same_notes(disk, ([], {3: row}), ()))


class TestWarmComments(TestCase):
    def setUp(self):
        f = self.f = fixture.LifecycleTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.binding = replace(f.binding, plc_cpu="PLC")
        f.row["raw_root"] = str(f.root)
        f.transport.side_effect = self.rpc
        f.model = lambda _: f.before
        self.old_note = '  原文\r\n"1/2"  '
        self.new_note = '新注释 / "换行"\n±🌡'
        f.before = f.entry("Old", 2, comment=self.old_note)
        self.edit = replace(f.remove, action=DiffAction.UPDATE_METADATA, cleanup_mode="",
            old_tag=replace(f.old, comment=self.old_note), execution_tier="auto_apply",
            new_tag=replace(f.old, comment=self.new_note, content_hash=""))
        self.specs = []
        self.backup = create_backup(f.project, f.root / "snapshots")
        self.engine = Orchestrator(None, state_dir=f.root)
        self.addCleanup(self.check_open)

    def check_open(self):
        self.assertTrue(self.f.open)
        self.assertNotIn(StuBridge.CLOSE, self.f.events)
        self.assertNotIn(StuBridge.OPEN, self.f.events)
        self.assertNotIn("stage", self.f.events)

    def rpc(self, op, **kw):
        f = self.f
        if op != "data-edit":
            return f.rpc(op, **kw)
        spec = kw["spec"]
        self.specs.append(spec)
        if f.problem == "timeout":
            raise TimeoutError()
        r = f.rpc(StuBridge.STATE)
        f.events[-1] = op
        variables = f.before[1]
        index = next(i for i, v in enumerate(variables) if v.var_id == spec["native_id"])
        v = variables[index]
        self.assertEqual(spec["before"], {"comment": v.comment})
        self.assertEqual(spec["name"], v.var_name)
        self.assertEqual(spec["native_type"], v.mcgs_kind)
        variables[index] = v = replace(v, **spec["after"])
        f.project.write_bytes(("note" + str(len(self.specs))).encode())
        record = dict(index=index, native_id=v.var_id, name=v.var_name, native_type=v.mcgs_kind, comment=v.comment)
        r.update(op=op, request_id="edit" + str(len(self.specs)), queue_request_sha256="d"*64,
                 modified_fields=["comment"], status="applied_and_saved", operation_phase="complete",
                 automatic_retry=False, native_result_may_be_partial=False,
                 record=record, read_only=False, write_attempted=True, project_saved=True, data_module_saved=True,
                 unselected_native_records_verified=True)
        if f.problem == "id":
            record["native_id"] += 1
        return r

    def submit(self, *items):
        f = self.f
        execute = self.engine._executor(f.binding, list(items), {}, f.row, False)
        pre = execute(dry_run=True)
        self.assertFalse(self.specs)
        self.assertEqual(pre.accepted_ids, {i.item_id for i in items})
        result = execute(dry_run=False, backup=self.backup)
        self.assertEqual(result.accepted_ids, pre.accepted_ids)
        for k in ("project_closed", "project_reopened"):
            self.assertIs(result.receipt[k], False)
        self.assertTrue(result.receipt["native_compile_verified"])
        self.assertEqual(result.receipt["project_sha256"], _sha(f.project))
        return result

    def test_exact_preimage_and_clear_two_notes_in_one_compile(self):
        f = self.f
        extra = f.entry("Clear", 13, comment="过期")
        for a, b in zip(f.before, extra):
            a.extend(b)
        other = replace(f.old, hmi_channel_path="DB.Clear", hmi_var_id=13, hmi_var_name="Clear", comment="过期")
        result = self.submit(self.edit, replace(self.edit, item_id="clear", old_tag=other, hmi_var_name="Clear",
                                              new_tag=replace(other, comment="", content_hash="")))
        self.assertEqual([t.comment for t in result.upserts], [self.new_note, ""])
        self.assertEqual([o for o in f.events if o in ("data-edit", "compile", "project-save")],
                         ["data-edit", "data-edit", "compile", "project-save"])
        self.assertEqual(self.specs[0]["before"]["comment"], self.old_note)

    def test_free_tag_same_entry(self):
        self.f.binding = replace(self.f.binding, plc_platform="inovance_ifa")
        self.f.module = "Inovance_EVOs_Ethernet_FreeTag.ui"
        self.assertEqual(self.submit(self.edit).receipt["execution_mode"], "online_stu_freetag")

    def test_mixed_native_import_then_edit(self):
        f = self.f
        add = replace(f.add, item_id="add-new", new_tag=replace(f.add.new_tag, comment="新增中文", mcgs_kind=1))
        def native(*, dry_run, backup):
            if not dry_run:
                for a, b in zip(f.before, f.entry("New", 5, comment="新增中文")):
                    a.extend(b)
                f.events.extend(["import", "compile", "project-save"])
                f.project.write_bytes(b"native added")
            return RealExecution(f.before[0], [replace(add.new_tag, hmi_var_name="New", hmi_var_id=5,
                hmi_channel_path="DB.New")], [], [dict(item_id=add.item_id, accepted=True)],
                dict(committed=not dry_run, native_compile_verified=not dry_run, project_sha256=_sha(f.project)))
        f.native.side_effect = None
        f.native.return_value = native
        result = self.submit(add, self.edit)
        self.assertEqual([t.comment for t in result.upserts], ["新增中文", self.new_note])
        self.assertEqual([i for i in f.events if i in ("data-edit", "compile", "project-save", "import")],
            ["import", "compile", "project-save", "data-edit", "compile", "project-save"])

    def test_wrong_native_import_locale_fixed_before_commit(self):
        f = self.f
        info = dict(project_sha256=f.original)
        f.before[0][0].comment = self.old_note
        f.events.extend(["import", "compile", "project-save"])
        result = notes.repair_import(f.binding, [replace(self.edit, action=DiffAction.ADD)], [self.edit.old_tag],
                                     f.before[0], info, self.backup, None, f.root)
        self.assertEqual(result[0].comment, self.new_note)
        self.assertEqual(info["comment_edits"], 1)
        self.assertFalse(info["project_closed"])
        self.assertEqual(f.before[0][0].comment, self.new_note)
        self.assertLess(f.events.index("data-edit"), len(f.events)-1-f.events[::-1].index("compile"))
        self.assertEqual(f.events.count("project-save"), 2)

    def test_refuse_stale_raw_preimage(self):
        self.f.before[1][0] = replace(self.f.before[1][0], comment="已被编辑")
        with self.assertRaisesRegex((ValueError, RuntimeError), "原文"):
            self.submit(self.edit)
        self.assertFalse(self.specs)

    def test_f4_failure_skips_explicit_save(self):
        self.f.problem = "F4"
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            self.submit(self.edit)
        self.assertNotIn("project-save", self.f.events)

    def test_unverified_native_identity_does_not_compile(self):
        self.f.problem = "id"
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            self.submit(self.edit)
        self.assertNotIn("compile", self.f.events)

    def test_no_retry_after_unknown_write(self):
        self.f.problem = "timeout"
        run = self.engine._executor(self.f.binding, [self.edit], {}, self.f.row, False)
        run()
        for _ in range(2):
            with self.assertRaisesRegex((RuntimeError, ValueError), "禁止重放"):
                run(dry_run=False, backup=self.backup)
        self.assertEqual(len(self.specs), 1)
