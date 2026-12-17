from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from engine.adapters.hmi.mcgs_pro import McgsProAdapter
from engine.adapters.hmi.mcgs_stu import McgsStuAdapter, StuBridge
from engine.core.orchestrator import Orchestrator
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem
from tests.fake_hmi import install_fakes

HERE = Path(__file__).parent


class HooksTests(unittest.TestCase):
    def test_native_paths_are_real_and_do_not_attach_or_create_private_catalogues(self):
        with TemporaryDirectory(dir=HERE) as work:
            root = Path(work)
            for kind, adapter, suffix in (("mcgs_stu", McgsStuAdapter(root), ".MCS"),
                                          ("mcgs_pro", McgsProAdapter(root), ".MCP")):
                project = (root / ("test" + suffix)).resolve()
                binding = BindingConfig(hmi_device="设备0", hmi_platform=kind, hmi_project_path=str(project))
                self.assertEqual(binding.hmi_mode, "auto")
                self.assertFalse(hasattr(adapter, "store") or hasattr(adapter, "persist"))
                with patch("engine.adapters.hmi.auto_route.resolve_route", side_effect=AssertionError("attach")):
                    with self.assertRaises(FileNotFoundError):
                        adapter.path(binding)
                    project.write_bytes(b"native target")
                    self.assertEqual(adapter.path(binding), project)
                    self.assertEqual(len(adapter.fingerprint(binding)), 64)
                    read_only = replace(binding, plc_platform="tabular_plc")
                    self.assertFalse(adapter.capabilities_for(read_only).add)
                    with patch("engine.adapters.hmi.readonly_inventory.read_inventory",
                               return_value=([], [], {})) as inspect:
                        self.assertEqual(adapter.snapshot(read_only), [])
                        tags = [CanonicalTagIR(symbolic_path="M0")]
                        self.assertEqual(adapter.snapshot_full(read_only, tags=tags), ([], [], {}))
                        inspect.assert_called_with(read_only, plc_tags=tags)
                    with self.assertRaisesRegex(ValueError, "只读"):
                        adapter.execute(read_only, [], dry_run=False)
                self.assertEqual(project.read_bytes(), b"native target")
            self.assertFalse(list(root.rglob("*.json")))

    def test_auto_stu_dispatches_to_resolved_native_reader_once(self):
        with TemporaryDirectory(dir=HERE) as work:
            root = Path(work)
            project = (root / "test.MCS").resolve()
            project.write_bytes(b"native target")
            binding = BindingConfig(hmi_device="设备0", hmi_project_path=str(project))
            resolved = replace(binding, hmi_mode="offline_mcs")
            with patch("engine.adapters.hmi.auto_route.resolve_route", return_value=resolved) as select, \
                    patch("engine.adapters.hmi.mcgs_stu_bridge.read_offline", return_value=([], {})) as read:
                self.assertEqual(McgsStuAdapter(root).snapshot(binding, raw_root=root), [])
            select.assert_called_once_with(binding, root)
            read.assert_called_once_with(resolved, raw_root=root)
            self.assertEqual(list(root.iterdir()), [project])

    def test_native_catalog_identity_and_unknown_references(self):
        catalog = {"devices": [dict(name="设备0", channel_count=1, channels=[
            dict(tag_name="PLC.DB.X", var_name="Temp", rw_dir=2)])]}
        data = dict(records=[dict(name="TEMP", native_id=42, native_type=2)])
        channel, = McgsStuAdapter.from_catalogs(catalog, data, "设备0", cpu="PLC")
        self.assertEqual((channel.hmi_var_id, channel.hmi_var_name, channel.canonical_key),
                         (42, "TEMP", "tia::DB.X"))
        self.assertIsNone(channel.references)
        with self.assertRaises(ValueError):
            McgsStuAdapter.from_catalogs(catalog, dict(records=[]), "设备0")
        with self.assertRaises(ValueError):
            McgsStuAdapter.from_catalogs(catalog, data, "设备1")
        with self.assertRaises(ValueError):
            McgsStuAdapter.from_catalogs(catalog, dict(data, data_count=2), "设备0")
        with self.assertRaises(NotImplementedError):
            McgsProAdapter().snapshot(BindingConfig())

    def test_no_native_save_without_verified_f4_zero(self):
        for report in [{}, {"native_compile_verified": False, "errors": 0},
                       {"ok": False, "native_compile_verified": True, "errors": 0},
                       {"native_compile_verified": True, "errors": 1},
                       {"native_compile_verified": True, "errors": False}]:
            fake = Mock(return_value=report)
            with self.assertRaises(RuntimeError):
                StuBridge(fake).check_and_save()
            fake.assert_called_once_with("compile")
        fake = Mock(side_effect=[{"native_compile_verified": True, "errors": 0}, {"ok": True}])
        self.assertTrue(StuBridge(fake).check_and_save()["ok"])
        self.assertEqual([c.args[0] for c in fake.call_args_list], ["compile", "project-save"])

    def test_explicit_native_integration_hooks(self):
        fake = Mock()
        bridge = StuBridge(fake)
        bridge.online(dry_run=True)
        bridge.offline(dry_run=True)
        bridge.references(var_id=1)
        bridge.cascade_rename(var_id=1, name="新名")
        self.assertEqual([c.args[0] for c in fake.call_args_list],
                         ["sync-plc-online sync", "sync-plc-offline", "data-reference-read",
                          "data-rename-referenced"])


class TransactionTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory(dir=HERE)
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.raw = shutil.copytree(HERE / "fixtures", self.root / "raw")
        self.db = RegistryDB(self.root / "registry.sqlite")
        self.addCleanup(self.db.close)
        self.engine = install_fakes(Orchestrator(self.db))
        self.addCleanup(self.engine.close)
        self.hmi = self.engine.hmi
        self.b = self.engine.save_binding(BindingConfig(hmi_device="设备0", plc_cpu="PLC", name="test", plc_project_path=str(self.root / "example.ap21"),
                                                         hmi_project_path=str(self.root / "example.MCS")))
        self.bid = self.b.binding_id
        self.first = self.engine.scan(self.bid, raw_root=self.raw, auto_execute_safe=True)
        shutil.copyfile(self.raw / "changed_DB.xml.input", self.raw / "db/DB_工艺.xml")

    def test_alias_lock_blocks_cascade_not_keep(self):
        channels = self.hmi.snapshot(self.b)
        old = next(c for c in channels if c.symbolic_path.endswith("旧名称"))
        old.hmi_var_name, old.alias_locked = "用户别名", True
        self.db.set_alias(self.bid, old.canonical_key, old.hmi_var_name)
        self.hmi.store(self.b, channels)
        plan = self.engine.scan(self.bid, raw_root=self.raw)["plan"]
        item, = [i for i in plan["items"] if i["action"] == "RENAME_CANDIDATE"]
        key = item["item_id"]
        self.assertTrue(item["alias_locked"])
        before = self.db.list_backups(self.bid)
        with self.assertRaisesRegex(ValueError, "锁定"):
            self.engine.apply(self.bid, plan["run_id"], item_ids=[key], rename_modes={key: "cascade_rename"})
        self.assertEqual(self.db.list_backups(self.bid), before)
        self.engine.apply(self.bid, plan["run_id"], item_ids=[key])
        updated = next(c for c in self.hmi.snapshot(self.b) if c.symbolic_path.endswith("新名称"))
        self.assertEqual((updated.hmi_var_id, updated.hmi_var_name, updated.alias_locked),
                         (old.hmi_var_id, old.hmi_var_name, True))

    def _rename(self):
        result = self.engine.scan(self.bid, raw_root=self.raw)
        plan = self.db.get_run(self.bid, result["run_id"])["plan"]
        item, = [i for i in plan.items if i.action == DiffAction.RENAME_CANDIDATE]
        return plan.run_id, item

    def test_default_rename_moves_channel_and_objdata_name_preserving_id(self):
        run, item = self._rename()
        self.assertEqual(item.hmi_var_name, "设备0_PLC_Blocks_DB_工艺_旧名称")
        applied = self.engine.apply(self.bid, run, item_ids=[item.item_id])
        self.assertEqual(applied["applied_count"], 1, applied)
        self.assertEqual(applied["details"][0]["rename_mode"], "cascade_rename")
        channels, variables, refs = self.hmi.snapshot_full(self.b)
        old_id = item.old_tag.hmi_var_id
        current, = [c for c in channels if c.hmi_var_id == old_id]
        var, = [v for v in variables if v.var_id == old_id]
        self.assertEqual((current.hmi_channel_path, current.hmi_var_name, var.var_name),
                         ("DB_工艺.新名称", "设备0_PLC_Blocks_DB_工艺_新名称", "设备0_PLC_Blocks_DB_工艺_新名称"))
        self.assertNotIn(item.hmi_var_name.casefold(), refs)
        self.assertEqual(refs[var.var_name.casefold()].device_channels, (current.hmi_channel_path,))
        self.assertEqual(var.bound_channels, (current.hmi_channel_path,))
        saved, = [t for t in self.db.list_mappings(self.bid) if t.hmi_var_id == old_id]
        self.assertEqual((saved.canonical_key, saved.hmi_var_name), (item.new_tag.canonical_key, var.var_name))

    def test_cascade_halts_on_business_references_or_incomplete_evidence(self):
        _, item = self._rename()
        channels, variables, refs = self.hmi.snapshot_full(self.b)
        key = item.hmi_var_name.casefold()
        original = refs[key]
        for marker, report in (
            ("external", replace(original, external_references=("画面/输入",))),
            ("missing", None),
            ("unknown", replace(original, scan_complete=False)),
            ("uncovered", replace(original, uncovered_areas=("策略",))),
        ):
            with self.subTest(marker=marker):
                if report:
                    refs[key] = report
                else:
                    refs.pop(key)
                self.hmi.store(self.b, channels, variables, refs)
                before = self.hmi.fingerprint(self.b)
                blocked = self.hmi.execute(self.b, [item], dry_run=False)
                self.assertFalse(blocked.accepted_ids)
                self.assertEqual(self.hmi.fingerprint(self.b), before)
                keep = self.hmi.execute(self.b, [item], rename_modes={item.item_id: "keep_hmi_alias"})
                if marker == "external":
                    self.assertIn("在线级联", blocked.details[0]["reason"])
                    self.assertEqual(keep.upserts[0].hmi_var_name, item.hmi_var_name)
                    self.assertEqual(keep.reference_map[key].external_references, ("画面/输入",))
                else:
                    self.assertFalse(keep.accepted_ids)

    def test_no_alias_fallback_for_conflicting_or_overlong_cascade(self):
        _, item = self._rename()
        channels = self.hmi.snapshot(self.b)
        other = next(c for c in channels if c.hmi_var_id != item.hmi_var_id)
        other.hmi_var_name = "设备0_plc_blocks_db_工艺_新名称"
        self.hmi.store(self.b, channels)
        before = self.hmi.fingerprint(self.b)
        long = replace(item.new_tag, symbolic_path="DB." + "长" * 32)
        result = self.hmi.execute(self.b, [item], dry_run=False)
        self.assertFalse(result.accepted_ids)
        self.assertIn("重名", result.details[0]["reason"])
        self.assertEqual(self.hmi.fingerprint(self.b), before)
        result = self.hmi.execute(self.b, [replace(item, new_tag=long)], dry_run=True)
        self.assertEqual(result.upserts[0].hmi_var_name, "设备0_PLC_Blocks_DB_" + "长" * 32)

    def test_add_rejects_wrong_prefix_hash_and_case_collision(self):
        def add(path, name):
            tag = CanonicalTagIR(canonical_key="tia::" + path, symbolic_path=path, mcgs_kind=1)
            return DiffItem(new_tag=tag, hmi_var_name=name)

        batch = [add("测试.Q", "设备0_PLC_Blocks_测试_Q"), add("测试.急停", "设备0_PLC_Blocks_测试_急停"),
                 add("数据块_1.温度设定", "设备0_PLC_Blocks_数据块_1_温度设定"),
                 add("Q13_8", "设备0_Q13_8"), add("长" * 32, "长_0123456789"),
                 add("db_工艺_旧名称", "设备0_PLC_Blocks_db_工艺_旧名称")]
        result = self.hmi.execute(self.b, batch)
        self.assertEqual(result.accepted_ids, {i.item_id for i in batch[:3]})
        self.assertIn("一致", result.details[3]["reason"])
        self.assertIn("一致", result.details[4]["reason"])
        self.assertIn("重名", result.details[5]["reason"])

    def test_add_verifies_explicit_rule_output_and_original_locked_name(self):
        tag = CanonicalTagIR(canonical_key="tia::DB.温度", symbolic_path="DB.温度", mcgs_kind=2)
        item = DiffItem(new_tag=tag, hmi_var_name="主站_温度")
        rules = {"steps": [{"kind": "prefix", "pattern": "DB.", "replacement": "主站_"}]}
        explicit = replace(self.b, hmi_options={"naming_rules": rules})
        empty = replace(self.b, plc_filter={"naming_rules": {}})
        locked = replace(item, alias_locked=True, new_tag=replace(tag, alias_locked=True, hmi_var_name="主站_温度"))
        for binding, candidate in ((explicit, item), (self.b, locked)):
            self.assertEqual(self.hmi.execute(binding, [candidate]).accepted_ids, {candidate.item_id})
        for binding, candidate in (
            (explicit, replace(item, hmi_var_name="非规则结果")),
            (empty, item),
            (self.b, replace(item, alias_locked=True)),
            (self.b, replace(locked, alias_locked=False)),
            (self.b, replace(locked, new_tag=replace(locked.new_tag, hmi_var_name=""))),
            (self.b, replace(locked, hmi_var_name="伪造别名")),
            (self.b, replace(locked, cleanup_mode="name_conflict")),
        ):
            with self.subTest(name=candidate.hmi_var_name, locked=candidate.alias_locked):
                result = self.hmi.execute(binding, [candidate])
                self.assertFalse(result.accepted_ids, result.details)

    def _shared(self):
        victim = next(t for t in self.db.list_mappings(self.bid) if t.symbolic_path.endswith(".删除项"))
        channels = self.hmi.snapshot(self.b)
        main = next(c for c in channels if c.hmi_var_id == victim.hmi_var_id)
        peer = replace(main, canonical_key="tia::副设备.旧值", symbolic_path="副设备.旧值",
                       hmi_channel_path="设备2:副设备.旧值")
        channels.append(peer)
        item = DiffItem(action=DiffAction.DELETE, old_tag=victim, hmi_var_name=victim.hmi_var_name,
                        hmi_var_id=victim.hmi_var_id, requires_reference_check=True)
        return item, channels, peer

    def test_delete_revoke_and_orphan_each_remove_all_verified_bindings(self):
        item, channels, peer = self._shared()
        orphan = replace(item.old_tag, canonical_key=f"orphan::{item.hmi_var_id}",
                         symbolic_path=item.hmi_var_name, hmi_channel_path="")
        for operation in (item, replace(item, action=DiffAction.VISIBILITY_REVOKED),
                          replace(item, action=DiffAction.ORPHAN_HMI_VARIABLE, old_tag=orphan,
                                  cleanup_mode="delete_variable")):
            with self.subTest(action=operation.action):
                self.hmi.store(self.b, channels)
                before = self.hmi.fingerprint(self.b)
                result = self.hmi.execute(self.b, [operation])
                self.assertEqual(result.accepted_ids, {operation.item_id}, result.details)
                self.assertEqual(self.hmi.fingerprint(self.b), before)
                self.assertEqual(set(result.removed), {item.old_tag.canonical_key, peer.canonical_key})
                self.assertEqual(result.details[0]["deleted_channel_count"], 2)
                self.assertEqual(result.details[0]["cleanup_mode"], "delete_channel_and_variable")
                self.hmi.persist(self.b, result)
                after, variables, refs = self.hmi.snapshot_full(self.b)
                self.assertEqual(after, [c for c in channels if c.hmi_var_id != item.hmi_var_id])
                self.assertNotIn(item.hmi_var_name.casefold(), refs)
                by_id = {v.var_id: v.var_name for v in variables}
                self.assertNotIn(item.hmi_var_id, by_id)
                self.assertTrue(all(by_id[c.hmi_var_id] == c.hmi_var_name for c in after))

    def test_linked_cleanup_refuses_unverified_or_protected_peer_entirely(self):
        item, channels, peer = self._shared()
        self.hmi.store(self.b, channels)
        _, variables, refs = self.hmi.snapshot_full(self.b)
        key = item.hmi_var_name.casefold()
        evidence = refs[key]
        for marker, ch, ref in (
            ("wrong_id", replace(peer, hmi_var_id=999), evidence),
            ("wrong_name", replace(peer, hmi_var_name="其他名称"), evidence),
            ("unknown", replace(peer, references=None), evidence),
            ("external", replace(peer, references=["策略/运行"]), evidence),
            ("protected", peer, replace(evidence, is_system=True)),
            ("foreign", peer, replace(evidence, device_channels=(*evidence.device_channels, "未知驱动:Tag"))),
            ("partial", peer, replace(evidence, device_channels=(item.old_tag.hmi_channel_path,))),
            ("incomplete", peer, replace(evidence, scan_complete=False)),
        ):
            with self.subTest(marker=marker):
                refs[key] = ref
                self.hmi.store(self.b, channels[:-1] + [ch], variables, refs)
                before = self.hmi.fingerprint(self.b)
                result = self.hmi.execute(self.b, [item], dry_run=False)
                self.assertFalse(result.accepted_ids, result.details)
                self.assertEqual(result.removed, [])
                self.assertEqual(self.hmi.fingerprint(self.b), before)

    def test_postimage_rejects_dangling_channel_before_persist(self):
        item, channels, peer = self._shared()
        self.hmi.store(self.b, channels)
        result = self.hmi.execute(self.b, [item])
        self.assertEqual(result.accepted_ids, {item.item_id})
        before = self.hmi.fingerprint(self.b)
        result.channels.append(peer)
        with self.assertRaisesRegex(ValueError, "悬空"):
            self.hmi.persist(self.b, result)
        self.assertEqual(self.hmi.fingerprint(self.b), before)

    def test_independent_readback_catches_dangling_channel_and_restores_preimage(self):
        plan = self.engine.scan(self.bid, raw_root=self.raw)["plan"]
        item, = [i for i in plan["items"] if i["action"] == "DELETE"]
        stale = next(c for c in self.hmi.snapshot(self.b) if c.hmi_var_id == item["hmi_var_id"])
        before = self.hmi.path(self.b).read_bytes()
        history = self.db.list_mappings(self.bid)
        store = self.hmi.store

        def retain_removed_channel(binding, channels, variables, references):
            store(binding, [*channels, stale], variables, references)

        with patch.object(self.hmi, "store", side_effect=retain_removed_channel):
            with self.assertRaisesRegex(ValueError, "悬空"):
                self.engine.apply(self.bid, plan["run_id"], item_ids=[item["item_id"]])
        self.assertEqual(self.hmi.path(self.b).read_bytes(), before)
        self.assertEqual(self.db.list_mappings(self.bid), history)

    def test_multiple_selections_for_one_linked_variable_are_coalesced(self):
        item, channels, peer = self._shared()
        self.hmi.store(self.b, channels)
        peer_tag = replace(item.old_tag, canonical_key=peer.canonical_key, symbolic_path=peer.symbolic_path,
                           hmi_channel_path=peer.hmi_channel_path)
        second = replace(item, item_id="second", old_tag=peer_tag)
        result = self.hmi.execute(self.b, [item, second])
        self.assertEqual(result.accepted_ids, {item.item_id, second.item_id})
        self.assertEqual(len(result.removed), 2)
        self.assertTrue(result.details[1]["coalesced"])

    def test_engine_automates_one_delete_for_two_channels_and_restores_both_mappings(self):
        item, channels, peer = self._shared()
        peer_tag = replace(item.old_tag, canonical_key=peer.canonical_key, symbolic_path=peer.symbolic_path,
                           hmi_channel_path=peer.hmi_channel_path, container_name="副设备", content_hash="")
        self.db.save_mappings(self.bid, [peer_tag])
        self.hmi.store(self.b, channels)
        before = self.hmi.path(self.b).read_bytes()
        history = self.db.list_mappings(self.bid)
        plan = self.engine.scan(self.bid, raw_root=self.raw)["plan"]
        choices = [i for i in plan["items"] if i.get("hmi_var_id") == item.hmi_var_id]
        self.assertEqual(len(choices), 1, choices)
        selected, = choices
        self.assertEqual(selected["action"], "DELETE")
        self.assertEqual(selected["cleanup_mode"], "delete_channel_and_variable")
        self.assertEqual(selected["execution_tier"], "auto_apply")
        ids = [selected["item_id"]]
        preview = self.engine.apply(self.bid, plan["run_id"], item_ids=ids, dry_run=True)
        self.assertEqual(preview["details"][0]["deleted_channel_count"], 2, preview)
        self.assertEqual(self.hmi.path(self.b).read_bytes(), before)
        applied = self.engine.apply(self.bid, plan["run_id"], item_ids=ids)
        self.assertEqual(applied["applied_count"], 1, applied)
        self.assertEqual(self.db.list_mappings(self.bid), [t for t in history if t.hmi_var_id != item.hmi_var_id])
        after, variables, _ = self.hmi.snapshot_full(self.b)
        self.assertEqual(after, [c for c in channels if c.hmi_var_id != item.hmi_var_id])
        self.assertNotIn(item.hmi_var_id, {v.var_id for v in variables})
        self.engine.rollback(self.bid, applied["backup_id"])
        self.assertEqual(self.hmi.path(self.b).read_bytes(), before)
        self.assertEqual(self.db.list_mappings(self.bid), history)

    def test_hmi_edited_after_scan_cannot_be_overwritten(self):
        old_plan = self.engine.scan(self.bid, raw_root=self.raw)["plan"]
        channels = self.hmi.snapshot(self.b)
        channels[0].hmi_var_name = "用户变更"
        self.hmi.store(self.b, channels)
        with self.assertRaisesRegex(ValueError, "重新扫描"):
            self.engine.apply(self.bid, old_plan["run_id"])
        revised = self.engine.scan(self.bid, raw_root=self.raw)["plan"]
        self.assertFalse(any(i["action"] == "CONFLICT_HMI_DRIFT" for i in revised["items"]))
        updated = next(t for t in self.db.list_mappings(self.bid) if t.hmi_var_id == channels[0].hmi_var_id)
        self.assertEqual(updated.hmi_var_name, "用户变更")
        self.assertEqual(self.hmi.snapshot(self.b), channels)

    def test_second_client_commits_between_preflight_and_transaction(self):
        plan = self.engine.scan(self.bid, raw_root=self.raw)["plan"]
        safe = [i["item_id"] for i in plan["items"] if i["execution_tier"] == "auto_apply"]
        preview = self.hmi.execute
        with closing(RegistryDB(self.db.path)) as db, closing(install_fakes(Orchestrator(db))) as second:
            def interleave(*args, **kwargs):
                result = preview(*args, **kwargs)
                second.apply(self.bid, plan["run_id"], item_ids=safe[:1])
                return result

            with patch.object(self.hmi, "execute", side_effect=interleave):
                with self.assertRaisesRegex(ValueError, "其他客户端"):
                    self.engine.apply(self.bid, plan["run_id"], item_ids=safe[1:])
            progress = self.db.get_run(self.bid, plan["run_id"])
            self.assertEqual(progress["applied_ids"], set(safe[:1]))
            self.assertEqual(self.hmi.fingerprint(self.b), progress["snapshot_sha256"])
            self.assertEqual(len(self.db.list_backups(self.bid)), 2)
            self.assertEqual(self.engine.apply(self.bid, plan["run_id"])["applied_count"], len(safe) - 1)

    def test_database_failure_after_write_restores_unchanged_file_and_ledger(self):
        plan = self.engine.scan(self.bid, raw_root=self.raw)["plan"]
        fingerprint = self.hmi.fingerprint(self.b)
        before = self.db.list_mappings(self.bid)
        with patch.object(self.db, "record_apply", side_effect=RuntimeError("transaction failed")):
            with self.assertRaisesRegex(RuntimeError, "transaction failed"):
                self.engine.apply(self.bid, plan["run_id"])
        self.assertEqual(self.hmi.fingerprint(self.b), fingerprint)
        self.assertEqual(self.db.list_mappings(self.bid), before)
        self.assertEqual(len(self.db.list_backups(self.bid)), 1)
        self.assertEqual(self.engine.apply(self.bid, plan["run_id"])["applied_count"],
                         plan["summary"]["auto_apply_count"])

    def test_corrupt_backup_does_not_change_baseline(self):
        row = self.db.list_backups(self.bid)[0]
        before = self.hmi.snapshot(self.b)
        baseline = self.db.list_mappings(self.bid)
        path = Path(row["backup_path"])
        path.write_bytes(b"bad backup")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.engine.rollback(self.bid, row["backup_id"])
        self.assertEqual(before, self.hmi.snapshot(self.b))
        self.assertEqual(baseline, self.db.list_mappings(self.bid))
        self.assertIsNone(self.db.list_backups(self.bid)[0]["restored_at"])
        manifest = path.parent / "manifest.json"
        data = json.loads(manifest.read_text("utf-8"))
        data["source_sha256"] = "x"
        manifest.write_text(json.dumps(data), "utf-8")
        with self.assertRaisesRegex(ValueError, "台账"):
            self.engine.rollback(self.bid, row["backup_id"])

    def test_reopening_ledger_resumes_only_configured_watchers(self):
        self.engine.start_watch(self.bid)
        self.engine.close()
        self.assertFalse(self.engine.active_watchers)
        self.engine.resume_watchers()
        self.assertEqual(self.engine.active_watchers, [self.bid])
        self.engine.stop_watch(self.bid)
        self.engine.resume_watchers()
        self.assertFalse(self.engine.active_watchers)
