"""Replay the six selected ADDs while a separate Time binding is in conflict.

No editor, queue, Openness session, or live engineering project is accessed.
"""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engine.adapters.hmi import mcgs_stu_bridge as real
from engine.adapters.hmi.mcgs_stu import StuBridge
from engine.core.errors import user_message
from engine.core.orchestrator import Orchestrator, _source_evidence
from engine.core.registry_db import RegistryDB
from engine.core.sync_trace import scan_trace
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem, SyncPlan
from tests.external_samples import sample


RUN = "run_synthetic"
IDS = [f"diff_{i:03}" for i in range(2, 8)]
_REPLAY = sample("STU_REPLAY_DIR")
_RECEIPTS = ("device-before.json", "data-before.json", "device-after.json", "data-after.json")


def captured(project):
    """Read a detached MCS, run.json with plan + snapshot_sha256, and four catalogues."""
    archive = _REPLAY / "snapshot.MCS"
    metadata = json.loads((_REPLAY / "run.json").read_bytes())
    digest = metadata["snapshot_sha256"]
    if real._sha(archive) != digest:
        raise AssertionError("The replay snapshot does not match its recorded digest")
    shutil.copyfile(archive, project)
    if real._sha(project) != digest or real._sha(archive) != digest:
        raise AssertionError("The replay snapshot changed while being copied")
    device, data, saved, records = (json.loads((_REPLAY / name).read_bytes()) for name in _RECEIPTS)
    plan = replace(SyncPlan.from_dict(metadata["plan"]), run_id=RUN)
    return plan, (device, data), (saved, records)


def synthetic(project):
    project.write_bytes(b"immutable isolated file")
    entries = [DiffItem(item_id="diff_001", action=DiffAction.CONFLICT_HMI_DRIFT,
                        canonical_key="tia::数据块_1.aaa", old_type="Time")]
    for i in range(2):
        for leaf in ("bool", "int", "real"):
            symbol = f"数据块_1.Static_9[{i}].{leaf}"
            key = "tia::" + symbol
            tag = CanonicalTagIR(canonical_key=key, symbolic_path=symbol, container_kind="global_db",
                                 mcgs_kind=1, canonical_type="Bool", access="RW")
            entries.append(DiffItem(item_id=IDS[len(entries)-1], action=DiffAction.ADD, execution_tier="auto_apply",
                canonical_key=key, symbolic_path=symbol, new_tag=tag, native_channel_path="PLC.Blocks." + symbol,
                hmi_var_name=f"设备0_PLC_Blocks_数据块_1_Static_9_{i}__{leaf}"))
    plan = SyncPlan(run_id=RUN, binding_id="historical", execution_mode="online_stu", items=entries)
    shared = dict(ok=True, engine_family="McgsStu", read_only=True, process_id=101, thread_id=3,
                  creation_filetime=8888, engine_sha256="5"*64, engineering_delivery_scope_sha256="6"*64)
    channels = [dict(ch_index=i, vector_index=i, tag_name=f"PLC.Blocks.数据块_1.Static_{i+1}",
                     var_name=f"v{i}", rw_dir=2, var_type=1, data_type=1) for i in range(11)]
    device = dict(name="设备0", modified=False, is_tag_device=True, ui_path="Siemens_S7plus_1200_1500_Tag.ui",
                  channel_count=11, bound_channel_count=11, channels=channels)
    before = dict(shared, op="device-catalog", device_count=1, total_device_count=1, devices=[device],
                  device_doc_dirty=1)
    data = dict(shared, op="data-catalog", data_module_dirty=0, data_count=16, next_offset=None, offset=0,
                records=[dict(index=i, native_id=i, name=f"v{i}", native_type=1) for i in range(16)])
    return plan, (before, data), (dict(before, devices=[dict(device, modified=True)], device_doc_dirty=0), data)


class SavedPayload(unittest.TestCase):
    def test_historical_messages_distinguish_unsaved_state_from_damaged_bindings(self):
        refresh = user_message("审批前像会话、保存状态或实时库目录不完整")
        self.assertIn("仅对比查看", refresh)
        self.assertNotIn("审批前像", refresh)
        mismatch = user_message("Stu Jet 只读回读失败（退出码 1），existing S7Plus channel binding "
                                "'设备0_PLC_Blocks_数据块_1_Static_8_int' has a different object ID")
        self.assertIn("Static_8_int", mismatch)
        self.assertIn("独立备份", mismatch)
        self.assertIn("请勿重复写入", mismatch)
        self.assertEqual(user_message(mismatch), mismatch)

    def test_transient_dirty_refresh_is_single_use_and_cannot_change_the_reviewed_data(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        project, connection, cache = root / "测试.MCS", root / "local.json", root / "test.aglink"
        connection.write_bytes(b"{}")
        cache.write_bytes(b"offline")
        active = BindingConfig(hmi_device="设备0", hmi_mode="online_stu", hmi_project_path=str(project), plc_cpu="G2_PLC_1",
            hmi_options={"connection":str(connection), "aglink_cache":str(cache)})
        for case, message in (("ready", ""), ("session", "连接"), ("record", "变量已改变"),
                              ("missing", "无法确认"), ("partial", "分页"), ("changed", "工程"),
                              ("still_dirty", "实时数据库.*Ctrl\\+S")):
            with self.subTest(case=case), scan_trace(None) as trace:
                plan, pair, _ = synthetic(project)
                for document in pair:
                    document.update(project_path=str(project), application_project_path=str(project))
                pair[0]["device_doc_dirty"] = 0
                pair[1]["data_module_dirty"] = 1
                fresh = deepcopy(pair)
                fresh[1]["data_module_dirty"] = int(case == "still_dirty")
                sha = real._sha(project)
                if case == "session":
                    fresh[1]["process_id"] += 1
                if case == "record":
                    fresh[1]["records"][0]["comment"] = "新注释"
                if case == "missing":
                    del pair[0]["device_doc_dirty"]
                if case == "partial":
                    pair[1]["next_offset"] = 16
                if case == "changed":
                    project.write_bytes(b"changed")
                trace.preimage = active, pair
                trace.prefetched_catalogs = ("stale",)
                bridge = StuBridge.from_binding(active, runner=lambda *a, **kw: self.fail("no RPC"))
                bridge._connection_sha = None
                bridge._pin = {"stale":True}
                with patch.object(bridge, "catalogs", return_value=fresh) as refresh:
                    if message:
                        with self.assertRaisesRegex(RuntimeError, message):
                            bridge.pin_sync(plan.items[1:], aliases={}, project_sha256=sha, catalogs=pair)
                        self.assertIsNone(bridge._pin)
                    else:
                        bridge.pin_sync(plan.items[1:], aliases={}, project_sha256=sha, catalogs=pair)
                        self.assertIs(trace.preimage[1], fresh)
                        self.assertIsNone(trace.prefetched_catalogs)
                        self.assertEqual(bridge._pin["count"], 16)
                    self.assertEqual(refresh.call_count, int(case not in ("missing", "partial")))

    def test_six_adds_with_one_drift(self):
        self.check_payload(synthetic)

    @unittest.skipUnless(_REPLAY.is_dir(), "需要显式提供离线回放材料 STU_REPLAY_DIR")
    def test_captured_six_adds_with_one_drift(self):
        self.check_payload(captured)

    def check_payload(self, load):
        with TemporaryDirectory(prefix="saved-stu-") as work:
            root = Path(work).resolve()
            project = root / "隔离.MCS"
            payload = load(project)
            plan, dirty, clean = payload
            for pair in (dirty, clean):
                for row in pair:
                    row.update(project_path=str(project), application_project_path=str(project),
                               actual_project=str(project))
            self.assertEqual([p[0]["device_doc_dirty"] for p in (dirty, clean)], [1, 0])
            self.assertEqual(dirty[0]["devices"][0]["channels"], clean[0]["devices"][0]["channels"])
            self.assertEqual(dirty[1]["records"], clean[1]["records"])
            self.assertEqual([i.item_id for i in plan.items[1:]], IDS)
            self.assertEqual(plan.summary["by_action"], {"CONFLICT_HMI_DRIFT": 1, "ADD": 6})
            self.assertEqual(plan.items[0].action, DiffAction.CONFLICT_HMI_DRIFT)
            self.assertEqual(plan.items[0].old_type, "Time")
            self.replay(plan, root, project, dirty, clean)

    def replay(self, plan, root, project, dirty, clean):
        connection, cache = root / "offline.json", root / "offline.aglink"
        connection.write_bytes(b"{}")
        cache.write_bytes(b"detached")
        sha = real._sha(project)
        active = BindingConfig(hmi_device="设备0", binding_id=plan.binding_id, name="回放测试", hmi_mode="online_stu",
            hmi_project_path=str(project), plc_project_path=str(root / "unused.ap21"), plc_cpu="G2_PLC_1",
            hmi_options={"connection":str(connection), "aglink_cache":str(cache)})
        config = replace(active, hmi_mode="auto")
        with closing(RegistryDB(root / "private.db")) as db:
            engine = Orchestrator(db, state_dir=root)
            db.save_binding(config)
            db.begin_run(config, RUN, "manual")
            db.save_plan(plan, "pending_confirmation", sha, raw_root=str(root), resolved_cpu=active.plc_cpu,
                         context={"plan_safety_version": db.PLAN_SAFETY_VERSION,
                                  "partial_export": False, "preview_only": False,
                                  "source_pin": _source_evidence(active)})
            selected = {i.native_channel_path:i.symbolic_path for i in plan.items[1:]}
            manifest = dict(provenance=dict(aglink_cache_sha256=real._sha(cache)))
            with (patch.object(engine, "_route", return_value=active),
                  patch.object(engine, "_verify", return_value=active),
                  patch.object(engine, "_prepare_source", return_value=active),
                  patch.object(real, "_verify_stu_project"), patch.object(real, "_manifest", return_value=manifest),
                  patch("engine.adapters.hmi.s7_cache.match_catalog", return_value=selected),
                  patch("engine.adapters.hmi.auto_route._stu_processes", side_effect=AssertionError("no editors")),
                  patch("subprocess.Popen", side_effect=AssertionError("no tools")),
                  patch.object(StuBridge, "_run", side_effect=AssertionError("no queues"))):
                for documents in (dirty, clean):
                    reads = []

                    def read(operation, **kwargs):
                        self.assertIn(operation, ("device-catalog", "data-catalog"))
                        reads.append(operation)
                        return deepcopy(documents[operation == "data-catalog"])

                    bridge = StuBridge.from_binding(active, runner=read)
                    bridge._connection_sha = None  # Exercise real pinning despite an injected, read-only transport.

                    def plan_adds(*, tags, dry_run):
                        self.assertTrue(dry_run)
                        self.assertEqual({t["tag"] for t in tags}, set(selected))
                        self.assertEqual(bridge._pin["kinds"], {i.hmi_var_name:1 for i in plan.items[1:]})
                        self.assertEqual((bridge._pin["channel_count"],bridge._pin["count"]), (11,16))
                        result = dict(live_project_key=active.plc_cpu, root_aliases={active.plc_cpu:"PLC"},
                            apply_available=True, cache_sha256=real._sha(cache), channels_before_count=11,
                            selected_count=6, planned_channels_added=6, planned_variables_created=6,
                            channels=[dict(t, native_type=1, existing_channel=False, create_variable=True) for t in tags])
                        return dict(stages={"04_device_s7plus_plan":result})
                    with (patch.object(StuBridge, "from_binding", return_value=bridge),
                          patch.object(bridge, "online", side_effect=plan_adds) as preview):
                        if documents is dirty:
                            with self.assertRaisesRegex((RuntimeError, ValueError), "设备窗口.*保存.*仅对比查看"):
                                engine.apply(plan.binding_id, RUN, item_ids=IDS)
                            self.assertIsNone(bridge._pin)
                            preview.assert_not_called()
                        else:
                            result = engine.apply(plan.binding_id, RUN, item_ids=IDS, dry_run=True)
                            self.assertEqual(result["applied_count"], 6)
                            self.assertEqual(result["status"], "dry_run")
                            preview.assert_called_once()
                    self.assertEqual(reads, ["device-catalog", "data-catalog"] * (2 if documents is dirty else 1))
                    self.assertEqual(db.list_backups(plan.binding_id), [])
                    self.assertEqual(real._sha(project), sha)

