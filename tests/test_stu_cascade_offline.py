"""Offline cascade guards and opt-in ACE transactions on disposable Stu copies."""
from dataclasses import replace
from hashlib import file_digest
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from tests.external_samples import native_enabled, sample

from engine.adapters.hmi.mcgs_stu_cleanup import (
    CASCADE, KEEP, ORPHAN, PROOFS, REBIND, McgsStuCleanupBridge, _Archive,
)
from engine.core.reconciler import HmiVariableRecord, ReconcileAction, ReconcileItem
from engine.core.rollback import create_backup
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem, HmiChannelSnapshot


def _rename(ch, var, tag):
    return ReconcileItem(ReconcileAction.PLC_RENAMED_IN_HMI, channel=ch, variable=var,
                         plc_tag=tag, rename_modes=(CASCADE, KEEP))


def _orphan(var):
    return ReconcileItem(ReconcileAction.ORPHAN_HMI_VARIABLE, variable=var, cleanup_mode=ORPHAN)


def _sha(path):
    with path.open("rb") as src:
        return file_digest(src, "sha256").hexdigest()


class CascadeGuardTests(unittest.TestCase):
    def setUp(self):
        self.ch = HmiChannelSnapshot(hmi_channel_path="DB.Old", hmi_var_name="旧变量", hmi_var_id=14,
                                     mcgs_kind=1, rw_dir=2, references=[])
        self.var = HmiVariableRecord("旧变量", 14, 1, bound_channels=("DB.Old",))
        self.tag = CanonicalTagIR(canonical_key="tia::DB.New", symbolic_path="DB.New", mcgs_kind=1)
        self.change = _rename(self.ch, self.var, self.tag)
        self.report = dict(var_name="旧变量", var_id=14, scan_complete=True, is_system=False,
                           uncovered_areas=[], device_channels=["设备0:DB.Old"], external_references=[],
                           project_sha256="a" * 64)

    def prepare(self, item, *, choice=None, **overrides):
        modes = {item.item_id: choice} if choice else {}
        refs = {"旧变量": dict(self.report, **overrides)}
        return McgsStuCleanupBridge._prepare([item], refs, "a" * 64, modes, "设备0")[0]

    def test_default_cascade_and_explicit_keep(self):
        self.assertEqual(self.prepare(self.change)["mode"], CASCADE)
        with self.assertRaisesRegex(ValueError, "在线级联"):
            self.prepare(self.change, external_references=["画面1"])
        keep = self.prepare(self.change, choice=KEEP, external_references=["画面1"])
        self.assertEqual(keep["mode"], REBIND)
        locked = replace(self.change, channel=replace(self.ch, alias_locked=True))
        with self.assertRaisesRegex(ValueError, "锁定"):
            self.prepare(locked)
        self.assertEqual(self.prepare(locked, choice=KEEP)["mode"], REBIND)
        long_path = "DB." + "温" * 32
        change = replace(self.change, plc_tag=replace(self.tag, symbolic_path=long_path,
                                                       canonical_key="tia::" + long_path))
        self.assertEqual(self.prepare(change)["target"]["symbolic_path"], long_path)
        with self.assertRaisesRegex(ValueError, "引用"):
            self.prepare(change, external_references=["画面1"])

    def test_stale_incomplete_or_mismatched_evidence_blocks_linked_actions(self):
        for item in (self.change, _orphan(self.var)):
            for bad in (dict(project_sha256=None), dict(project_sha256="b" * 64), dict(scan_complete=False),
                        dict(uncovered_areas=["插件"]), dict(is_system=True), dict(var_id=15),
                        dict(device_channels=[]), dict(device_channels=["设备1:DB.Old"]),
                        dict(device_channels=["DB.Old", "DB.Old"]), dict(external_references=["策略"])):
                with self.subTest(action=item.action, bad=bad), self.assertRaises(ValueError):
                    self.prepare(item, **bad)

    def test_all_bound_paths_must_be_proved_once(self):
        shared = replace(self.var, bound_channels=("DB.Old", "DB.Other"))
        paths = ["设备0:DB.Other", "设备0:DB.Old"]
        with self.assertRaisesRegex(ValueError, "授权"):
            self.prepare(_orphan(shared), device_channels=paths)
        orphan = _orphan(shared)
        refs = {"旧变量": dict(self.report, device_channels=paths)}
        def authorized(approved):
            return McgsStuCleanupBridge._prepare([orphan], refs, "a" * 64, {}, "设备0",
                approved_by_item={orphan.item_id: approved})[0]
        with self.assertRaisesRegex(ValueError, "授权"):
            authorized(["DB.Old"])
        self.assertEqual(authorized(shared.bound_channels)["mode"], ORPHAN)
        with self.assertRaises(ValueError):
            self.prepare(_orphan(shared))
        rename = replace(self.change, variable=shared)
        self.assertEqual(self.prepare(rename, device_channels=paths)["mode"], CASCADE)
        with self.assertRaises(ValueError):
            self.prepare(rename, device_channels=paths[:1])

    def test_protected_ids_block_removal_and_all_window_envelopes_are_checked(self):
        archive = SimpleNamespace(driver="siemens-s7plus", protected_ids={14}, peer_ids={14}, names={},
                                  ids={14: self.var}, variable=lambda obj: obj)
        operation = dict(mode=ORPHAN, variable=self.var, channel=None)
        with self.assertRaisesRegex(ValueError, "受保护"):
            _Archive.project(archive, [operation], None)
        report = dict(unsupported=[], supported_archives_roundtrip=True, opaque_devices_preserved=["2"],
                      s7plus_devices_checked=[dict(row_key="1", roundtrip_equal=True, channel_count=0)],
                      object_count=0, input_sha256="same")
        archive.native = SimpleNamespace(audit=lambda export: report)
        archive.channels, archive.objects, archive.peer = [], [], b""
        export = SimpleNamespace(index={"sha256": "same"}, rows=[("WndDevice", "1")],
                                 fp={"fingerprints": {"WndDevice": {"1": {}, "2": {}}}},
                                 blob=Mock(return_value=b"opaque"))
        with self.assertRaisesRegex(ValueError, "设备行清单"):
            _Archive.audit(archive, export, "1")
        export.rows.append(("WndDevice", "2"))
        archive.ft, archive.other_windows, archive._protect_peers = Mock(), {}, Mock()
        self.assertEqual(_Archive.audit(archive, export, "1"), report)
        export.blob.assert_called_once_with("WndDevice", "2", "lbObjects")
        archive.ft.StuWindow.parse.assert_called_once_with(b"opaque")
        archive._protect_peers.assert_called_once_with(archive.other_windows["2"])

    def test_independent_join_checks_protected_windows_and_numeric_ids(self):
        status = SimpleNamespace(hmi_name=SimpleNamespace(value=""), obj_id=0, bound_flag=0)
        obj = SimpleNamespace(id=14, name=SimpleNamespace(value="旧变量"), kind=1)
        channel = SimpleNamespace(plc_tag=SimpleNamespace(value="PLCTag"), hmi_name=obj.name,
                                  obj_id=14, obj_kind=1, bound_flag=-1)
        peer, doc = object.__new__(_Archive), object.__new__(_Archive)
        peer.__dict__.update(status=status, channels=[channel], name="设备1")
        doc.__dict__.update(status=status, channels=[], ids={14: obj}, names={"旧变量": obj},
                            window=SimpleNamespace(leaves=[]), leaf=None,
                            other_windows={"2": peer}, name="设备0")
        proof = dict(removed_var_ids=[], removed_var_names=[], renamed_variables=[])
        self.assertTrue(_Archive.verify_links(doc, proof)["zero_dangling_channels"])
        channel.obj_id = 15
        with self.assertRaisesRegex(ValueError, "悬空"):
            _Archive.verify_links(doc, proof)
        doc.names.clear()
        doc.ids.clear()
        with self.assertRaisesRegex(ValueError, "悬空"):
            _Archive.verify_links(doc, dict(proof, removed_var_ids=[14], removed_var_names=["旧变量"]))


@unittest.skipUnless(native_enabled(), "显式启用 Stu 隔离副本验收")
class IsolatedStuCascadeTests(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.gettempdir()) / "PlcMcgsSync-TrackU"
        base.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.project = self.work / "working.MCS"
        self.sidecar = self.work / "working.MCS.bak"
        self.bridge = McgsStuCleanupBridge(work_root=self.work)

    def copy(self, original, platform):
        digest = _sha(original)
        self.addCleanup(lambda: self.assertEqual(_sha(original), digest))
        shutil.copyfile(original, self.project)
        self.assertFalse(original.samefile(self.project))
        self.assertEqual(_sha(self.project), digest)
        shutil.copyfile(self.project, self.sidecar)
        self.binding = BindingConfig(plc_platform=platform, hmi_project_path=str(self.project),
                                     hmi_mode="offline_mcs")
        return digest

    def submit(self, inventory, items, *, xml_path=None, mixed=False):
        backup = create_backup(self.project, self.work / "backups")
        before = inventory.receipt["project_sha256"]
        options = dict(reference_map=inventory.reference_map, expected_sha256=before,
                       backup=backup, dry_run=False, xml_path=xml_path)
        if mixed:
            diffs = []
            for item in items:
                var, ch, target = item.variable, item.channel, item.plc_tag
                old = CanonicalTagIR(canonical_key=ch.canonical_key if ch else f"orphan::{var.var_id}",
                                     platform=self.binding.plc_platform, hmi_var_id=var.var_id,
                                     hmi_var_name=var.var_name, mcgs_kind=var.mcgs_kind,
                                     hmi_channel_path=ch.hmi_channel_path if ch else "",
                                     symbolic_path=ch.symbolic_path if ch else "")
                diffs.append(DiffItem(
                    action=DiffAction.RENAME_CANDIDATE if target else DiffAction.ORPHAN_HMI_VARIABLE,
                    old_tag=old, new_tag=target, canonical_key=(target or old).canonical_key,
                    symbolic_path=(target or old).symbolic_path, hmi_var_id=var.var_id,
                    hmi_var_name=var.var_name, requires_reference_check=True, cleanup_mode=item.cleanup_mode))
            execution = self.bridge.execute_mixed(self.binding, diffs, inventory=inventory, **options)
            result = execution.receipt
            self.assertEqual(execution.accepted_ids, {i.item_id for i in diffs})
            self.assertEqual(len(execution.removed), len(result["removed_paths"]) + len(result["changed_paths"]))
            self.assertEqual([(t.hmi_var_id, t.hmi_var_name) for t in execution.upserts],
                             [(r["var_id"], r["new_name"]) for r in result["renamed_variables"]])
        else:
            result = self.bridge.execute_offline(self.binding, items, **options)
        self.assertTrue(all(result["proofs"][p] for p in PROOFS))
        self.assertTrue(all(result[k] is True for k in (
            "independent_readback", "references_rechecked", "committed", "published", "peer_unchanged",
            "variable_ids_unchanged", "all_unlisted_fields_unchanged", "all_original_rows_preserved",
            "all_written_values_reread_equal", "zero_dangling_channels")))
        self.assertEqual(result["dangling_channel_count"], 0)
        self.assertEqual(result["checked_device_rows"], ["1"])
        self.assertEqual(result["table_count"], inventory.receipt["table_count"])
        self.assertEqual({(c["table"], c["field"]) for c in result["changes"]},
                         {("System", "lbContext"), ("WndDevice", "lbObjects")})
        self.assertFalse(result["simulated"] or result["native_compile_verified"])
        self.assertNotEqual(before, _sha(self.project))
        self.assertEqual(result["project_sha256"], _sha(self.project))
        print("Stu copy", result["driver"], result["source_sha256"], "->", result["project_sha256"],
              result["channel_count"], result["variable_count"], result["removed_paths"],
              result["renamed_variables"], flush=True)
        return result, backup

    def undo(self, result, backup):
        self.bridge.rollback(self.binding, backup, expected_sha256=result["project_sha256"])
        self.assertEqual(_sha(self.project), backup["source_sha256"])
        self.assertEqual(_sha(self.sidecar), backup["bak_sha256"])

    def check_rename(self, original, current, old, new_name, path, result):
        self.assertEqual(result["renamed_variables"], [dict(var_id=old.hmi_var_id, old_name=old.hmi_var_name,
                                                           new_name=new_name, old_path=old.hmi_channel_path,
                                                           new_path=path)])
        updated, = [c for c in current.channels if c.hmi_channel_path == path]
        self.assertEqual((updated.hmi_var_id, updated.hmi_var_name), (old.hmi_var_id, new_name))
        self.assertNotIn(old.hmi_channel_path, {c.hmi_channel_path for c in current.channels})
        self.assertNotIn(old.hmi_var_name, {v.var_name for v in current.variables})
        self.assertEqual(current.variables, [
            replace(v, var_name=new_name, bound_channels=(path,)) if v.var_id == old.hmi_var_id else v
            for v in original.variables if v.var_id not in result["removed_var_ids"]])

    @unittest.skipUnless(sample("R8_PROJECT").is_file() and os.getenv("PLCMCGSSYNC_TEST_R8_REFERENCED"),
                         "需要 R8_PROJECT 和 R8_REFERENCED 样本配置")
    def test_r8_linked_orphan_then_s7plus_cascade(self):
        from tests.test_reconciler_and_cleanup import S7_SOURCE
        before = self.copy(S7_SOURCE, "tia_portal")
        prefix = "设备0_PLC_Tags_默认变量表_"
        a, b, consumer = prefix + "Q13_7", prefix + "Q13_6", os.environ["PLCMCGSSYNC_TEST_R8_REFERENCED"]
        inv = self.bridge.read_offline(self.binding, reference_names=[a, b, consumer])
        variables = {v.var_name: v for v in inv.variables}
        var = variables[a]
        path, = var.bound_channels
        self.assertTrue(inv.reference_map[consumer]["external_references"])
        fake = {consumer: dict(inv.reference_map[consumer], external_references=[])}
        with self.assertRaisesRegex(RuntimeError, "引用"):
            self.bridge.delete_orphan_variable(self.binding, variables[consumer], expected_sha256=before,
                                               reference_map=fake)
        self.assertEqual(_sha(self.project), before)
        removed, undo_first = self.submit(inv, [_orphan(var)])
        self.assertEqual((removed["removed_var_ids"], removed["removed_paths"]), ([var.var_id], [path]))
        post = self.bridge.read_offline(self.binding, reference_names=[b])
        self.assertEqual(post.channels, [c for c in inv.channels if c.hmi_var_name != a])
        self.assertEqual(post.variables, [v for v in inv.variables if v.var_name != a])
        old, = [c for c in post.channels if c.hmi_var_name == b]
        new = CanonicalTagIR(canonical_key="tia::Q13_7", symbolic_path="Q13_7", symbol_parts=["Q13_7"],
                             container_kind="plc_tag_table", container_name="默认变量表", canonical_type="Bool",
                             mcgs_kind=1, access="RW", hmi_channel_path=path)
        item = _rename(old, variables[b], new)
        renamed, undo_second = self.submit(post, [item])
        current = self.bridge.read_offline(self.binding)
        self.check_rename(post, current, old, a, path, renamed)
        self.undo(renamed, undo_second)
        self.undo(removed, undo_first)
        self.assertEqual(_sha(self.project), before)

    @unittest.skipUnless(sample("R8_PROJECT").is_file(), "需要 PLCMCGSSYNC_TEST_R8_PROJECT")
    def test_r8_two_channels_sharing_one_variable(self):
        from tests.test_reconciler_and_cleanup import S7_SOURCE
        from engine.adapters.hmi.mcgs_stu_freetag import _ps, _run
        before = self.copy(S7_SOURCE, "tia_portal")
        base = _run([*_ps(self.bridge.skill), "baseline", "-Project", self.project, "-Out", self.work / "fixture"],
                    cwd=self.work)
        self.assertEqual(base["sha256"], before)
        # A second private copy with two spare Bool channels referencing
        # one variable by the same name and ID. No raw database edits.
        code = """
from pathlib import Path
from dataclasses import replace
import sys
sys.path.insert(0, sys.argv[1])
import native_tool as native
import mcs_device_s7plus as s7
e = native.Export(sys.argv[2])
wd, od = e.blob("WndDevice","1","lbObjects"), e.blob("System","ObjData","lbContext")
doc = s7.checked_archive(wd)
channels = doc.device.channels
def spare(tag):
    ch, = [c for c in channels if c.plc_tag.value == "PLC.Tags.默认变量表." + tag]
    return ch
a, b = spare("Q13_7"), spare("Q13_5")
assert a.obj_kind == b.obj_kind == 1
doc.device.channels = tuple(replace(c, hmi_name=a.hmi_name, obj_id=a.obj_id, bound_flag=a.bound_flag)
                            if c is b else c for c in channels)
wd2 = doc.encode()
s7.audit_s7plus_archive(wd2, od)
native.write_device_patch(e, "1", Path("shared-patch"), wd, od, dict(new_wd_raw=wd2, new_od_raw=od))
"""
        subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code,
                        str(self.bridge.skill / "scripts"), base["export_directory"]], cwd=self.work,
                       check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        second = self.work / "shared.MCS"
        prepared = _run([*_ps(self.bridge.skill), "apply", "-Project", base["snapshot"],
                         "-Manifest", self.work / "shared-patch/manifest.json", "-Out", second, "-Commit"],
                        cwd=self.work)
        self.assertEqual(_sha(self.project), before)
        self.assertTrue(prepared["all_unlisted_fields_unchanged"] and prepared["all_written_values_reread_equal"])
        self.assertEqual(prepared["output_sha256"], _sha(second))
        self.project = second
        self.sidecar = second.with_name(second.name + ".bak")
        shutil.copyfile(second, self.sidecar)
        self.binding = replace(self.binding, hmi_project_path=str(second))
        name = "设备0_PLC_Tags_默认变量表_Q13_7"
        inv = self.bridge.read_offline(self.binding, reference_names=[name])
        var, = [v for v in inv.variables if v.var_name == name]
        self.assertEqual(set(var.bound_channels), {"PLC.Tags.默认变量表.Q13_7", "PLC.Tags.默认变量表.Q13_5"})
        result, backup = self.submit(inv, [_orphan(var)], mixed=True)
        self.assertEqual(set(result["removed_paths"]), set(var.bound_channels))
        self.assertEqual(result["removed_var_ids"], [var.var_id])
        after = self.bridge.read_offline(self.binding)
        self.assertEqual(after.channels, [c for c in inv.channels if c.hmi_var_id != var.var_id])
        self.assertEqual(after.variables, [v for v in inv.variables if v.var_id != var.var_id])
        self.undo(result, backup)

    @unittest.skipUnless(sample("FREETAG_PROJECT").is_file() and all(os.getenv("PLCMCGSSYNC_TEST_FREETAG_" + k)
                         for k in ("VARIABLE", "PEER", "REFERENCED")), "需要 FreeTag 工程及三个样本变量")
    def test_freetag_cascade_with_linked_orphan_in_one_transaction(self):
        from tests.test_reconciler_and_cleanup import FT_SOURCE
        before = self.copy(FT_SOURCE, "inovance_ifa")
        a = os.environ["PLCMCGSSYNC_TEST_FREETAG_PEER"]
        b = os.environ["PLCMCGSSYNC_TEST_FREETAG_VARIABLE"]
        referenced = os.environ["PLCMCGSSYNC_TEST_FREETAG_REFERENCED"]
        inv = self.bridge.read_offline(self.binding, reference_names=[a, b, referenced])
        variables = {v.var_name: v for v in inv.variables}
        consumer, = [c for c in inv.channels if c.hmi_var_name == referenced]
        ref = inv.reference_map[referenced.casefold()]
        self.assertTrue(ref["external_references"])
        proposed = CanonicalTagIR(platform="inovance_ifa", canonical_key="ifa::Application.输出.蜂鸣指示",
                                  symbolic_path="Application.输出.蜂鸣指示", mcgs_kind=1, canonical_type="Bool")
        blocked = _rename(consumer, variables[referenced], proposed)
        with self.assertRaisesRegex(ValueError, "在线级联"):
            self.bridge.execute_offline(self.binding, [blocked], reference_map=inv.reference_map,
                                        expected_sha256=before)
        fake = {referenced.casefold(): dict(ref, external_references=[])}
        with self.assertRaisesRegex(RuntimeError, "在线级联"):
            self.bridge.execute_offline(self.binding, [blocked], reference_map=fake, expected_sha256=before)
        self.assertEqual(_sha(self.project), before)
        old, = [c for c in inv.channels if c.hmi_var_name == b]
        parent, _, leaf = old.hmi_channel_path.rpartition(".")
        self.assertTrue(parent and leaf and b.endswith(leaf))
        replacement = leaf + "_测试改名"
        path = parent + "." + replacement
        new = CanonicalTagIR(platform="inovance_ifa", canonical_key="ifa::" + path, symbolic_path=path,
                             mcgs_kind=2, canonical_type="Float32", access="RW")
        xml = self.work / "proposed.xml"
        # Detached XML only. Feed the real nested FreeTag tree to its native codec.
        code = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
from engine.core.hmi_reference_scanner import _Jet
import mcs_device_freetag as ft
jet = _Jet(Path(sys.argv[3]).read_bytes())
key, = [r["Id"] for r in jet.records(2) if r["Name"] == "WndDevice"]
device, = jet.records(key)
archive = ft.WndDeviceArchive.parse(device["lbObjects"])
text = ft.export_symbolconfiguration_xml(archive.type_tree)
assert text.count(sys.argv[5]) == 1
Path(sys.argv[4]).write_text(text.replace(sys.argv[5], sys.argv[6]), "utf-8")
"""
        subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code,
                        str(Path(__file__).resolve().parents[1]), str(self.bridge.skill / "scripts/native"),
                        str(self.project), str(xml), leaf, replacement], cwd=self.work, check=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        result, backup = self.submit(inv, [_rename(old, variables[b], new), _orphan(variables[a])],
                                     xml_path=xml, mixed=True)
        self.assertEqual(result["removed_var_names"], [a])
        self.assertEqual(result["removed_paths"], list(variables[a].bound_channels))
        current = self.bridge.read_offline(self.binding)
        self.assertNotIn(a, {c.hmi_var_name for c in current.channels})
        self.assertEqual(len(current.channels), len(inv.channels) - 1)
        expected = b.removesuffix(leaf) + replacement
        self.assertGreater(len(expected.encode("utf-16-le")), 62)
        self.check_rename(inv, current, old, expected, path, result)
        self.undo(result, backup)
        self.assertEqual(_sha(self.project), before)
