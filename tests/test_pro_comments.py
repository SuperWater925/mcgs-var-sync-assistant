"""Pro note round-trips. Native writes only ever target temporary MCP copies."""
from dataclasses import dataclass, replace
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from engine.adapters.hmi import mcgs_pro_bridge as pro, mcgs_pro_comments as notes
from engine.adapters.hmi.mcgs_pro import McgsProAdapter, ProBindingConfig
from engine.adapters.plc.simaticml import SimaticML
from engine.core.diff_engine import build_plan
from engine.core.rollback import create_backup
from engine.ir.models import DiffAction
from tests import test_mcgs_pro_bridge as fixtures
from tests.external_samples import native_enabled, sample


@dataclass
class _Catalog:
    channels: dict
    variables: dict
    target: dict
    peers: tuple = ()

    def check(self, other, plan):
        if self != other or plan:
            raise ValueError("Unexpected change to catalog")
        return {"readback_ok": True}


class ProComments(unittest.TestCase):
    def test_native_length_and_normalization(self):
        self.assertEqual(notes.comment("  中文\r\n\" / 英文 \t"), "中文\n\" / 英文")
        self.assertEqual(notes.comment("🧪" * 2048), "🧪" * 2048)
        with self.assertRaisesRegex(ValueError, "4096"):
            notes.comment("🧪" * 2048 + "a")
        with self.assertRaisesRegex(ValueError, "4096"):
            notes.comment("x" * 4095 + "🧪")
        self.assertEqual(notes.comment("x\0y"), "xy")

    @unittest.skipUnless(native_enabled() and sys.platform == "win32" and all(
        p.is_file() and not p.is_symlink() for p in (sample("PRO_BLANK_PROJECT"), fixtures._MANIFEST,
        fixtures._CACHE_RECEIPT, fixtures._RAW / "collector_receipt.json")), "需要 Pro 空白工程及 TIA 导出样本")
    def test_real_add_edit_clear_and_rollback(self):
        source = sample("PRO_BLANK_PROJECT")
        sha = pro._sha(source)
        self.addCleanup(lambda: self.assertEqual(pro._sha(source), sha))
        with tempfile.TemporaryDirectory(prefix="pro-comments-") as folder:
            work = Path(folder)
            target = Path(shutil.copyfile(source, work / "注释.MCP"))
            raw = fixtures._RAW
            capture = fixtures._json(raw / "collector_receipt.json")
            binding = ProBindingConfig(hmi_device="设备0", hmi_project_path=str(target), hmi_mode="offline_mcp",
                plc_project_path=fixtures._json(fixtures._MANIFEST)["project"]["path"], plc_cpu="G2_PLC_1",
                hmi_options=dict(tia_tags_manifest=str(fixtures._MANIFEST), cache_receipt=str(fixtures._CACHE_RECEIPT)))
            adapter = McgsProAdapter(work)
            original = [t for t in SimaticML().read(raw, capture, {})[0] if t.symbolic_path in ("I8_7", "Q13_7")]
            self.assertEqual(len(original), 2)
            manifest = pro._manifest(binding, raw, build_plan([], original, [], binding=binding).items)
            baseline, channels = [], []
            for index, texts in enumerate((("原注释",), ("调节/\"温度\"\n设定", "第二点"), ("", ""))):
                tags = [replace(t, comment=s) for t, s in zip(original, texts)]
                items = build_plan(baseline, tags, channels, binding=binding).items
                self.assertEqual(len(items), len(tags))
                if index:
                    self.assertEqual(items[0].action if index == 2 else next(
                        x.action for x in items if x.symbolic_path == original[0].symbolic_path),
                        DiffAction.UPDATE_METADATA)
                backup = create_backup(target, work / "backups")
                if not index:
                    first_backup = backup
                # Only PLC notes are synthetic. Pin the actual Siemens source/cache and use
                # the complete production Pro patch, ACE transaction, readback and publish.
                with patch.object(pro, "_manifest", return_value=manifest):
                    result = adapter.execute(binding, items, raw_root=raw, dry_run=False,
                        expected_sha256=pro._sha(target), backup=backup)
                self.assertTrue(result.receipt["comment_inverse_exact"])
                self.assertTrue(result.receipt["independent_readback"])
                self.assertEqual(len(result.receipt["changes"]), 1 if index == 2 else 2)
                baseline = result.upserts
                channels, info = pro.read_offline(binding, raw_root=raw)
                self.assertEqual(info["table_count"], 12)
                self.assertEqual({c.symbolic_path: c.comment for c in channels},
                                 {t.symbolic_path: t.comment for t in tags})
                self.assertEqual(build_plan(baseline, tags, channels, binding=binding).items, [])
            restored = pro.rollback_offline(binding, first_backup, expected_sha256=pro._sha(target))
            self.assertEqual(restored["sha256"], sha)


class ProOnlineComments(unittest.TestCase):
    def setUp(self):
        self.f = f = fixtures.ProOnlineTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.enterContext(patch.object(pro, "_manifest", return_value=f.manifest))
        self.adapter = McgsProAdapter(f.work, runner=self.run_mock)
        self.text = ""
        self.edits = []
        self.supported = True
        self.lose_comment = False

    def run_mock(self, command, *, tags=None, dry_run=True):
        f = self.f
        if command == pro.ProBridge.CATALOG:
            result = f.run_mock(command)
            if f.saved:
                result["variables"][f.alias.casefold()]["comment"] = self.text
            return result
        if command == pro.ProBridge.SYNC:
            report = f.run_mock(command, tags=tags, dry_run=dry_run)
            if not dry_run:
                self.imported = deepcopy(report)
            return report
        self.assertEqual(command, "data-edit")
        result = dict(f.base(), target=f.identity, stages={}, dry_run=dry_run,
                      committed=not dry_run, comment_plan=deepcopy(tags))
        if not dry_run:
            self.assertTrue(f.saved)
            edit, = tags
            self.assertEqual((edit["id"], edit["kind"], edit["alias"], edit["before"]),
                             (29, 1, f.alias, self.text))
            self.edits.append(edit)
            if not self.lose_comment:
                self.text = edit["comment"]
            f.target.write_bytes(("saved mock MCP " + str(len(self.edits))).encode())
            sha = pro._sha(f.target)
            stages = deepcopy(self.imported["stages"])
            raw = deepcopy(self.imported["original_root85"])
            stages["save"]["project_sha256"] = sha
            stages["root85"].update(project_sha256_before_worker=sha, project_sha256=sha)
            raw.update(project_sha256_before_worker=sha, project_sha256_after_worker=sha)
            result.update(project_sha256_after=sha, stages=stages, original_root85=raw)
        result["stages"]["capabilities"] = {"compiled_kinds": ["data-edit"] if self.supported else []}
        return result

    def apply(self, text, previous=None):
        f = self.f
        tag = replace(f.tag, comment=text)
        baseline, channels = (previous.upserts, previous.channels) if previous else ([], [])
        item, = build_plan(baseline, [tag], channels, binding=f.online).items
        self.assertEqual(item.action, DiffAction.UPDATE_METADATA if previous else DiffAction.ADD)
        output = self.adapter.execute(f.online, [item], dry_run=False, backup=f.backup(), raw_root=f.work,
                                      expected_sha256=pro._sha(f.target))
        self.assertEqual(output.receipt["comment_operation"], "data-edit")
        self.assertEqual(output.receipt["comment_count"], 1)
        self.assertTrue(output.receipt["native_compile_verified"])
        self.assertEqual((output.channels[0].comment, output.upserts[0].hmi_var_id), (text, 29))
        self.assertEqual(build_plan(output.upserts, [tag], output.channels, binding=f.online).items, [])
        return output

    def test_add_edit_clear_in_same_editor_with_independent_readback(self):
        first = self.apply("初始\n中文")
        # Raw preimages are exact, including the native line ending.
        first.channels[0].comment = self.text = "初始\r\n中文"
        second = self.apply("调节/\"温度\"", first)
        self.apply("", second)
        self.assertEqual(len(self.edits), 3)
        self.assertEqual(self.f.calls.count((pro.ProBridge.SYNC, False)), 1)
        self.assertFalse(list(self.f.work.glob("pro-pending-*")))

    def test_missing_native_capability_aborts_before_import(self):
        self.supported = False
        with self.assertRaisesRegex(ValueError, "能力"):
            self.apply("中文")
        self.assertFalse(self.f.saved)
        self.assertFalse(self.edits)

    def test_disagreement_after_save_keeps_no_replay_guard(self):
        self.lose_comment = True
        with self.assertRaisesRegex(ValueError, "目录回读"):
            self.apply("未保存")
        self.assertTrue(list(self.f.work.glob("pro-pending-*")))

    def test_native_field_contract_keeps_identity_and_rejects_wrong_preimage(self):
        f = self.f
        f.saved = True
        self.text = "原始\r\n注释"
        baseline = self.run_mock(pro.ProBridge.CATALOG)
        before = _Catalog(baseline["channels"], baseline["variables"], f.identity)
        edit = dict(alias=f.alias, path=f.native, id=29, kind=1, before=self.text, comment="")
        with self.assertRaisesRegex(ValueError, "原文"):
            notes.online_actions(before, [dict(edit, before="原始\n注释")], False)
        actions, expected = notes.online_actions(before, [edit], False)
        self.assertEqual(actions, [dict(action_id="note_000000", kind="data-edit",
                                       target=dict(module_id=2, native_id=29, name=f.alias),
                                       after=dict(fields=dict(comment="")))])
        self.assertEqual(expected.variables[f.alias.casefold()]["comment"], "")
        self.assertEqual(before.variables[f.alias.casefold()]["comment"], self.text)

    def test_worker_direct_contract_spans_native_memory_save_and_root85(self):
        f = self.f
        f.saved = True
        baseline = self.run_mock(pro.ProBridge.CATALOG)
        data = _Catalog(baseline["channels"], baseline["variables"], f.identity)
        bridge = SimpleNamespace(identity=f.editor, root="0x12340000", expected_sha=f.sha, project=f.target)
        request = dict(dry_run=False, editor=f.editor, identity=f.identity, expected_sha=f.sha,
                       device=f.binding.hmi_device, edits=[dict(alias=f.alias, path=f.native, id=29, kind=1,
                                                               before="", comment="温度设定")])
        report = dict(stages=dict(capabilities=dict(compiled_kinds=["data-edit"])))
        phases = []

        def catalog(client, phase, device, identity, ready=False):
            self.assertIs(client, bridge)
            self.assertEqual((device, identity, ready), (f.binding.hmi_device, f.identity, phase == "baseline"))
            phases.append(phase)
            return deepcopy(data)

        def execute(phase, actions):
            phases.append(phase)
            if phase == "root85":
                return {"direct_action_results": [{"result": {"actions": [{"apply": {"kind": "root85"}}]}}]}
            action, = actions
            self.assertEqual(action["kind"], "data-edit")
            value = data.variables[f.alias.casefold()]
            value.update(action["after"]["fields"])
            applied = dict(ok=True, kind="data-edit", module_id=2, after_record=value)
            row = dict(action_id=action["action_id"], direct_summary=dict(root=bridge.root,
                       project_path=str(f.target), disk_sha256=f.sha), result=dict(ok=True,
                       explicit_child_flushes_requested=False, root_save_requested=False,
                       actions=[dict(unit="data-edit", apply=applied)]))
            return dict(ok=True, execution_mode="direct", op="engineering-edit-batch",
                        native_result_may_be_partial=False, requested_action_count=1, completed_action_count=1,
                        direct_action_results=[row])

        def save(_execute, project, populated):
            self.assertEqual(populated["configuration_sha256"], "cfg")
            self.assertEqual(project, f.target)
            phases.append("save")
            return dict(project_sha256="e" * 64)

        def check(checker, project, digest):
            self.assertEqual(digest, "e" * 64)
            checker("root85", [])
            return dict(project_sha256="f" * 64)

        bridge.execute = execute
        modules = dict(pro_s7plus_persistence=SimpleNamespace(save_project=save, check_project=check),
                       sync_plc_to_hmi_pro_s7plus=SimpleNamespace(catalog=catalog, configuration_hash=lambda _: "cfg",
                       check_saved=lambda memory, saved, _: memory.check(saved, {})))
        with patch.dict(sys.modules, modules):
            output = notes.run_online(bridge, request, report)
        self.assertTrue(output["committed"])
        self.assertEqual(output["project_sha256_after"], "f" * 64)
        self.assertEqual(phases, ["baseline", "comments", "memory", "save", "root85", "saved"])
