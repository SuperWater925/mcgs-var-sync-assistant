"""Track F. Real ACE exercise is opt-in and operates on temporary copies only."""
from collections import Counter
from dataclasses import replace
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from engine.adapters.plc.inovance_ifa import InovanceIfaAdapter, normalize_iec
from engine.adapters.hmi.mcgs_stu_freetag import DRIVER, PROOFS, McgsStuFreeTagBridge
from engine.core.diff_engine import build_plan
from engine.core.ifa_watcher import IfaProjectWatcher
from engine.core.naming import native_name
from engine.core.rollback import create_backup
from engine.ir.models import BindingConfig, HmiChannelSnapshot, utc_now
from tests.external_samples import bridge_root, native_enabled, sample

FIXTURES = Path(__file__).resolve().parent / "fixtures/ifa/raw"
XML = FIXTURES / "plc_symbols.xml"
MANIFEST = FIXTURES / "plc_tags_manifest.json"
WORK = Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "PlcMcgsSync-M4-iFA"
SKILL = bridge_root()
SOLUTION = sample("IFA_PROJECT")
PROJECT = sample("FREETAG_PROJECT")


def sha(path):
    with Path(path).open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


class Isolated(unittest.TestCase):
    def setUp(self):
        WORK.mkdir(exist_ok=True, parents=True)
        temp = tempfile.TemporaryDirectory(dir=WORK)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.project = self.work / "project.MCS"
        self.project.write_bytes(b"fixture")
        self.binding = BindingConfig(name="iFA", plc_platform="inovance_ifa",
                                     plc_project_path=str(self.work / "PLC.fasln"),
                                     hmi_project_path=str(self.project))
        self.adapter = InovanceIfaAdapter(cache_root=self.work / "cache")
        self.bridge = McgsStuFreeTagBridge(work_root=self.work)

    def check_parser(self, module, parser, argv):
        """Import only argparse definitions. Do not dispatch the parsed operation."""
        script = ("import sys;sys.path.insert(0,sys.argv.pop(1));"
                  f"from {module} import {parser};{parser}().parse_args(sys.argv[1:])")
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", script,
                                 str(SKILL / "scripts"), *argv], capture_output=True,
                                encoding="utf-8", errors="replace", cwd=self.work,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(native_enabled() and SOLUTION.is_file() and PROJECT.is_file(),
                     "需要启用实物验证并配置 PLCMCGSSYNC_TEST_IFA_PROJECT 和 PLCMCGSSYNC_TEST_FREETAG_PROJECT")
class PlantCopyTests(Isolated):
    def test_plant_copy_scan_append_readback_and_rollback(self):
        plc = SOLUTION.parent
        self.assertEqual(SOLUTION.suffix.casefold(), ".fasln")
        self.assertEqual(PROJECT.suffix.casefold(), ".mcs")
        application, = plc.glob("PLC/*/*.inoapp")
        originals = {"fasln": SOLUTION, "inoapp": application, "mcs": PROJECT}
        before = {k: sha(p) for k, p in originals.items()}
        evidence = dict(source_before_sha256=before, simulated=False, native_compile_verified=False,
                        gui_launched=False, live_ifa_tested=False, online_stu_tested=False)
        try:
            source = self.work / "PLC-copy"
            for name, original in originals.items():
                target = self.project if name == "mcs" else source / original.relative_to(plc)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(original, target)
                self.assertEqual(sha(target), before[name])
            b = replace(self.binding, hmi_mode="offline_mcs", plc_project_path=str(source / originals["fasln"].name))
            start = time.perf_counter()
            tags = self.adapter.collect(b)
            elapsed = round((time.perf_counter() - start) * 1000, 2)
            info = self.adapter.last_receipt
            xml = Path(info["xml_path"])
            evidence["export"] = dict(elapsed_ms=elapsed, flat_tag_count=len(tags),
                                      container_count=len({t.container_name for t in tags}),
                                      gvl_count=len({t.container_name for t in tags if t.container_kind == "gvl"}),
                                      by_container_kind=dict(Counter(t.container_kind for t in tags)),
                                      by_kind=dict(Counter(t.mcgs_kind for t in tags)),
                                      by_access=dict(Counter(t.access for t in tags)),
                                      support_counts=info["support_counts"], xml_sha256=sha(xml),
                                      manifest_sha256=sha(info["manifest_path"]))
            self.assertEqual(info["source_sha256"], before["inoapp"])
            for project in (source, source / application.relative_to(plc)):
                replay = self.adapter.collect(replace(b, plc_project_path=str(project)))
                self.assertEqual([t.content_hash for t in tags], [t.content_hash for t in replay])
            channels = self.bridge.read_offline(b)
            evidence["before"] = self.bridge.last_receipt
            by_key = {c.canonical_key: c for c in channels}
            self.assertEqual(set(by_key), {t.canonical_key for t in tags})
            self.assertEqual(len(channels), len(tags))
            self.assertTrue(all(c.hmi_var_id is not None for c in channels))
            matches = sum(c.hmi_var_name == native_name(
                b.hmi_platform, "inovance_freetag", b.hmi_device, c.hmi_channel_path) for c in channels)
            long_names = sum(len(c.hmi_var_name.encode("utf-16-le")) > 62 for c in channels)
            self.assertEqual(matches, len(channels))
            self.assertGreater(long_names, 0)
            evidence["native_names"] = dict(matched=matches, total=len(channels), over_62_bytes=long_names)
            # A complete live directory provides the same targets without a ledger.
            cold = build_plan([], tags, channels, binding_id=b.binding_id, binding=b)
            baseline = []
            for t in tags:
                c = by_key[t.canonical_key]
                self.assertEqual((t.canonical_type, t.mcgs_kind, t.string_length),
                                 (c.canonical_type, c.mcgs_kind, c.string_length))
                baseline.append(replace(t, access=c.access, comment=c.comment or "",
                                        external_writable=c.access != "RO", rw_dir=c.rw_dir,
                                        hmi_channel_path=c.hmi_channel_path, hmi_var_id=c.hmi_var_id,
                                        hmi_var_name=c.hmi_var_name, content_hash=""))
            plan = build_plan(baseline, tags, channels, binding_id=b.binding_id, binding=b)
            self.assertEqual(cold.summary["by_action"], plan.summary["by_action"])
            restricted = sum(t.access != by_key[t.canonical_key].access for t in tags)
            self.assertEqual(plan.summary["by_action"], {"UPDATE_ACCESS": restricted})
            self.assertEqual(plan.summary["require_confirm_count"], restricted)
            evidence["diff"] = dict(policy=plan.policy, cold_without_ledger=cold.summary,
                                    baseline_source="reconstructed_from_matched_hmi_channels",
                                    reconstructed_baseline=plan.summary)
            # The supplied pair already has exact path coverage. Add one clearly artificial
            # scalar only to a detached copy of the exported XML, never to a PLC project.
            tree = ET.parse(xml)
            group = ET.SubElement(tree.find("NodeList/Node"), "Node", name="M4隔离测试")
            ET.SubElement(group, "Node", name="原厂变量长名回读及回滚验证", type="T_REAL", offset="0", access="readwrite")
            probe = self.work / "verification.xml"
            tree.write(probe, encoding="utf-8", xml_declaration=True)
            detached = self.adapter.collect(b, raw_root=probe)
            self.assertEqual(len(detached), len(tags) + 1)
            added = build_plan(baseline, detached, channels, binding_id=b.binding_id, binding=b)
            item, = [i for i in added.items if i.action == "ADD"]
            self.assertEqual(item.execution_tier, "auto_apply")
            self.assertEqual(added.summary["auto_apply_count"], 1)
            self.assertEqual(added.summary["require_confirm_count"], restricted)
            self.assertEqual(item.symbolic_path, "Application.M4隔离测试.原厂变量长名回读及回滚验证")
            self.assertEqual(item.hmi_var_name, "设备0_Application_M4隔离测试_原厂变量长名回读及回滚验证")
            self.assertGreater(len(item.hmi_var_name.encode("utf-16-le")), 62)
            evidence["probe"] = dict(origin="additional_scalar_in_isolated_export_only",
                                     path=item.symbolic_path, sha256=sha(probe), summary=added.summary)
            bak = Path(str(self.project) + ".bak")
            shutil.copyfile(self.project, bak)
            backup = create_backup(self.project, self.work / "backups")
            self.assertEqual(backup["bak_sha256"], before["mcs"])
            options = dict(xml_path=probe, expected_sha256=before["mcs"])
            preview = self.bridge.execute_offline(b, [item], **options)
            self.assertFalse(preview.receipt["committed"])
            self.assertEqual(sha(self.project), before["mcs"])
            written = self.bridge.execute_offline(b, [item], backup=backup, dry_run=False, **options)
            receipt = written.receipt
            evidence["write"] = receipt
            self.assertEqual(written.accepted_ids, {item.item_id})
            self.assertTrue(receipt["committed"] and receipt["independent_readback"])
            self.assertTrue(all(receipt["proofs"][k] is True for k in PROOFS))
            self.assertEqual(receipt["table_count"], 12)
            self.assertEqual(receipt["pending_native_bindings"], [
                dict(path=item.symbolic_path, raw_obj_id=0, bound_flag=0,
                     resolved_var_id=written.upserts[0].hmi_var_id)])
            self.assertEqual(receipt["execution_mode"], "offline_mcs_freetag")
            self.assertFalse(receipt["simulated"] or receipt["native_compile_verified"])
            self.assertEqual(receipt["project_sha256"], sha(self.project))
            self.assertNotEqual(before["mcs"], sha(self.project))
            self.assertEqual(sha(bak), before["mcs"])
            after = self.bridge.read_offline(b)
            self.assertEqual(len(after), len(channels) + 1)
            reread = {c.canonical_key: c for c in after}
            self.assertEqual({k: reread[k] for k in by_key}, by_key)
            self.assertEqual(reread[item.canonical_key].hmi_var_id, written.upserts[0].hmi_var_id)
            self.assertEqual(reread[item.canonical_key].hmi_var_name, item.hmi_var_name)
            self.assertEqual(reread[item.canonical_key].mcgs_kind, 2)
            self.assertEqual(self.bridge.last_receipt["variable_count"], evidence["before"]["variable_count"] + 1)
            evidence["published_readback"] = self.bridge.last_receipt
            evidence["new_channel"] = reread[item.canonical_key].to_dict()
            restored = self.bridge.rollback(b, backup, expected_sha256=receipt["project_sha256"])
            self.assertEqual(restored["sha256"], before["mcs"])
            self.assertEqual(sha(self.project), before["mcs"])
            self.assertEqual(sha(bak), before["mcs"])
            evidence["rollback"] = dict(restored_sha256=sha(self.project), bak_restored_sha256=sha(bak),
                                        staged_bak_from_isolated_copy=True, backup_id=backup["backup_id"])
            # Independent comment-only transaction on the restored temporary database.
            old = next(t for t, plc_tag in zip(baseline, tags, strict=True)
                       if t.access == plc_tag.access == "RW" and t.rw_dir == 2)
            changed = replace(old, comment="M4 隔离回读验证", comment_available=True, content_hash="")
            metadata, = build_plan([old], [changed], [by_key[old.canonical_key]], binding=b).items
            self.assertEqual((metadata.action, metadata.execution_tier), ("UPDATE_METADATA", "auto_apply"))
            snap = create_backup(self.project, self.work / "backups")
            update = self.bridge.execute_offline(b, [metadata], xml_path=xml, expected_sha256=before["mcs"],
                                                 backup=snap, dry_run=False)
            self.assertEqual(update.upserts[0].hmi_var_id, old.hmi_var_id)
            self.assertEqual([(d["table"], d["field"]) for d in update.receipt["changes"]],
                             [("System", "lbContext")])
            self.assertEqual(next(c.comment for c in update.channels if c.canonical_key == old.canonical_key),
                             changed.comment)
            self.bridge.rollback(b, snap, expected_sha256=update.receipt["project_sha256"])
            self.assertEqual(sha(self.project), before["mcs"])
            evidence["metadata_only"] = dict(changed_fields=["System/ObjData/lbContext"],
                                             project_sha256=update.receipt["project_sha256"],
                                             restored_sha256=sha(self.project), independent_readback=True)
        finally:
            evidence["source_after_sha256"] = {k: sha(p) for k, p in originals.items()}
            self.assertEqual(before, evidence["source_after_sha256"])
        evidence.update(ok=True, checked_at=utc_now())
        tmp = self.work / "evidence.json"
        tmp.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, WORK / "m4_ifa_evidence.json")


class SourceTests(Isolated):
    def test_manifest_paths_permissions_arrays_and_identity(self):
        tags = self.adapter.collect(self.binding, raw_root=FIXTURES)
        self.assertTrue(self.adapter.capabilities.implemented)
        self.assertEqual(len(tags), 6)
        for t in tags:
            self.assertEqual((t.platform, t.addressing_mode, t.canonical_key),
                             ("inovance_ifa", "symbolic", "ifa::" + t.symbolic_path))
            self.assertEqual(t.eligibility, "eligible")
        self.assertEqual((tags[1].container_name, tags[1].comment, tags[1].access),
                         ("触摸屏保持", "实测温度", "RO"))
        self.assertFalse(tags[1].external_writable)
        self.assertEqual((tags[2].mcgs_kind, tags[2].string_length), (3, 12))
        self.assertEqual(tags[3].array_dimensions, [{"part_index": 3, "bounds": [[1, 2]]}])
        self.assertEqual(tags[4].symbol_parts[-1], [2])
        self.assertEqual(tags[-1].access, "WO")
        self.assertEqual(self.adapter.last_receipt["xml_sha256"], sha(XML))
        self.assertEqual(self.adapter.last_receipt["manifest_sha256"], sha(MANIFEST))
        self.assertEqual(self.adapter.collect(self.binding, raw_root=MANIFEST), tags)
        self.assertEqual(self.adapter.last_receipt["reused_count"], 1)
        receipt = Path(self.adapter.last_receipt["receipt_path"])
        self.assertTrue(receipt.is_relative_to(self.work))
        self.assertEqual(json.loads(receipt.read_bytes()), self.adapter.last_receipt)

    def test_iec_and_cip_aliases(self):
        for label, result in [("T_BOOL", ("Bool", 1, None)), ("0xCA", ("Float32", 2, None)),
                              (195, ("Int16", 2, None)), ("CIP_DINT", ("Int32", 2, None)),
                              ("T_STRING12", ("String", 3, 12)), ("WSTRING[28]", ("WString", 3, 28)),
                              ("UDINT", ("UInt32", 2, None)), ("LREAL", ("Float64", 2, None)),
                              ("T_VendorThing", ("Unknown", None, None))]:
            with self.subTest(label=label):
                self.assertEqual(normalize_iec(label), result)

    def test_real_block_cache_records_output_hash_and_relative_path(self):
        from engine.core.registry_db import RegistryDB
        db = RegistryDB(self.work / "registry.sqlite")
        self.addCleanup(db.close)
        binding = db.save_binding(self.binding)
        source = InovanceIfaAdapter(db, self.work / "cache")
        source.collect(binding, raw_root=XML)
        row, = db.list_blocks(binding.binding_id)
        self.assertEqual(row["collection"], "ifa")
        self.assertEqual(row["xml_sha256"], sha(XML))
        self.assertEqual(Path(source.last_receipt["raw_root"]) / row["xml_rel_path"],
                         Path(source.last_receipt["xml_path"]))

    def test_filter_on_cache_hit_keeps_complete_view_for_revocation(self):
        for options, expected in [({"include_gvls": "点动"}, [5]),
                                  ({"exclude_containers": ["触摸屏保持"]}, [5]),
                                  ({"include_containers": ["触摸屏保持"], "exclude_gvls": ["点动"],
                                    "include_prefixes": ["application.触摸屏保持.温"],
                                    "exclude_prefixes": "Application.触摸屏保持.温区[2]"}, [1, 3])]:
            tags = self.adapter.collect(replace(self.binding, plc_filter=options), raw_root=MANIFEST)
            self.assertEqual([i for i, t in enumerate(tags) if t.eligibility == "eligible"], expected)
            self.assertEqual(len(tags), 6)
            self.assertEqual(len(build_plan([], tags, [], binding=self.binding).items), len(expected))
        self.assertEqual(self.adapter.last_receipt["reused_count"], 1)
        with self.assertRaises(ValueError):
            self.adapter.collect(replace(self.binding, plc_filter={"include_gvls": 1}), raw_root=FIXTURES)

    def test_manifest_only_pending_and_invalid_inventory(self):
        payload = json.loads(MANIFEST.read_bytes())
        target = self.work / "only.json"
        def collect():
            target.write_text(json.dumps(payload), "utf-8")
            return self.adapter.collect(self.binding, raw_root=target)
        rows = payload["tags"]
        rows[0].update(iec_type="MotionControl")
        rows[1].update(external_visible=False)
        rows[2].update(access="unknown")
        rows[3].update(iec_type=None, typeclass=None, cip_type=195)
        tags = collect()
        self.assertEqual([t.eligibility for t in tags[:3]], ["pending_validation", "excluded", "pending_validation"])
        self.assertEqual(tags[3].canonical_type, "Int16")
        self.assertIsNone(self.adapter.last_receipt["xml_path"])
        rows[4]["plc_tag"] = rows[3]["plc_tag"].upper()
        with self.assertRaisesRegex(ValueError, "重复"):
            collect()
        rows.pop()
        with self.assertRaisesRegex(ValueError, "数量"):
            collect()
        rows.clear()
        with self.assertRaisesRegex(ValueError, "数量"):
            collect()
        self.assertEqual(self.adapter.last_receipt, {"ok": False, "complete": False})
        payload["summary"]["flat_tag_count"] = 0
        self.assertEqual(collect(), [])
        self.assertIs(self.adapter.last_receipt["complete"], False)
        self.assertIn("empty_source", self.adapter.last_receipt["incomplete_reasons"])

    def test_symbol_xml_replay_and_cache_tamper(self):
        tags = self.adapter.collect(self.binding, raw_root=XML)
        ref = InovanceIfaAdapter(cache_root=self.work).collect(self.binding, raw_root=MANIFEST)
        def fields(t):
            return (t.canonical_key, t.canonical_type, t.access, t.array_dimensions, t.string_length)
        self.assertEqual(list(map(fields, tags)), list(map(fields, ref)))
        receipt = self.adapter.last_receipt
        self.assertNotEqual(Path(receipt["xml_path"]), XML)
        Path(receipt["manifest_path"]).write_bytes(b"{}")
        self.assertEqual(self.adapter.collect(self.binding, raw_root=XML), tags)
        self.assertFalse(self.adapter.last_receipt["reused_count"])
        invalid = self.work / "invalid.xml"
        invalid.write_bytes(XML.read_bytes().replace(b'basetype="T_INT"', b'basetype="T_BAD"'))
        partial = self.adapter.collect(self.binding, raw_root=invalid)
        self.assertEqual([t.eligibility for t in partial[3:5]], ["pending_validation"] * 2)
        self.assertEqual(partial[-1], replace(tags[-1], source_file=str(invalid),
                                              source_modified_utc=partial[-1].source_modified_utc))
        self.assertIn("T_BAD", self.adapter.last_receipt["warnings"][0])

    @unittest.skipUnless((SKILL / "scripts/plc_export_tags.py").is_file(), "需要只读汇川导出器")
    def test_plcopen_export_cli_documentation_and_cache(self):
        source = FIXTURES / "plcopen.xml"
        expected = self.adapter.collect(self.binding, raw_root=MANIFEST)
        cmd = self.adapter.build_command(self.binding, self.work, raw_root=source)
        self.assertEqual(cmd[1:5], ["-I", "-B", "-X", "utf8"])
        tags = self.adapter.collect(self.binding, raw_root=source)
        self.assertEqual([t.content_hash for t in tags], [t.content_hash for t in expected])
        self.assertTrue(Path(self.adapter.last_receipt["xml_path"]).is_file())
        self.assertEqual(self.adapter.collect(self.binding, raw_root=source), tags)
        self.assertEqual(self.adapter.last_receipt["reused_count"], 1)
        self.assertEqual(self.adapter.collect(self.binding, raw_root=source, force_full=True), tags)
        self.assertEqual(self.adapter.last_receipt["exported_count"], 1)

    @staticmethod
    def fake_export(argv, *, cwd, **options):
        for src in (XML, MANIFEST):
            shutil.copyfile(src, cwd / src.name)
        if "--addr" in argv:
            data = json.loads(MANIFEST.read_bytes())
            data["source"] = "live-ifa:http://127.0.0.1:9000 (device=PLC_1/PLC-1)"
            (cwd / MANIFEST.name).write_text(json.dumps(data), "utf-8")
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    def test_project_directory_fasln_and_inoapp_commands_and_invalidated_cache(self):
        solution = Path(self.binding.plc_project_path)
        solution.touch()
        compiled = self.work / "PLC/Controller/plc.a.inoapp"
        compiled.parent.mkdir(parents=True)
        compiled.write_bytes(b"compiled-A")
        runner = Mock(side_effect=self.fake_export)
        adapter = InovanceIfaAdapter(cache_root=self.work / "cache", runner=runner)
        for source in (self.work, solution, compiled):
            b = replace(self.binding, plc_project_path=str(source))
            self.assertEqual(len(adapter.collect(b, force_full=True)), 6)
            command = runner.call_args.args[0]
            self.assertEqual(command[-2:], ["--inoapp", str(compiled)])
            self.assertNotIn("--addr", command)
            self.assertEqual(adapter.last_receipt["source_sha256"], sha(compiled))
        adapter.collect(b)
        self.assertEqual(runner.call_count, 3)
        compiled.write_bytes(b"compiled-B")
        adapter.collect(b)
        self.assertEqual(runner.call_count, 4)

    def test_openapi_read_only_no_compiled_fallback_and_no_cache(self):
        from tests.test_ifa_sources import synthetic_ifa_tool
        tool = synthetic_ifa_tool(self, self.work)
        runner = Mock(side_effect=self.fake_export)
        adapter = InovanceIfaAdapter(cache_root=self.work / "cache", runner=runner)
        b = replace(self.binding, plc_filter={"ifa_mode": "openapi", "ifa_device_id": "PLC-1"})
        with patch.dict(os.environ, {"MCGS_IFA_TOOL": str(tool)}):
            self.assertEqual(len(adapter.collect(b)), 6)
            cmd = runner.call_args.args[0]
            self.assertEqual(cmd[cmd.index("--addr") + 1], "http://127.0.0.1:9000")
            self.assertIn("--no-inoapp", cmd)
            self.assertFalse({"--compile", "--run", "--download", "--save", "--project"} & set(cmd))
            self.assertTrue(adapter.last_receipt["read_only"])
            self.assertEqual(adapter.last_receipt["access_mode"], "openapi")
            adapter.collect(b)
            self.assertEqual(runner.call_count, 2)
            b.plc_filter["no_inoapp"] = False
            self.assertNotIn("--no-inoapp", adapter.build_command(b, self.work))
            with self.assertRaisesRegex(ValueError, "设备"):
                adapter.collect(replace(b, plc_cpu="OtherPLC"))
            b.plc_filter["ifa_addr"] = "https://example.invalid:8443"
            with self.assertRaisesRegex(ValueError, "地址"):
                adapter.collect(b)  # stale receipt still names the previous endpoint
            self.assertIn(b.plc_filter["ifa_addr"], runner.call_args.args[0])
            b.plc_filter["ifa_addr"] = "file:///not-an-endpoint"
            with self.assertRaisesRegex(ValueError, "HTTP"):
                adapter.collect(b)
            self.assertEqual(runner.call_count, 4)

    @unittest.skipUnless((SKILL / "scripts/plc_export_tags.py").is_file(), "需要只读汇川导出器")
    def test_live_cli_signature_no_dispatch(self):
        from tests.test_ifa_sources import synthetic_ifa_tool
        adapter = InovanceIfaAdapter(cache_root=self.work, ifa_tool=synthetic_ifa_tool(self, self.work))
        b = replace(self.binding, plc_filter={"ifa_mode": "openapi", "ifa_device_id": "PLC-1"})
        args = adapter.build_command(b, self.work)
        self.check_parser("plc_export_tags", "build_arg_parser", args[args.index("--driver"):])

    def test_export_error_missing_files_and_mid_export_change(self):
        compiled = self.work / "plc.inoapp"
        compiled.touch()
        b = replace(self.binding, plc_project_path=str(compiled))
        self.adapter.runner = Mock(return_value=subprocess.CompletedProcess([], 1, "", "error"))
        with self.assertRaisesRegex(RuntimeError, "exit=1"):
            self.adapter.collect(b)
        self.adapter.runner.return_value = subprocess.CompletedProcess([], 0, "", "")
        with self.assertRaisesRegex(ValueError, "缺少"):
            self.adapter.collect(b)
        def race(*args, **kw):
            compiled.write_bytes(b"another build")
            return self.fake_export(*args, **kw)
        self.adapter.runner = race
        with self.assertRaisesRegex(ValueError, "采集期间"):
            self.adapter.collect(b)
        self.assertEqual(self.adapter.last_receipt, {"ok": False, "complete": False})


    def test_missing_documentation_cannot_clear_old_comments_and_skips_block_diff(self):
        baseline = self.adapter.collect(self.binding, raw_root=MANIFEST)
        symbols = self.adapter.collect(self.binding, raw_root=XML, baseline_tags=baseline)
        self.assertEqual(symbols[1].comment, baseline[1].comment)
        data = json.loads(MANIFEST.read_bytes())
        data["summary"]["warnings"] = ["跳过 GVL 不可解析变量: test"]
        partial = self.work / "partial.json"
        partial.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(len(self.adapter.collect(self.binding, raw_root=partial)), len(baseline))
        self.assertFalse(self.adapter.last_receipt["complete"])
        self.assertEqual(self.adapter.last_receipt["warnings"], data["summary"]["warnings"])
        data["tags"].pop()
        data["summary"]["flat_tag_count"] -= 1
        partial.write_text(json.dumps(data), encoding="utf-8")
        tags = self.adapter.collect(self.binding, raw_root=partial, baseline_tags=baseline)
        self.assertEqual(tags[-1].canonical_key, baseline[-1].canonical_key)
        self.assertEqual(tags[-1].eligibility, "pending_validation")
        self.assertEqual(tags[-1].exclusion_reasons, ["incomplete_export"])


class WatchTests(Isolated):
    def setUp(self):
        super().setUp()
        self.solution = Path(self.binding.plc_project_path)
        self.compiled = self.work / "PLC/abc/plc.123.inoapp"
        self.compiled.parent.mkdir(parents=True)
        self.solution.touch()
        self.compiled.touch()

    def test_only_two_selected_stats_no_content_no_network(self):
        watcher = IfaProjectWatcher(self.solution, Mock(), targets=[self.solution, self.compiled])
        self.assertEqual(watcher.debounce_seconds, 2.0)
        self.assertIsNone(watcher.openapi_probe)
        with (patch("os.stat", wraps=os.stat) as stat, patch("builtins.open", side_effect=AssertionError),
              patch.object(Path, "open", side_effect=AssertionError),
              patch("os.scandir", side_effect=AssertionError),
              patch("socket.create_connection", side_effect=AssertionError)):
            targets, entries, revision = watcher._sample()
        self.assertEqual({call.args[0] for call in stat.call_args_list}, {self.solution, self.compiled})
        self.assertEqual(stat.call_count, 2)
        self.assertEqual(entries, tuple((t.stat().st_mtime_ns, t.stat().st_size) for t in targets))
        self.assertEqual(revision, 0)

    def test_bounded_discovery_replacement_and_nested_folders(self):
        nested = self.work / "Line A/控制器/应用"
        nested.mkdir(parents=True)
        extra = nested / "more.INOAPP"
        extra.touch()
        (self.compiled.parent / "other.log").touch()
        with patch("os.scandir", wraps=os.scandir) as listing:
            w = IfaProjectWatcher(self.solution, Mock(), discovery_interval=0)
            first = w._sample()
        self.assertEqual(set(w.targets), {self.solution, self.compiled, extra})
        self.assertEqual({c.args[0] for c in listing.call_args_list},
                         {self.work, self.compiled.parent.parent, self.compiled.parent, nested,
                          nested.parent, nested.parent.parent})
        replacement = self.compiled.rename(self.compiled.with_name("plc.new.inoapp"))
        self.assertNotEqual(w._sample(), first)
        self.assertEqual(set(w.targets), {self.solution, replacement, extra})
        self.assertEqual(set(IfaProjectWatcher(self.work, Mock()).targets), set(w.targets))
        self.assertEqual(IfaProjectWatcher(replacement, Mock()).targets, (replacement,))
        with self.assertRaisesRegex(OSError, "MCGS_IFA_SCAN_ENTRIES"):
            IfaProjectWatcher(self.work, Mock(), max_entries=1)
        with self.assertRaises(ValueError):
            IfaProjectWatcher(self.work, Mock(), targets=[self.project])

    def test_optional_revision_probe_and_outage(self):
        probe = Mock(side_effect=[{"a": 1, "b": 2}, {"b": 2, "a": 1}, TimeoutError(),
                                  TimeoutError(), None, {"b": 3, "a": 1}])
        errors = []
        w = IfaProjectWatcher(self.solution, Mock(), on_error=errors.append,
                              openapi_probe=probe, probe_interval=0)
        self.assertEqual([w._sample()[2] for _ in range(6)], [0, 0, 0, 0, 0, 1])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], TimeoutError)
        probe = Mock(return_value={"revision": 3})
        w = IfaProjectWatcher(self.solution, Mock(), openapi_probe=probe, probe_interval=60)
        w._sample()
        w._sample()
        probe.assert_called_once_with()

    def test_debounce_and_coalesced_single_rerun(self):
        calls, errors = [], []
        started, release, rerun = threading.Event(), threading.Event(), threading.Event()
        def callback():
            calls.append(time.monotonic())
            if len(calls) == 1:
                started.set()
                release.wait(3)
            else:
                rerun.set()
        w = IfaProjectWatcher(self.solution, callback, debounce_seconds=0.045,
                              poll_interval=0.005, on_error=errors.append)
        try:
            w.start()
            for n in range(3):
                self.solution.write_bytes(b"x" * (n + 1))
                time.sleep(0.008)
            self.assertTrue(started.wait(2))
            for n in range(4):
                self.compiled.write_bytes(b"y" * (n + 1))
                time.sleep(0.01)
            time.sleep(0.09)
            self.assertEqual(len(calls), 1)
            release.set()
            self.assertTrue(rerun.wait(2))
            time.sleep(0.1)
        finally:
            release.set()
            w.stop(wait=True)
        self.assertFalse(w.running)
        self.assertFalse(errors)
        self.assertEqual(len(calls), 2)


class BridgeCase(Isolated):
    def setUp(self):
        super().setUp()
        self.binding = replace(self.binding, hmi_mode="offline_mcs", hmi_device="设备0")
        self.tags = self.adapter.collect(self.binding, raw_root=MANIFEST)
        self.item, = build_plan([], self.tags[:1], [], binding=self.binding).items
        self.args = dict(xml_path=XML, expected_sha256=sha(self.project))
        self.leaf = dict(path=self.item.symbolic_path, kind=1, tcode=0, type_name="T_BOOL", rw_dir=2)
        self.bridge._worker = Mock(return_value=[self.leaf])

    def backup(self):
        return create_backup(self.project, self.work / "snapshots")


class PlanningAndOfflineTests(BridgeCase):
    def test_offline_requires_resolved_mode_and_released_project_before_worker(self):
        with self.assertRaisesRegex(ValueError, "offline_mcs"):
            self.bridge.execute_offline(replace(self.binding, hmi_mode="auto"), [self.item], **self.args)
        self.project.with_suffix(".ldb").touch()
        with self.assertRaisesRegex(ValueError, "占用"):
            self.bridge.execute_offline(self.binding, [self.item], **self.args)
        self.bridge._worker.assert_not_called()
        self.assertEqual(sha(self.project), self.args["expected_sha256"])

    def test_option_a_diff_locked_alias_and_reference_block(self):
        base, channels = [], []
        for n, t in enumerate(self.tags):
            alias = "启动按钮_固定" if not n else "别名" + str(n)
            base.append(replace(t, hmi_channel_path=t.symbolic_path, hmi_var_id=n,
                                hmi_var_name=alias, alias_locked=not n))
            channels.append(HmiChannelSnapshot(canonical_key=t.canonical_key, symbolic_path=t.symbolic_path,
                                               hmi_channel_path=t.symbolic_path, hmi_var_name=alias,
                                               hmi_var_id=n, access=t.access, comment=t.comment,
                                               references=["窗口1/按钮"] if n == 5 else []))
        def rename(t, name):
            path = t.symbolic_path.rsplit(".", 1)[0] + "." + name
            return replace(t, canonical_key="ifa::" + path, symbolic_path=path, content_hash="")
        edited = [replace(self.tags[0], comment="已核实", comment_available=True), rename(self.tags[1], "实测温度"),
                  replace(self.tags[2], canonical_type="UInt16", string_length=None, mcgs_kind=2),
                  replace(self.tags[3], external_visible=False),
                  replace(self.tags[4], external_writable=False, access="RO"), rename(self.tags[0], "停止")]
        plan = build_plan(base, edited, channels, binding=self.binding)
        by_action = {i.action.value: i for i in plan.items}
        self.assertEqual(len(plan.items), 7)
        self.assertEqual({a for a, i in by_action.items() if i.execution_tier == "auto_apply"},
                         {"ADD", "UPDATE_METADATA", "UPDATE_ACCESS", "RENAME_CANDIDATE",
                          "UPDATE_TYPE", "VISIBILITY_REVOKED"})
        self.assertEqual({a for a, i in by_action.items() if i.execution_tier == "require_confirm"},
                         {"DELETE"})
        meta = by_action["UPDATE_METADATA"]
        self.assertTrue(meta.alias_locked)
        self.assertEqual(meta.hmi_var_name, "启动按钮_固定")
        self.assertEqual(by_action["DELETE"].hmi_references, ["窗口1/按钮"])
        for action in ("DELETE", "VISIBILITY_REVOKED"):
            self.assertTrue(by_action[action].requires_reference_check)
            with self.assertRaisesRegex(ValueError, "禁止隐式"):
                self.bridge.execute_offline(self.binding, [by_action[action]], **self.args)
        self.assertEqual({i.execution_tier for i in build_plan(base, edited, channels, policy="option_b",
                                                              binding=self.binding).items},
                         {"require_confirm"})
        channels[0].hmi_var_name = "手工更改"
        changed, = build_plan(base[:1], edited[:1], channels[:1], binding=self.binding).items
        self.assertEqual((changed.action, changed.hmi_var_name), ("UPDATE_METADATA", "手工更改"))

    def test_offline_read_maps_direction_id_and_array_paths(self):
        rows = [dict(path="Application.G.数组[1][2]", name="温度", var_id=31, kind=2, tcode=9,
                     type_name="T_REAL", rw_dir=0, comment="实测值")]
        device = dict(window="7", name="设备0", full_path=["Bus", "设备0"], ui_path=DRIVER + ".ui", count=1)
        self.enterContext(patch("engine.adapters.hmi.driver_registry._worker",
                                return_value=dict(family="Stu", rows=[device])))
        receipt = dict(device_name="设备0", device_row="7", full_path=device["full_path"],
                       driver=DRIVER, table_count=12, source_sha256=sha(self.project),
                       channel_count=1, roundtrip_equal=True)
        self.bridge._worker.return_value = dict(rows=rows, receipt=receipt)
        ch, = self.bridge.read_offline(self.binding)
        self.assertEqual((ch.canonical_key, ch.hmi_var_id, ch.hmi_var_name, ch.canonical_type, ch.access),
                         ("ifa::Application.G.数组[1,2]", 31, "温度", "Float32", "RO"))
        self.assertIsNone(ch.references)
        for count in (2, 11, 18):
            self.bridge._worker.return_value = dict(rows=rows, receipt={**receipt, "table_count": count})
            self.assertEqual(self.bridge.read_offline(self.binding), [ch])
        for key, value in [("table_count", 1), ("driver", "Other"), ("source_sha256", "stale"),
                           ("device_name", "设备1"), ("roundtrip_equal", False)]:
            self.bridge._worker.return_value = dict(rows=rows, receipt={**receipt, key: value})
            with self.assertRaises(ValueError):
                self.bridge.read_offline(self.binding)

    def test_write_requires_independent_preimage_and_sidecar(self):
        def execute(backup):
            self.bridge.execute_offline(self.binding, [self.item], **self.args, backup=backup, dry_run=False)
        with self.assertRaises(ValueError):
            execute(None)
        sidecar = Path(str(self.project) + ".bak")
        sidecar.write_bytes(b"prior")
        snap = self.backup()
        sidecar.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            execute(snap)
        sidecar.write_bytes(b"prior")
        Path(snap["backup_path"]).write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            execute(snap)
        with self.assertRaises(ValueError):
            self.bridge.rollback(self.binding, snap, expected_sha256="stale")
        self.bridge._worker.assert_not_called()
        self.assertEqual(sha(self.project), self.args["expected_sha256"])

    def test_freetag_rechecks_add_name_before_offline_or_online_dispatch(self):
        for execute, mode in ((self.bridge.execute_offline, "offline_mcs"), (self.bridge.execute_online, "online_stu")):
            with self.assertRaisesRegex(ValueError, "变量名"):
                execute(replace(self.binding, hmi_mode=mode),
                        [replace(self.item, hmi_var_name="设备0_手动名")], **self.args)
        self.bridge._worker.assert_not_called()
        locked = replace(self.item, alias_locked=True, hmi_var_name="手工锁定",
                         new_tag=replace(self.item.new_tag, alias_locked=True, hmi_var_name="手工锁定"))
        _, specs, _ = self.bridge._stage(self.binding, [locked], self.work, **self.args, backup=None,
                                         dry_run=True, online=False)
        self.assertEqual(specs[0]["name"], "手工锁定")

    def test_reject_xml_mismatch_duplicate_alias_and_referenced_changes(self):
        for item in [replace(self.item, hmi_var_name="长" * 32),
                     replace(self.item, hmi_references=["窗口1"]),
                     replace(self.item, new_tag=replace(self.tags[0], access="WO")),
                     replace(self.item, new_tag=replace(self.tags[0], external_visible=False)),
                     replace(self.item, new_tag=replace(self.tags[0], canonical_type="UInt16"))]:
            with self.assertRaises(ValueError):
                self.bridge.execute_offline(self.binding, [item], **self.args)
        with self.assertRaisesRegex(ValueError, "重复"):
            self.bridge.execute_offline(self.binding, [self.item, self.item], **self.args)

    def test_missing_proof_and_wrong_readback_never_publish(self):
        proofs = dict.fromkeys(PROOFS, True)
        info = dict(proofs=proofs, preflight_passed=True, committed=True,
                    independent_readback=True, supported_archives_roundtrip=True)
        row = dict(self.leaf, var_id=1, name="wrong", comment="")
        self.bridge._offline = Mock(return_value=dict(receipt=info, rows=[row]))
        backup = self.backup()
        def attempt(reason):
            with self.assertRaisesRegex(ValueError, reason):
                self.bridge.execute_offline(self.binding, [self.item], **self.args, backup=backup, dry_run=False)
            self.assertEqual(sha(self.project), self.args["expected_sha256"])
        for key in PROOFS:
            proofs[key] = False
            attempt("四重证明")
            proofs[key] = True
        attempt("未正确回读")
        row["name"] = self.item.hmi_var_name
        info["independent_readback"] = False
        attempt("缺少独立回读")

    @unittest.skipUnless((SKILL / "scripts/native_tool.py").is_file(), "需要只读 FreeTag codec")
    def test_real_xml_parser_rejects_tcode_confusion(self):
        bridge = McgsStuFreeTagBridge(work_root=self.work)
        (self.work / "symbols.xml").write_bytes(XML.read_bytes().replace(b'typeclass="Real"', b'typeclass="Int"'))
        with self.assertRaisesRegex(RuntimeError, "类型码"):
            bridge._worker(self.work, inspect_xml=True)

    def test_out_of_scope_native_change_is_rejected(self):
        from engine.adapters.hmi.mcgs_stu_freetag import _verify_delta
        status = dict(preflight_passed=True, committed=True, all_unlisted_fields_unchanged=True,
                      all_original_rows_preserved=True, all_written_values_reread_equal=True,
                      input_sha256="old", output_sha256="new")
        audit = dict(input_sha256="new", supported_archives_roundtrip=True, unsupported=[], object_count=3,
                     freetag_devices_checked=[dict(row_key=1, channel_count=2, roundtrip_equal=True)])
        delta = dict(left_sha256="old", right_sha256="new", count=1,
                     changes=[dict(action="field_changed", table="System", key="ObjData",
                                   field="lbContext", before="a", after="b")])
        args = ((status, audit, delta), {("System", "ObjData", "lbContext"): ("a", "b")},
                "old", "new", "1", dict(variable_count=3, channel_count=2))
        _verify_delta(*args)
        delta["changes"][0]["table"] = "WndUser"
        with self.assertRaisesRegex(ValueError, "全表"):
            _verify_delta(*args)


class OnlineContractTests(BridgeCase):
    """No IPC. Only a mock can dispatch in these tests, including all negative paths."""
    def setUp(self):
        super().setUp()
        self.binding = replace(self.binding, hmi_mode="online_stu")
        self.conn = self.work / "connection.json"
        self.conn.write_bytes(b"{}")
        self.binding.hmi_options["connection"] = str(self.conn)
        self.calls, self.rows, self.records = [], [], []
        self.fault = ""
        self.bridge.runner = self.reply
        self.identity = dict(ok=True, engine_family="McgsStu", process_id=1, thread_id=2, creation_filetime=3,
                             project_path=str(self.project), application_project_path=str(self.project),
                             engine_sha256="a" * 64, engineering_delivery_scope_sha256="b" * 64)

    def populate(self):
        self.rows = [dict(tag_name=self.item.symbolic_path, var_name=self.item.hmi_var_name, var_type=1,
                          data_type=0, vector_index=0, ch_index=0, rw_dir=2)]
        self.records = [dict(index=0, name=self.item.hmi_var_name, native_id=7, native_type=1, comment="")]

    def reply(self, argv, *, cwd):
        op = argv[argv.index("--op") + 1] if "--op" in argv else "sync"
        self.calls.append(op)
        identity = dict(self.identity, op=op)
        if op == "device-catalog":
            if self.fault == "connection":
                self.conn.write_bytes(b"changed")
            if self.fault == "wrong_project":
                identity["project_path"] = "wrong.MCS"
            driver = DRIVER if self.fault != "wrong_driver" else "Other"
            dev = dict(name=self.binding.hmi_device, is_tag_device=True, ui_path=driver + ".ui",
                       channels=self.rows, channel_count=len(self.rows))
            return dict(identity, devices=[dev], device_count=1, total_device_count=1,
                        read_only=True, write_attempted=False)
        if op == "data-catalog":
            if self.fault == "switched":
                identity["process_id"] += 1
            return dict(identity, data_count=len(self.records), data_module_dirty=0, offset=0,
                        next_offset=None, records=self.records, read_only=True, write_attempted=False)
        if op == "sync":
            if self.fault == "disconnected":
                raise TimeoutError("lost reply")
            self.assertIn("--no-save", argv)
            self.assertNotIn("--no-compile", argv)
            self.assertNotIn("--driver", argv)
            specs = json.loads((cwd / "tags.json").read_bytes())
            self.assertEqual(specs, [dict(tag=self.item.symbolic_path, var_name=self.item.hmi_var_name,
                                         native_type=1, comment=self.item.new_tag.comment)])
            self.assertEqual(sha(cwd / "symbols.xml"), sha(XML))
            self.populate()
            if self.fault == "lost_binding":
                self.rows[0]["var_name"] = "丢失"
            imp = dict(identity, op="device-freetag-import", status="imported_unsaved", operation_phase="complete",
                       device_name=self.binding.hmi_device, ui_path=DRIVER + ".ui", write_attempted=True,
                       read_only=False, automatic_retry=False, xml_loaded_and_parsed=True, tag_tree_updated=True,
                       project_saved=self.fault == "early_save", device_module_saved=False, data_module_saved=False,
                       requested_tag_count=1, added_or_updated_channel_request_count=1, created_variable_count=1,
                       skipped_existing_channel_count=0, channels_before_count=0, channels_after_add_count=1,
                       channels_after_count=1, bound_channels_after_count=1, total_data_count=1)
            check = dict(ok=True, native_compile_verified=True, errors=int(self.fault == "compile"))
            full = {**self.identity, "op": "compile", **check}
            if self.fault == "raw_compile":
                full["errors"] = 5
            if self.fault in ("prior_issue", "different_issue"):
                check.update(native_compile_verified=False, errors=1)
                full.update(check, native_compile_executed=True, compile_valid=0, compile_result=1,
                            diagnostics=[dict(line=9, severity="错误"), dict(line=1, severity="警告")])
            (cwd / "05_compile.json").write_text(json.dumps(full), "utf-8")
            verify = dict(readback_ok=True, channels_before=0, channels_after=1, bound_channels_after=1,
                          total_variables_after=1, missing_requested_tags=[], unbound_requested_tags=[],
                          missing_bound_variables=[], broken_old_bindings=[])
            stages = dict(capabilities=dict(ok=True), device_freetag_import=imp, compile=check, readback_verify=verify)
            if self.fault in ("prior_issue", "different_issue"):
                stages["compile_before"] = dict(full, diagnostics=[dict(
                    line=9 if self.fault == "prior_issue" else 4, severity="错误")])
                stages["compile_delta"] = dict(errors_before=1, errors_after=1, new_errors=0)
            return dict(ok=True, device=self.binding.hmi_device, errors=[], project=str(self.project), stages=stages)
        self.assertEqual(op, "project-save")
        options = json.loads(argv[argv.index("--options-json") + 1])
        self.assertEqual(options, {"save_device": True, "save_data": getattr(self, "expect_save_data", True)})
        self.assertTrue((cwd / "save_request.json").is_file())
        if self.fault == "save":
            return dict(identity, ok=False, native_outcome_unknown=True)
        if self.fault != "no_disk_change":
            self.project.write_bytes(b"mock-saved")
        if self.fault == "drift":
            self.records[0]["comment"] = "changed"
        return dict(identity, status="project_saved", project_saved=True, device_module_saved=True,
                    data_module_saved=True, device_dirty_after=False, data_dirty_after=False, root_dirty_after=False)

    def commit(self):
        return self.bridge.execute_online(self.binding, [self.item], **self.args, dry_run=False, backup=self.backup())

    @unittest.skipUnless((SKILL / "scripts/sync_plc_to_hmi_online.py").is_file(), "需要只读在线 CLI 解析器")
    def test_real_cli_argument_validation_without_dispatch(self):
        from engine.adapters.hmi.stu_python import direct_argv
        for op in ("sync", "device-catalog", "data-catalog", "project-save"):
            argv = self.bridge.build_online_command(self.binding, self.work, op=op)
            self.assertNotIn("siemens-s7plus", argv)
            self.assertNotIn("--activate-candidate", argv)
            hot = direct_argv(*argv[argv.index("-File") + 1:])
            self.assertEqual(hot[7:], argv[argv.index("sync-plc-online"):])
            self.check_parser("sync_plc_to_hmi_online", "build_parser", hot[8:])
        with self.assertRaises(ValueError):
            direct_argv(SKILL / "run.ps1", "sync-plc-online", "call", "--op", "project-close-clean")
        self.assertFalse(self.calls)

    def test_warm_worker_repairs_missing_import_comment_once_after_saved_identity(self):
        from engine.adapters.hmi import mcgs_stu_freetag, stu_comments
        from engine.adapters.hmi.stu_python import SESSION_KEYS
        self.item.new_tag = replace(self.item.new_tag, comment='PLC "设定值"\r\nMPa',
                                    comment_available=True, content_hash="")
        self.bridge.runner = mcgs_stu_freetag._run

        def warm(argv, *, cwd, env, timeout):
            self.assertEqual(argv[7], "sync-plc-online")
            self.assertIn(argv[8], ("sync", "call"))
            self.assertNotIn("PLCMCGSSYNC_STU_REVIEW", env)
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.reply(argv, cwd=cwd)), "")

        def edit(bridge, before, edits, offline, work, current_sha, backup, ro):
            self.assertEqual(self.calls[-3:], ["project-save", "device-catalog", "data-catalog"])
            self.assertEqual(bridge._session, tuple(self.identity[k] for k in SESSION_KEYS))
            (tag, requested), = edits
            self.assertEqual((tag.hmi_var_id, tag.comment, requested), (7, "", 'PLC "设定值"\nMPa'))
            self.assertEqual(current_sha, sha(self.project))
            self.project.write_bytes(b"mock-saved-with-note")
            return sha(self.project)

        with (patch("engine.adapters.hmi.stu_daemon.read_stu_data", return_value=[self.leaf]) as read,
              patch("engine.adapters.hmi.stu_daemon.run_stu", side_effect=warm) as worker,
              patch.object(stu_comments._Notes, "from_binding", return_value=Mock()),
              patch.object(stu_comments, "_preimage", return_value=Mock()),
              patch.object(stu_comments, "_edit", side_effect=edit) as repair):
            result = self.commit()
        read.assert_called_once()
        self.assertEqual(read.call_args.args[-1], "freetag_xml")
        self.assertEqual(worker.call_count, 8)
        repair.assert_called_once()
        self.assertEqual(result.receipt["project_sha256"], sha(self.project))
        self.assertEqual(result.receipt["comment_edits"], 1)
        self.assertFalse(result.receipt["project_closed"] or result.receipt["project_reopened"])
        self.assertEqual(result.upserts[0].comment, 'PLC "设定值"\nMPa')

    def test_unverified_comment_repair_rejects_commit_without_replay(self):
        self.item.new_tag = replace(self.item.new_tag, comment="需补写", comment_available=True, content_hash="")
        with (patch("engine.adapters.hmi.stu_comments.repair_import", side_effect=lambda *args: args[2]),
              self.assertRaisesRegex(RuntimeError, "最终回读")):
            self.commit()
        self.assertFalse(self.bridge.last_receipt["committed"])
        with self.assertRaisesRegex(ValueError, "禁止重放"):
            self.commit()
        self.assertEqual(self.calls.count("sync"), 1)

    def test_preview_is_read_only_and_conflict_blocks_import(self):
        result = self.bridge.execute_online(self.binding, [self.item], **self.args)
        self.assertFalse(result.receipt["committed"])
        self.assertFalse(result.upserts)
        self.assertEqual(self.calls, ["device-catalog", "data-catalog"])
        self.populate()
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.commit()
        self.assertNotIn("sync", self.calls)

    def test_open_catalog_maps_names_and_never_guesses_time_or_string_capacity(self):
        self.populate()
        ch, = self.bridge.read_online(self.binding, xml_path=XML)
        self.assertEqual((ch.canonical_key, ch.hmi_var_id, ch.hmi_var_name, ch.canonical_type),
                         (self.item.canonical_key, 7, self.item.hmi_var_name, "Bool"))
        for tc, kind, typ in [(6, 2, ""), (11, 3, "String")]:
            self.rows[0].update(var_type=kind, data_type=tc)
            self.records[0]["native_type"] = kind
            ch, = self.bridge.read_online(self.binding)
            self.assertEqual((ch.canonical_type, ch.string_length), (typ, None))

    def test_process_project_device_and_connection_are_pinned(self):
        for fault in ("wrong_project", "switched", "wrong_driver", "connection"):
            with self.subTest(fault=fault), self.assertRaises((ValueError, RuntimeError)):
                self.fault = fault
                self.bridge.read_online(self.binding)
        self.assertNotIn("sync", self.calls)
        self.fault = ""
        self.identity.pop("engine_sha256")
        with self.assertRaisesRegex(ValueError, "身份回执"):
            self.bridge.read_online(self.binding)

    def test_import_compile_save_full_readback(self):
        result = self.commit()
        read = ["device-catalog", "data-catalog"]
        self.assertEqual(self.calls, read + ["sync"] + read + ["project-save"] + read)
        self.assertTrue(result.receipt["committed"])
        self.assertTrue(result.receipt["native_compile_verified"])
        self.assertTrue(result.receipt["catalog_readback"])
        self.assertFalse(result.receipt["independent_readback"])
        self.assertEqual(result.receipt["errors"], 0)
        self.assertEqual(result.receipt["project_sha256"], sha(self.project))
        self.assertEqual(result.upserts[0].hmi_var_id, 7)
        self.assertEqual(result.accepted_ids, {self.item.item_id})

    def test_existing_errors_can_be_preserved_without_claiming_clean_compile(self):
        self.fault = "prior_issue"
        receipt = self.commit().receipt
        self.assertEqual((receipt["errors"], receipt["new_errors"]), (1, 0))
        self.assertFalse(receipt["native_compile_verified"])
        self.assertIn("project-save", self.calls)

    def test_compile_or_import_failure_never_saves_or_replays(self):
        for fault in ("compile", "raw_compile", "different_issue", "early_save", "lost_binding", "disconnected"):
            with self.subTest(fault=fault):
                self.fault = fault
                self.rows, self.records, self.calls = [], [], []
                self.bridge = McgsStuFreeTagBridge(work_root=self.work, runner=self.reply)
                self.bridge._worker = Mock(return_value=[self.leaf])
                with self.assertRaisesRegex(RuntimeError, "禁止重放"):
                    self.commit()
                self.assertTrue(self.bridge.last_receipt["outcome_unknown"])
                with self.assertRaisesRegex(ValueError, "禁止重放"):
                    self.commit()
                self.assertEqual(self.calls.count("sync"), 1)
                self.assertNotIn("project-save", self.calls)
                self.assertEqual(sha(self.project), self.args["expected_sha256"])

    def test_uncertain_save_retains_request_id_and_receipt(self):
        self.fault = "save"
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            self.commit()
        root = Path(self.bridge.last_receipt["evidence_dir"])
        self.assertTrue(json.loads((root / "save_request.json").read_bytes())["request_id"])
        self.assertTrue(json.loads((root / "save.json").read_bytes())["native_outcome_unknown"])
        self.assertFalse(self.bridge.last_receipt["automatic_retry"])

    def test_catalogue_changed_after_save_blocks_ledger(self):
        self.fault = "drift"
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            self.commit()
        self.assertTrue(self.bridge.last_receipt["outcome_unknown"])

    def test_save_claim_without_file_change_blocks_ledger(self):
        self.fault = "no_disk_change"
        with self.assertRaisesRegex(RuntimeError, "落盘"):
            self.commit()
        self.assertTrue(self.bridge.last_receipt["outcome_unknown"])


if __name__ == "__main__":
    unittest.main()
