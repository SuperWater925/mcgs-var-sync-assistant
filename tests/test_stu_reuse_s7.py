"""Replay the signed S7Plus CLI with already-renamed, unbound ObjData rows."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

from engine.adapters.hmi import mcgs_stu_bridge as s7, stu_python
from engine.adapters.hmi.stu_delete_capability import ENGINE_SHA256
from engine.core.rollback import create_backup
from engine.ir.models import CanonicalTagIR, DiffItem, HmiChannelSnapshot
from tests import test_stu_sync_receipts as fixture


class S7Reuse(unittest.TestCase):
    def setUp(self):
        f = self.f = fixture.StuSyncReceiptTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.case = ""
        self.items = []
        for row, symbol in zip(f.tags, ("数据块_1.dddd", "数据块_1.cccc"), strict=True):
            row.update(tag="PLC.Blocks." + symbol, var_name="设备0_PLC_Blocks_" + symbol.replace(".", "_"))
            plc = CanonicalTagIR(canonical_key="tia::" + symbol, symbolic_path=symbol,
                                 container_kind="global_db", canonical_type="Int16", mcgs_kind=2, access="RW",
                                 external_accessible=True, external_writable=True)
            self.items.append(DiffItem(canonical_key=plc.canonical_key, symbolic_path=symbol, new_tag=plc,
                                       hmi_var_name=row["var_name"], native_channel_path=row["tag"]))
        first, second = [row["var_name"] for row in f.tags]
        self.between = "设备0_PLC_Blocks_数据块_1_bbbb"
        self.reuse = {first: (12, 4, 2), second: (14, 6, 2)}
        self.corrupt = ""
        native, catalog, selection = f._native, f._catalog, f._selection

        def native_v2(op, *args, **kw):
            result = native(op, *args, **kw)
            result["engine_sha256"] = ENGINE_SHA256
            if op == "project-save":
                result.update(data_module_saved=len(self.reuse) < 2,
                              ids_reindexed=False, channel_obj_ids_verified=True)
            return result

        def catalogs(op, request, *, after=False, **kw):
            result = catalog(op, request, after=after, **kw)
            if op == "data-catalog":
                records = result["records"][:4]
                for name in (first, self.between, second):
                    if name in self.reuse or name == self.between or after:
                        records.append(dict(index=len(records), native_id=len(records) + 8, name=name,
                                            native_type=2, comment="", unit="", initial_text="0"))
                if after and self.corrupt == "order":
                    records[4], records[5] = records[5], records[4]
                    records[4]["index"], records[5]["index"] = 4, 5
                result.update(records=records, data_count=len(records))
            return result

        def select(importing):
            result = selection(importing)
            count = 2 - len(self.reuse)
            result.update(planned_variables_created=count, variables_created=count if importing else 0)
            for ch in result["channels"]:
                ch["create_variable"] = ch["var_name"] not in self.reuse
            if self.corrupt == "create" and not importing:
                result["channels"][0]["create_variable"] = True
            if self.corrupt == "count" and importing:
                result["variables_created"] = 2
            return result

        f._native, f._catalog, f._selection = native_v2, catalogs, select
        self.bridge = s7.StuBridge.from_binding(f.binding, work_dir=f.root)
        self.enterContext(patch.object(s7.StuBridge, "from_binding", return_value=self.bridge))
        self.enterContext(patch.object(s7, "_verify_stu_project"))
        self.enterContext(patch.object(s7, "_manifest",
                               return_value={"provenance": {"aglink_cache_sha256": f.digest}}))
        self.enterContext(patch("engine.adapters.hmi.s7_cache.match_catalog",
                               return_value={i.native_channel_path: i.symbolic_path for i in self.items}))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("cold process")))
        self.worker = self.enterContext(patch("engine.adapters.hmi.stu_daemon._get")).return_value
        self.worker.exchange.side_effect = self.exchange
        self.backup = create_backup(f.project, f.root / "backups")

    def exchange(self, op, timeout, *, cwd, args, env):
        self.assertEqual(op, "run")
        argv = stu_python.direct_argv(self.bridge.SCRIPT, *args)
        reply = self.f._signed_command(argv, cwd=Path(cwd), env=env)
        if "sync-plc-online" in args and not self.f.dry:
            self.f.project.write_bytes(b"isolated commit")
        return dict(returncode=reply.returncode, stdout=reply.stdout, stderr=reply.stderr)

    def submit(self, dry=False, *, reuse=None):
        f = self.f
        f.dry = dry
        return s7.execute_real(f.binding, self.items, dry_run=dry, raw_root=f.root, backup=self.backup,
                               expected_sha256=self.backup["source_sha256"],
                               reuse=self.reuse if reuse is None else reuse)

    def test_unbound_objects_only_device_save_and_positions_unchanged(self):
        self.assertTrue(self.submit(dry=True).receipt["preflight_passed"])
        result = self.submit()
        self.assertEqual([u.hmi_var_id for u in result.upserts], [12, 14])
        self.assertEqual(result.receipt["reused_variable_count"], 2)
        self.assertEqual(result.receipt["created_variable_count"], 0)
        self.assertTrue(result.receipt["channel_obj_ids_verified"])
        self.assertFalse(result.receipt["project_closed"] or result.receipt["project_reopened"])
        after = self.bridge._verified_catalogs[True][1]["records"]
        self.assertEqual([r["name"] for r in after[4:6]], [self.items[0].hmi_var_name, self.between])
        self.assertEqual(self.worker.exchange.call_count, 6)

    def test_mixed_add_and_reuse_keeps_distinct_counts(self):
        self.reuse.pop(self.items[1].hmi_var_name)
        result = self.submit()
        self.assertEqual(result.receipt["created_variable_count"], 1)
        self.assertEqual(result.receipt["reused_variable_count"], 1)
        self.assertEqual(result.receipt["added_channel_count"], 2)
        self.assertEqual(self.f.review["reuse"], {self.items[0].hmi_var_name: [12, 4, 2]})

    def test_nonapproved_overlap_and_stale_identity_fail_before_import(self):
        first = self.items[0].hmi_var_name
        for ident in (None, (13, 4, 2), (12, 5, 2), (12, 4, 1), (12, 4.0, 2)):
            with self.subTest(ident=ident), self.assertRaises((ValueError, RuntimeError)):
                self.submit(reuse={} if not ident else {**self.reuse, first: ident})
        for call in self.worker.exchange.call_args_list:
            self.assertNotIn("sync-plc-online", call.kwargs["args"])

    def test_worker_rechecks_exact_identity_and_other_device_bindings(self):
        self.submit()
        f = self.f
        f.project.write_bytes(b"opaque test image")
        for scenario in ("row", "foreign", "create", "ordinal", "case"):
            review, stages = deepcopy((f.review, f.preflight))
            records = stages[2]["records"]
            if scenario == "row":
                records[4]["native_id"] = 42
            elif scenario == "foreign":
                stages[1]["devices"].append(dict(name="其他", channels=[dict(var_name=records[4]["name"])]))
                stages[1].update(device_count=2, total_device_count=2)
            elif scenario == "ordinal":
                records[4]["index"] = 5
            elif scenario == "case":
                records[4]["name"] = records[4]["name"].upper()
            else:
                stages[3]["channels"][0]["create_variable"] = True
            review.update(records=stu_python.digest(records), devices=stu_python.digest(stages[1]["devices"]))
            with self.subTest(scenario=scenario), self.assertRaises(RuntimeError):
                stu_python._pre_write(review, stages, f.project)

    def test_reuse_cannot_create_a_new_row(self):
        self.corrupt = "create"
        with self.assertRaisesRegex(RuntimeError, "审批"):
            self.submit()
        self.assertEqual(self.f.project.read_bytes(), b"opaque test image")

    def test_report_disagreement_forbids_replay(self):
        self.corrupt = "count"
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            self.submit()

    def test_position_drift_after_save_is_not_accepted(self):
        self.corrupt = "order"
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            self.submit()

    def test_swaps_require_both_exact_old_bindings_in_preflight(self):
        before = [HmiChannelSnapshot(canonical_key="tia::" + n, hmi_channel_path="PLC.Blocks." + n,
                  hmi_var_name=n, hmi_var_id=i, mcgs_kind=2, rw_dir=2) for n, i in (("a", 12), ("b", 13))]
        edges = [(c.hmi_channel_path, c.hmi_var_name, c.hmi_var_id, c.mcgs_kind, c.rw_dir) for c in before]
        selected = [("tia::b", "PLC.Blocks.b", "b"), ("tia::a", "PLC.Blocks.a", "a")]
        self.assertEqual(s7._projected_adds(before, {"a", "b"}, edges, selected), set(edges))
        with self.assertRaisesRegex(ValueError, "冲突"):
            s7._projected_adds(before, {"a", "b"}, edges[:1], selected)
