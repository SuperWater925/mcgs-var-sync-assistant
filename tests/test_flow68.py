"""§6.8 integration. Never contact a PLC or an editor from these tests."""
from dataclasses import replace
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from engine.adapters.hmi import stu_inventory
from engine.adapters.hmi.mcgs_stu_bridge import _sha
from engine.adapters.hmi.mcgs_stu_cleanup import McgsStuCleanupBridge
from engine.core.orchestrator import Orchestrator
from engine.core.registry_db import RegistryDB
from engine.core.unified import _observed, plan_inventory
from engine.ir.models import BindingConfig, CanonicalTagIR
from engine.server import dispatch
from tests.stu_samples import four_point_sample
from tests.external_samples import native_enabled, sample


class AdoptionTests(unittest.TestCase):
    def test_self_link_requires_exact_bound_identity_and_never_hides_business_use(self):
        source, target = "MCGS.设备窗口.设备0", "MCGS.数据对象.温度"
        response = dict(before_reference=dict(target_linker=target, status=1, first_reference_linker=source),
                        registered_incoming_edges=[dict(source=source, target=target)])
        edges = stu_inventory.business_edges
        self.assertFalse(edges(response, "设备0", "温度", verified_binding=True))
        for dev, alias, verified in (("设备0", "温度", False), ("设备0", "旧名", True), ("设备1", "温度", True)):
            self.assertEqual(edges(response, dev, alias, verified_binding=verified), (source,))
        response["registered_incoming_edges"].append(dict(source="画面1", target=target))
        self.assertIn("画面1", edges(response, "设备0", "温度", verified_binding=True))

    def test_http_adopt_and_auto_refresh_native_reimport(self):
        from tests.fake_hmi import install_fakes
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = RegistryDB(root / "db.sqlite")
            self.addCleanup(db.close)
            engine = install_fakes(Orchestrator(db))
            self.addCleanup(engine.close)
            b = engine.save_binding(BindingConfig(hmi_device="设备0",
                name="复用绑定", plc_cpu="PLC_1", plc_project_path=str(root / "test.ap21"),
                hmi_project_path=str(root / "test.mcs")))
            bid = b.binding_id
            fixture = Path(__file__).parent / "fixtures"
            def scan(auto):
                return engine.scan(bid, raw_root=fixture, auto_execute_safe=auto)
            try:
                scan(True)
                path = "/api/bindings/" + bid + "/adopt-baseline"
                for auto in (False, True):
                    channels = engine.hmi.snapshot(b)
                    channels[0].hmi_var_id += 100
                    channels[0].hmi_var_name += "_重新导入"
                    engine.hmi.store(b, channels)
                    changed = scan(auto)
                    self.assertEqual(changed["plan"]["items"], [])
                    self.assertEqual(changed["adoptable_count"], 1)
                    if not auto:
                        result = dispatch(engine, "POST", path, {"run_id": changed["run_id"]})
                        self.assertEqual(result["adopted_count"], 1)
                    tag, = [t for t in db.list_mappings(bid) if t.canonical_key == channels[0].canonical_key]
                    self.assertEqual((tag.hmi_var_id, tag.hmi_var_name),
                                     (channels[0].hmi_var_id, channels[0].hmi_var_name))
                    self.assertEqual(scan(False)["adoptable_count"], 0)
                self.assertEqual(len(db.list_backups(bid)), 1)
            finally:
                self.doCleanups()


@unittest.skipUnless(native_enabled(), "启用真实 Stu 副本事务")
class IsolatedFlow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = RegistryDB(self.root / "db.sqlite")
        self.addCleanup(self.db.close)
        self.engine = Orchestrator(self.db)
        self.addCleanup(self.engine.close)
        self.reader = McgsStuCleanupBridge(work_root=self.root / "stage")

    def _setup_copy(self, source):
        self.before = _sha(source)
        self.addCleanup(lambda: self.assertEqual(_sha(source), self.before))
        self.target = self.root / "隔离副本.MCS"
        self.side = Path(str(self.target) + ".bak")
        shutil.copyfile(source, self.target)
        shutil.copyfile(self.target, self.side)
        b = self.engine.save_binding(BindingConfig(hmi_device="设备0", name="副本", hmi_mode="offline_mcs", plc_cpu="G2_PLC_1",
            hmi_project_path=str(self.target), plc_project_path=str(self.root / "fixture.ap21")))
        # Replay canonical PLC snapshots. Deletion does not consume a new
        # symbol tree. The live driver, archive, reference scan and ACE
        # transaction all run against the disposable target.
        self.bid = b.binding_id
        plc = self.engine._plc(b)
        plc.last_receipt = dict(resolved_cpu=b.plc_cpu, raw_root=str(self.root))
        self.collect = self.enterContext(patch.object(plc, "collect"))
        self.enterContext(patch.object(self.engine, "_prepare_source", return_value=b))
        return b

    @unittest.skipUnless(sample("STU_PROJECT").is_file(), "需要 PLCMCGSSYNC_TEST_STU_PROJECT")
    def test_static4_auto_delete_readback_rescan_and_both_hashes(self):
        b = self._setup_copy(four_point_sample())
        inv = self.reader.read_offline(b)
        victim, = [c for c in inv.channels if c.hmi_channel_path.endswith(".Static_4")]
        before = [_observed(b, c) for c in inv.channels]
        self.db.save_mappings(self.bid, before)
        self.collect.return_value = [t for t in before if t.hmi_var_id != victim.hmi_var_id]
        online = replace(b, hmi_mode="online_stu")
        def catalog(binding, *, records, **kw):
            records.extend(dict(name=v.var_name, native_id=v.var_id, native_type=v.mcgs_kind, comment=v.comment)
                           for v in inv.variables)
            return [replace(c, access="", canonical_type="") for c in inv.channels]
        with patch.object(stu_inventory.mcgs_stu_bridge, "read_online", side_effect=catalog), \
             patch.object(stu_inventory.StuBridge, "from_binding") as bridge:
            # Native online scalar classes lack the PLC type. A reimported
            # identity needs the saved type before adoption is allowed.
            stale = [replace(before[0], hmi_var_id=9876), *before[1:]]
            for hits in ([], [{"source": "策略/温控"}]):
                bridge.return_value.references.return_value = dict(registered_incoming_edges=hits)
                snapshot = stu_inventory.snapshot_full(online, None, self.collect.return_value,
                                                       self.before, self.root, baseline=stale)
                plan, adopted = plan_inventory(online, "test", stale, self.collect.return_value, *snapshot)
                self.assertEqual(adopted[0].hmi_var_id, before[0].hmi_var_id)
                change, = plan.items
                self.assertEqual(change.execution_tier, "require_confirm" if hits else "auto_apply")
                self.assertEqual(change.hmi_references, [h["source"] for h in hits])
            with patch.object(stu_inventory, "McgsStuCleanupBridge") as cold:
                stu_inventory.snapshot_full(online, None, [*before, CanonicalTagIR(canonical_key="tia::新增")],
                                            self.before, self.root, baseline=before)
                cold.assert_not_called()
        with self.subTest("静态删除"):
            scan = self.engine.scan(self.bid, trigger="watch", raw_root=self.root, auto_execute_safe=True)
            item, = scan["plan"]["items"]
            self.assertEqual((item["action"], item["execution_tier"], item["hmi_references"]),
                             ("DELETE", "auto_apply", []))
            executed = scan["auto_applied_result"]
            proof = executed["receipt"]
            self.assertEqual((proof["table_count"], proof["dangling_channel_count"]), (12, 0))
            self.assertTrue(proof["independent_readback"] and proof["zero_dangling_channels"])
            self.assertEqual(proof["removed_var_ids"], [victim.hmi_var_id])
            after = self.reader.read_offline(b)
            self.assertEqual(after.variables, [v for v in inv.variables if v.var_id != victim.hmi_var_id])
            self.assertEqual(after.channels, [c for c in inv.channels if c != victim])
            self.assertEqual(self.engine.scan(self.bid)["plan"]["items"], [])
            self.assertEqual(len(self.db.list_backups(self.bid)), 1)
            self.engine.rollback(self.bid, executed["backup_id"])
            self.assertEqual((_sha(self.target), _sha(self.side)), (self.before, self.before))
            self.assertEqual(self.db.list_mappings(self.bid), before)

    @unittest.skipUnless(sample("R8_PROJECT").is_file() and os.getenv("PLCMCGSSYNC_TEST_R8_REFERENCED"),
                         "需要 R8_PROJECT 和 R8_REFERENCED 样本配置")
    def test_real_referenced_local_with_former_binding_requires_specific_selection(self):
        from tests.test_reconciler_and_cleanup import S7_SOURCE
        b = self._setup_copy(S7_SOURCE)
        alias = os.environ["PLCMCGSSYNC_TEST_R8_REFERENCED"]
        inv = self.reader.read_offline(b, reference_names=[alias])
        var, = [v for v in inv.variables if v.var_name == alias]
        self.assertFalse(var.bound_channels)
        self.assertTrue(inv.reference_map[alias]["external_references"])
        # R8 has a local consumer. Simulate only its former PLC membership.
        # Do not auto-select unrelated locals in this single-point scenario.
        old = CanonicalTagIR(canonical_key="tia::Old", symbolic_path="Old", mcgs_kind=var.mcgs_kind,
                             hmi_channel_path="PLC.Blocks.DB.Old", hmi_var_id=var.var_id, hmi_var_name=alias)
        self.db.save_mappings(self.bid, [old])
        self.collect.return_value = []
        with patch.object(self.engine, "_snapshot", return_value=([], [var], inv.reference_map)):
            out = self.engine.scan(self.bid, auto_execute_safe=True)
        item, = out["plan"]["items"]
        self.assertIsNone(out["auto_applied_result"])
        self.assertEqual(item["execution_tier"], "require_confirm")
        self.assertTrue(item["hmi_references"])
        self.assertEqual(_sha(self.target), self.before)
        request = dict(run_id=out["run_id"], item_ids=[item["item_id"]])
        with self.assertRaisesRegex(ValueError, "禁止自动"):
            self.engine.apply(self.bid, automatic=True, **request)
        result = dispatch(self.engine, "POST", f"/api/bindings/{self.bid}/apply", request)
        self.assertEqual(result["applied_count"], 1)
        self.assertEqual(result["receipt"]["removed_var_ids"], [var.var_id])
        self.assertIn(7602, result["receipt"]["updated_group_ids"])
        self.assertTrue(result["receipt"]["zero_dangling_channels"])
        self.engine.rollback(self.bid, result["backup_id"])
        self.assertEqual((_sha(self.target), _sha(self.side)), (self.before, self.before))
