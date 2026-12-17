"""Bound-session deletion tests. All queue traffic terminates in this private model."""
from dataclasses import replace
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from engine.adapters.hmi import stu_delete as hot, stu_delete_capability as caps
from engine.adapters.hmi.mcgs_stu import StuBridge
from engine.adapters.hmi.mcgs_stu_bridge import RealExecution, _sha
from engine.core.execution import mode_of
from engine.core.diff_engine import build_plan
from engine.core.naming import native_path, planned_name
from engine.core.unified import plan_inventory
from engine.core.reconciler import HmiVariableRecord
from engine.core.orchestrator import Orchestrator, _source_evidence
from engine.core.registry_db import RegistryDB
from engine.core.rollback import create_backup, verified_delete_checkpoint, sidecar_digest
from engine.ir.models import CanonicalTagIR, DiffAction as Action, DiffItem, HmiChannelSnapshot, SyncPlan

from tests import test_stu_lifecycle as fixture
from tests.test_stu_delete_proof import delete_receipt
from tests.test_stu_inplace_native import detach_receipt, reference_receipt, rename_receipt


class OnlineDelete(TestCase):
    def setUp(self):
        f = self.f = fixture.LifecycleTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.enterContext(patch.dict(caps._CAPS, clear=True))
        self.enterContext(patch.dict(caps._HANDOFFS, clear=True))
        self.enterContext(patch.object(caps, "_release", return_value=(f.root / "turnkey.py", f.root)))
        self.enterContext(patch.object(caps, "_prepare", side_effect=AssertionError("禁止真实热切")))
        f.binding = replace(f.binding, name="隔离", plc_cpu="G2_PLC_1", plc_project_path=str(f.root / "copy.ap21"))
        f.row["raw_root"] = str(f.root)
        f.connection.write_text(json.dumps(self.doc()), encoding="utf-8")
        f.transport.side_effect = self.rpc
        f.model = lambda _: self.image
        self.image = f.join(f.before, f.entry("Keep", 7))
        self.original = self.image
        self.db = RegistryDB(f.root / "registry.db")
        self.addCleanup(self.db.close)
        self.engine = Orchestrator(self.db, state_dir=f.root)
        for name in ("_route", "_verify", "_prepare_source"):
            self.enterContext(patch.object(self.engine, name, side_effect=lambda binding,*a,**kw: binding))
        self.remove = self.deletion("Old", 2)
        self.addCleanup(self.no_transition)

    def doc(self, engine=caps.ENGINE_SHA256):
        f = self.f
        return dict(family="stu", status="connected", phase="ready", reused_connection=True,
                    queue_liveness={"verified": True}, scope_sha256="a"*64,
                    target=dict(editor=str(f.root / "McgsSetStu.exe"), pid=f.pid, ui_thread=4,
                                creation_filetime=f.created),
                    active_engine=dict(bootstrap_scope_sha256="b"*64, engine_scope_sha256="a"*64,
                                       sha256=engine))

    def no_transition(self):
        self.assertTrue(self.f.open)
        for label in (StuBridge.CLOSE, StuBridge.OPEN, StuBridge.REOPEN, "stage", "publish"):
            self.assertNotIn(label, self.f.events)

    def deletion(self, name, ident, action=Action.DELETE):
        key = "tia::" + name
        old = replace(self.f.old, canonical_key=key, symbolic_path=name, hmi_var_name=name, hmi_var_id=ident,
                      hmi_channel_path="" if action == Action.ORPHAN_HMI_VARIABLE else "DB." + name)
        return replace(self.f.remove, old_tag=old, item_id=name, execution_tier="auto_apply", action=action,
                       hmi_var_id=ident, hmi_var_name=name, canonical_key=key, hmi_references=[])

    def rpc(self, op, **kwargs):
        f = self.f
        if op in ("capabilities", hot.DELETE, hot.DETACH, hot.RENAME, "data-edit"):
            r = f.rpc(StuBridge.STATE)
            f.events[-1] = op
            r.update(op=op)
        else:
            r = f.rpc(op, **kwargs)
        r["engine_sha256"] = caps.ENGINE_SHA256
        if op == "capabilities":
            ops = list(caps._OPS) + ([] if f.problem == "no_rename" else [hot.RENAME])
            r.update(bridge_bootstrap_scope_sha256="b"*64, native_write=ops,
                     features={o: {"state":"located", "registered":True} for o in ops})
            if getattr(self, "switch", False) and f.events.count(op) == 1:
                r.update(engine_sha256="d"*64, native_write=[], features={})
        if op == hot.DETACH:
            spec = kwargs["spec"]
            channels, data = self.image
            before = hot._identities(channels), {v.var_id:(v.var_name,v.mcgs_kind,v.comment) for v in data}, []
            detached = [c for c in before[0] if c[0] in spec["channels"]]
            self.assertEqual(spec, dict(device=f.binding.hmi_device, channels=[c[0] for c in detached], save=False))
            r.update(detach_receipt(f.binding.hmi_device, detached,
                                    {c[0]:i for i,c in enumerate(before[0])}, before))
            self.image = ([c for c in channels if c.hmi_channel_path not in spec["channels"]],
                          [replace(v, bound_channels=()) if v.var_id in {c[2] for c in detached} else v for v in data])
        if op in ("data-reference-read", hot.RENAME) and hot.DETACH in f.events:
            spec = kwargs["spec"]
            index = next(i for i,v in enumerate(self.image[1]) if v.var_id == spec["native_id"])
            v = self.image[1][index]
            if op == "data-reference-read" and v.bound_channels:
                return r
            self.assertFalse(v.bound_channels)
            self.assertEqual(spec["name"], v.var_name)
            record = dict(index=index, name=v.var_name, native_type=v.mcgs_kind,
                          native_id=v.var_id, comment=v.comment)
            if op == hot.RENAME:
                self.assertNotIn(spec["after"].casefold(), {v.var_name.casefold() for v in self.image[1]})
                r.update(rename_receipt(record, spec["after"]))
                self.image[1][index] = replace(v, var_name=spec["after"])
                Path(str(f.project) + ".bak").write_bytes(f.project.read_bytes())
                f.project.write_bytes(b"renamed" + str(len(f.events)).encode())
            else:
                r.update(reference_receipt(record))
        if op == hot.DELETE:
            spec = kwargs["spec"]
            variables = spec["variables"]
            self.assertEqual(spec, dict(variables=variables, delete_bound_channels=True,
                                        force_referenced=False, save=False))
            ids = {v["native_id"] for v in variables}
            channels, data = self.image
            before = hot._identities(channels), {v.var_id:(v.var_name,v.mcgs_kind,v.comment) for v in data}, []
            r.update(delete_receipt(variables, [c for c in before[0] if c[2] in ids], f.binding.hmi_device,
                                    inventory=before, channel_indices={c[0]:i for i,c in enumerate(before[0])}))
            self.image = [c for c in channels if c.hmi_var_id not in ids], [v for v in data if v.var_id not in ids]
            if f.problem == "timeout":
                raise TimeoutError()
            if f.problem == "partial":
                r["native_result_may_be_partial"] = True
            if f.problem == "wrong_removal":
                r["removed_variables"][0]["native_id"] += 1
            if f.problem == "closed":
                r["project_closed"] = True
        if op == "compile" and f.problem == "reindex":
            self.image = f.entry("Keep", 6)
        if op == "project-save":
            r.update(channel_obj_ids_verified=True, ids_reindexed=False, reindexed_variable_count=0)
            if "data-edit" not in f.events:
                self.assertEqual(kwargs["spec"], dict(save_device=True, save_data=hot.DETACH not in f.events, force=False))
            elif f.problem == "rotate":
                Path(str(f.project) + ".bak").write_bytes(f.project.read_bytes())
            f.project.write_bytes(b"saved" + bytes([len(f.events) % 256]))
            if f.problem == "dirty_save":
                r["data_dirty_after"] = True
            if f.problem == "drift":
                self.image[1][0].comment = "unrequested"
        if op == "data-edit":
            spec = kwargs["spec"]
            n = next(i for i,v in enumerate(self.image[1]) if v.var_id == spec["native_id"])
            v = self.image[1][n]
            self.assertEqual(spec["before"], {"comment": v.comment})
            v.comment = spec["after"]["comment"]
            f.project.write_bytes(b"native auto-save")
            r.update(request_id="fixture-edit", queue_request_sha256="a"*64, read_only=False,
                     write_attempted=True, automatic_retry=False, native_result_may_be_partial=False,
                     project_saved=True, data_module_saved=True, operation_phase="complete", modified_fields=["comment"],
                     status="applied_and_saved", unselected_native_records_verified=True,
                     record=dict(name=v.var_name, index=n, native_id=v.var_id, native_type=v.mcgs_kind, comment=v.comment))
        return r

    def plan(self, *items):
        f = self.f
        b = f.binding
        p = SyncPlan(binding_id=b.binding_id, items=list(items), execution_mode=mode_of(b), run_id="private")
        self.db.save_binding(b)
        self.db.save_mappings(b.binding_id, [i.old_tag for i in items if i.old_tag])
        self.db.begin_run(b, p.run_id, "manual")
        self.db.save_plan(p, "planned", f.original, raw_root=str(f.root), resolved_cpu=b.plc_cpu,
                          context={"plan_safety_version": self.db.PLAN_SAFETY_VERSION,
                                   "partial_export": False, "preview_only": False,
                                   "source_pin": _source_evidence(b)})

    def commit(self, *items, manual=False):
        self.plan(*items)
        return self.engine.apply(self.f.binding.binding_id, "private",
                                 automatic=not manual, item_ids=[i.item_id for i in items])

    def test_single_delete_and_ledger(self):
        f = self.f
        result = self.commit(self.remove)
        self.assertEqual(result["applied_count"], 1)
        r = result["receipt"]
        for key in ("delete_ms", "compile_ms", "save_ms", "readback_ms"):
            self.assertGreaterEqual(r["timings_ms"][key], 0)
        self.assertTrue(r["native_compile_verified"] and r["zero_dangling_channels"])
        self.assertFalse(r["project_closed"] or r["project_reopened"] or r["requires_clean_reopen"])
        self.assertEqual(r["removed_var_ids"], [2])
        self.assertEqual(self.db.list_mappings(f.binding.binding_id), [])
        self.assertEqual([i for i in f.events if i in (hot.DELETE, "compile", "project-save")],
                         [hot.DELETE, "compile", "project-save"])
        self.assertEqual(self.db.get_run(f.binding.binding_id, "private")["receipt"]["timings_ms"]["delete_ms"],
                         r["timings_ms"]["delete_ms"])
        self.assertEqual(len(self.db.list_backups(f.binding.binding_id)), 1)

    def test_batch_revoke_and_orphan_one_native_submit(self):
        f = self.f
        self.image = f.join(self.image, f.entry("Local", 8, orphan=True))
        result = self.commit(self.remove, self.deletion("Keep", 7, Action.VISIBILITY_REVOKED),
                             self.deletion("Local", 8, Action.ORPHAN_HMI_VARIABLE))
        self.assertEqual(result["receipt"]["deleted_variable_count"], 3)
        self.assertEqual(result["receipt"]["deleted_channel_count"], 2)
        self.assertEqual(f.events.count(hot.DELETE), 1)

    def test_free_tag_hot(self):
        f = self.f
        f.binding = replace(f.binding, plc_platform="inovance_ifa")
        f.module = "Inovance_EVOs_Ethernet_FreeTag.ui"
        self.assertEqual(self.commit(self.remove)["execution_mode"], "online_stu_freetag")

    def test_v2_proof_required_even_for_tail_delete(self):
        f = self.f
        for feature, bad in (("channel_obj_ids_verified", 1), ("ids_reindexed", None),
                             ("reindexed_variable_count", 1), ("ids_reindexed", True)):
            with self.subTest(feature=feature):
                def invalid(op, **kw):
                    r = self.rpc(op, **kw)
                    if op == "project-save":
                        r[feature] = bad
                    return r
                f.events.clear()
                f.transport.side_effect = invalid
                self.image = f.join(f.entry("Old", 2), f.entry("Keep", 7))
                f.project.write_bytes(b"before")
                submit = self.engine._executor(f.binding, [self.remove], {}, dict(f.row), False)
                submit()
                backup = create_backup(f.project, f.root / "proofs")
                with self.assertRaisesRegex(RuntimeError, "禁止重放"):
                    submit(dry_run=False, backup=backup)
                self.assertEqual(f.events.count(hot.DELETE), 1)

    def test_referenced_replacements_are_blocked_even_if_manual(self):
        for action in hot._REIMPORTS:
            with self.subTest(action=action):
                item = replace(self.remove, action=action, hmi_references=["画面1.按钮2"])
                with self.assertRaisesRegex(ValueError, "画面1.按钮2.*清理"):
                    self.engine._executor(self.f.binding, [item], {}, dict(self.f.row), False)
        self.assertFalse(self.f.events)

    def test_v2_s7plus_mixed_and_cascade(self):
        self.mixed("tia_portal", "cascade_rename")

    def test_v2_freetag_mixed_and_keep_alias(self):
        self.mixed("inovance_ifa", "keep_hmi_alias")

    def preserved(self, platform, *, changes=(("aaaa", "dddd"),), mode="cascade_rename",
                  action=Action.RENAME_CANDIDATE, problem="", rebuilt=False):
        f = self.f
        b = f.binding = replace(f.binding, plc_platform=platform)
        f.problem = problem
        if platform == "inovance_ifa":
            f.module = "Inovance_EVOs_Ethernet_FreeTag.ui"

        def plc(leaf, typ="Int16", access="RW", note="原注释"):
            path = ("Application.GVL." if platform == "inovance_ifa" else "数据块_1.") + leaf
            return CanonicalTagIR(platform=platform, canonical_key=platform+"::"+path,
                symbolic_path=path, container_name="DB", access=access, external_writable=access=="RW",
                canonical_type=typ, mcgs_kind=2, comment=note, external_visible=True,
                external_accessible=True, db_bit_offset=0, member_order=1)

        def channel(t):
            return HmiChannelSnapshot(canonical_key=t.canonical_key, symbolic_path=t.symbolic_path,
                hmi_channel_path=t.hmi_channel_path, hmi_var_id=t.hmi_var_id, hmi_var_name=t.hmi_var_name,
                canonical_type=t.canonical_type, mcgs_kind=2, rw_dir=2, comment=t.comment, access="RW", references=[])

        self.image = [], [HmiVariableRecord("SYS"+str(j), j, 1, is_system=True) for j in range(5)]
        baseline, items, expected = [], [], []
        for i, leaf in enumerate(("aaaa", "bbbb")):
            t = plc(leaf)
            old = replace(t, hmi_var_id=i+5, hmi_var_name=planned_name(b,t),
                          hmi_channel_path=native_path(b,t), rw_dir=2)
            baseline.append(old)
            self.image[0].append(channel(old))
            self.image[1].append(HmiVariableRecord(old.hmi_var_name, i+5, 2, old.comment,
                                                   bound_channels=(old.hmi_channel_path,)))
            if leaf not in dict(changes):
                expected.append(old.hmi_var_name)
                continue
            t = plc(dict(changes)[leaf], "Float32" if action == Action.UPDATE_TYPE else "Int16",
                    "RO" if action == Action.UPDATE_ACCESS else "RW", "新注释")
            expected.append(planned_name(b,t) if mode == "cascade_rename" else old.hmi_var_name)
            items.append(DiffItem(action=action, item_id=leaf, old_tag=old, new_tag=t, execution_tier="auto_apply",
                                   hmi_var_id=i+5, hmi_var_name=old.hmi_var_name, canonical_key=t.canonical_key,
                                   symbolic_path=t.symbolic_path))

        def importer(binding, additions, modes, row, work, allow_static_cleanup):
            def submit(*, dry_run, backup=None):
                tags = []
                if not dry_run:
                    self.assertEqual(_sha(f.project), backup["source_sha256"])
                    f.events.extend(["import", "compile", "project-save"])
                    for i in additions:
                        name = i.hmi_var_name
                        if rebuilt:
                            self.assertFalse(row["rebind_targets"])
                            pos = len(self.image[1])
                            self.image[1].append(HmiVariableRecord(name, 7, 2))
                        else:
                            ident, pos, kind = row["rebind_targets"][name]
                            self.assertEqual((ident, pos, kind), (expected.index(name)+5,expected.index(name)+5,2))
                        v = self.image[1][pos]
                        self.assertEqual(v.var_name, name)
                        self.assertFalse(v.bound_channels)
                        t = replace(i.new_tag, hmi_var_name=name, hmi_var_id=v.var_id,
                                    hmi_channel_path=i.native_channel_path, rw_dir=2)
                        self.image[0].append(channel(t))
                        self.image[1][pos] = replace(v, comment=t.comment, bound_channels=(t.hmi_channel_path,))
                        tags.append(t)
                    if problem == "row_swap":
                        self.image[1][-2:] = reversed(self.image[1][-2:])
                    f.project.write_bytes(b"import saved")
                return RealExecution(self.image[0], tags, [], [dict(item_id=i.item_id, accepted=True)
                     for i in additions], dict(project_sha256=_sha(f.project), native_compile_verified=not dry_run,
                     errors=0, channel_obj_ids_verified=True, ids_reindexed=False, committed=not dry_run))
            return submit

        f.native.side_effect = importer
        self.plan(*items)
        self.db.save_mappings(b.binding_id,baseline,replace_all=True)
        modes = {} if mode=="cascade_rename" else {i.item_id:mode for i in items}
        result = self.engine.apply(b.binding_id, "private", automatic=not modes,
                                   item_ids=[i.item_id for i in items], rename_modes=modes)
        r = result["receipt"]
        self.assertFalse(r["project_closed"] or r["project_reopened"])
        self.assertTrue(r["channel_obj_ids_verified"] and r["native_compile_verified"])
        if rebuilt:
            self.assertEqual(r["rebuilt_variable_count"], 1)
            self.assertIn("64", r["rebuilt_variables"][0]["reason"])
            self.assertEqual(f.events.count(hot.DELETE),1)
            self.assertNotIn(hot.DETACH,f.events)
            self.assertEqual(self.image[1][-1].var_name, expected[0])
            return
        self.assertFalse(r["ids_reindexed"])
        self.assertEqual([v.var_name for v in self.image[1][5:]], expected)
        self.assertEqual([v.var_id for v in self.image[1][5:]], [5,6])
        table = {t.hmi_var_name: t for t in self.db.list_mappings(b.binding_id)}
        self.assertEqual([table[n].hmi_var_id for n in expected], [5,6])
        self.assertEqual(table[expected[0]].comment,"新注释")
        self.assertEqual(r["reused_variable_count"],len(items))
        self.assertNotIn(hot.DELETE, f.events)
        self.assertEqual(f.events.count(hot.DETACH),1)
        self.assertEqual(f.events.count("import"),1)
        self.assertEqual(len(self.db.list_backups(b.binding_id)),1)
        with patch("engine.core.orchestrator._stu_processes",return_value={}):
            self.engine.rollback(b.binding_id, result["backup_id"])
        self.assertEqual(_sha(f.project), f.original)
        self.assertCountEqual(self.db.list_mappings(b.binding_id),baseline)

    def test_s7_aaaa_becomes_dddd_before_bbbb(self):
        self.preserved("tia_portal")
        self.assertEqual(self.f.events.count(hot.RENAME), 1)

    def test_freetag_aaaa_becomes_dddd_before_bbbb(self):
        self.preserved("inovance_ifa")
        self.assertEqual(self.f.events.count(hot.RENAME), 1)

    def test_freetag_keep_old_alias_no_rename(self):
        self.preserved("inovance_ifa", mode="keep_hmi_alias")
        self.assertNotIn(hot.RENAME,self.f.events)

    def test_s7_same_scalar_type_and_order(self):
        self.preserved("tia_portal", changes=(("aaaa","aaaa"),), action=Action.UPDATE_TYPE)
        self.assertNotIn(hot.RENAME,self.f.events)

    def test_freetag_change_permission_preserves_order(self):
        self.preserved("inovance_ifa", changes=(("aaaa","aaaa"),), action=Action.UPDATE_ACCESS)
        self.assertNotIn(hot.RENAME,self.f.events)

    def test_move_chain_tail_first(self):
        self.preserved("tia_portal", changes=(("aaaa","bbbb"),("bbbb","cccc")))
        self.assertEqual(self.f.events.count(hot.RENAME), 2)

    def test_swap_uses_checked_temporary_name(self):
        self.preserved("inovance_ifa", changes=(("aaaa","bbbb"),("bbbb","aaaa")))
        self.assertEqual(self.f.events.count(hot.RENAME), 3)

    def test_case_only_uses_checked_temporary_name(self):
        self.preserved("tia_portal", changes=(("aaaa","AAAA"),))
        self.assertEqual(self.f.events.count(hot.RENAME), 2)

    def test_long_rename_preserves_identity(self):
        self.preserved("tia_portal", changes=(("aaaa","d"*65),), rebuilt=False)

    def test_cannot_vacate_another_name_by_selecting_partial_chain(self):
        with self.assertRaisesRegex(ValueError,"重名"):
            self.preserved("tia_portal", changes=(("aaaa","bbbb"),))
        self.assertNotIn(hot.DETACH,self.f.events)

    def test_rename_capability_absent_stops_before_detach(self):
        with self.assertRaisesRegex(ValueError,"不支持原地"):
            self.preserved("tia_portal", problem="no_rename")
        self.assertNotIn(hot.DETACH,self.f.events)

    def test_final_jet_rejects_unexpected_reorder(self):
        with self.assertRaisesRegex(RuntimeError,"行顺序"):
            self.preserved("tia_portal", problem="row_swap")
        self.assertEqual(self.f.events.count("import"),1)

    def mixed(self, platform, mode):
        f = self.f
        b = f.binding = replace(f.binding, plc_platform=platform)
        if platform == "inovance_ifa":
            f.module = "Inovance_EVOs_Ethernet_FreeTag.ui"
        features = self.engine.hmi.capabilities_for(b)
        self.assertTrue(features.update and features.change_path and features.delete and features.online_f4)

        def plc(leaf, kind="Bool", access="RW", comment=""):
            path = ("Application.GVL." if platform == "inovance_ifa" else "DB.") + leaf
            return CanonicalTagIR(platform=platform, canonical_key=("ifa::" if platform=="inovance_ifa"
                                  else "tia::") + path, symbolic_path=path, access=access, canonical_type=kind,
                                  external_writable=access=="RW", external_accessible=True, external_visible=True,
                                  mcgs_kind={"Bool":1,"Int16":2,"Float32":2,"String":3}[kind], comment=comment)

        def channel(t):
            return HmiChannelSnapshot(canonical_key=t.canonical_key, symbolic_path=t.symbolic_path,
                hmi_channel_path=t.hmi_channel_path, hmi_var_id=t.hmi_var_id, hmi_var_name=t.hmi_var_name,
                canonical_type=t.canonical_type, mcgs_kind=t.mcgs_kind, rw_dir=2, comment=t.comment,
                access="RW", references=[])

        baseline = []
        self.image = [], [HmiVariableRecord("SYS"+str(i), i, 1, is_system=True) for i in range(5)]
        actions = [
            ("Removed", Action.DELETE, None),
            ("Array[0].int", Action.UPDATE_TYPE, plc("Array[0].int","Int16",comment="温度")),
            ("Array[1].real", Action.UPDATE_TYPE, plc("Array[1].real","Float32")),
            ("OldAlias", Action.RENAME_CANDIDATE, plc("NewAlias")),
            ("Permission", Action.UPDATE_ACCESS, plc("Permission", access="RO")),
            ("Note", Action.UPDATE_METADATA, plc("Note",comment="更新注释")),
            ("Keep", None, None),
            ("Private", Action.VISIBILITY_REVOKED, None),
            ("Orphan", Action.ORPHAN_HMI_VARIABLE, None),
            ("Text", Action.UPDATE_TYPE, plc("Text", "String")),
            ("Grant", Action.UPDATE_ACCESS, plc("Grant", access="RW"))]
        items = []
        for ident,(leaf,action,new) in enumerate(actions, 5):
            src = plc(leaf, access="RO" if leaf == "Grant" else "RW")
            path = "" if action == Action.ORPHAN_HMI_VARIABLE else native_path(b, src)
            old = replace(src, hmi_var_id=ident, hmi_var_name=planned_name(b,src), hmi_channel_path=path, rw_dir=2)
            if path:
                self.image[0].append(channel(old))
                baseline.append(old)
            self.image[1].append(HmiVariableRecord(old.hmi_var_name, ident, old.mcgs_kind,
                                                   bound_channels=(path,) if path else ()))
            if action:
                items.append(DiffItem(action=action, item_id=leaf, old_tag=old, new_tag=new,
                    hmi_var_name=old.hmi_var_name, hmi_var_id=ident, execution_tier="auto_apply",
                    canonical_key=(new or old).canonical_key, symbolic_path=(new or old).symbolic_path))
        added = plc("Added")
        items.append(DiffItem(action=Action.ADD, item_id="fresh", new_tag=added,
             canonical_key=added.canonical_key, symbolic_path=added.symbolic_path,
             hmi_var_name=planned_name(b, added), native_channel_path=native_path(b, added),
             execution_tier="auto_apply"))

        for item in items:
            if item.action not in hot._REIMPORTS:
                continue
            previous = replace(item.old_tag, container_name="DB", db_bit_offset=16, member_order=2)
            following = replace(item.new_tag, container_name="DB", db_bit_offset=16, member_order=2)
            name, path = previous.hmi_var_name, previous.hmi_channel_path
            var = HmiVariableRecord(name,previous.hmi_var_id,1,bound_channels=(path,))
            proof = dict(var_name=name, var_id=var.var_id, is_system=False, device_channels=[path],
                         external_references=[],scan_complete=True,uncovered_areas=[])
            planned, _ = plan_inventory(b, "preview", [previous], [following], [channel(previous)],
                                        [var], {name.casefold(): proof})
            self.assertEqual([(i.action,i.execution_tier) for i in planned.items],
                             [(item.action,"auto_apply")],item.item_id)

        def rpc(op, **kw):
            r = self.rpc(op, **kw)
            if op == "project-save" and f.events.count(op) == 1:
                remap = {v.var_id:i for i,v in enumerate(self.image[1])}
                self.image = ([replace(c, hmi_var_id=remap[c.hmi_var_id]) for c in self.image[0]],
                              [replace(v, var_id=remap[v.var_id]) for v in self.image[1]])
                r.update(ids_reindexed=True, post_save_compile_ran=True, post_save_compile_verified=True,
                         post_save_compile_errors=0, reindexed_variable_count=sum(k!=v for k,v in remap.items()))
            return r

        def importer(binding, additions, modes, row, work, allow_static_cleanup):
            self.assertEqual(len(additions), 7)
            self.assertTrue(all(i.action == Action.ADD and not i.old_tag for i in additions))
            def submit(*, dry_run, backup):
                tags = []
                if not dry_run:
                    self.assertEqual(_sha(f.project), backup["source_sha256"])
                    f.events.extend(["import", "compile", "project-save"])
                    for item in additions:
                        t = item.new_tag
                        reuse = row["rebind_targets"].get(item.hmi_var_name)
                        ident = reuse[0] if reuse else len(self.image[1])
                        path = item.native_channel_path
                        tag = replace(t, hmi_var_name=item.hmi_var_name, hmi_var_id=ident, hmi_channel_path=path, rw_dir=2)
                        self.image[0].append(channel(tag))
                        var = HmiVariableRecord(item.hmi_var_name, ident, t.mcgs_kind, t.comment, bound_channels=(path,))
                        if reuse:
                            self.assertEqual(self.image[1][reuse[1]].var_id, ident)
                            self.image[1][reuse[1]] = var
                        else:
                            self.image[1].append(var)
                        tags.append(tag)
                    f.project.write_bytes(b"added")
                return RealExecution(self.image[0], tags, [], [dict(item_id=i.item_id, accepted=True)
                     for i in additions], dict(project_sha256=_sha(f.project), native_compile_verified=not dry_run,
                     errors=0, channel_obj_ids_verified=True, ids_reindexed=False, committed=not dry_run))
            return submit

        f.native.side_effect = importer
        f.transport.side_effect = rpc
        self.plan(*items)
        self.db.save_mappings(b.binding_id,baseline,replace_all=True)
        modes = {} if mode=="cascade_rename" else {"OldAlias":mode}
        result = self.engine.apply(b.binding_id, "private", automatic=not modes,
                                   item_ids=[i.item_id for i in items], rename_modes=modes)
        self.assertEqual(result["applied_count"], len(items))
        self.assertFalse(result["receipt"]["project_closed"] or result["receipt"]["project_reopened"])
        self.assertEqual(result["receipt"]["reimported_count"], 6)
        self.assertEqual(result["receipt"]["reused_variable_count"], 3)
        self.assertEqual(result["receipt"]["rebuilt_variable_count"], 3)
        steps = [hot.DELETE, hot.DETACH] + ([hot.RENAME] if not modes else []) + ["import", "data-edit"]
        self.assertEqual([k for k in f.events if k in (*steps,"compile","project-save")],
                         [event for step in steps for event in (step,"compile","project-save")])
        tags = self.db.list_mappings(b.binding_id)
        table = {t.symbolic_path.split(".")[-1]:t for t in tags}
        self.assertNotIn("OldAlias",table)
        self.assertEqual(table["NewAlias"].hmi_var_name,planned_name(b,plc(
            "OldAlias" if mode == "keep_hmi_alias" else "NewAlias")))
        self.assertFalse(table["NewAlias"].alias_locked)
        self.assertEqual((table["Note"].hmi_var_id, table["Note"].comment,table["Keep"].hmi_var_id),(7,"更新注释",8))
        self.assertEqual([table[name].hmi_var_id for name in ("NewAlias","Permission","Grant")], [5,6,9])
        self.assertEqual((table["int"].canonical_type,table["real"].canonical_type),("Int16","Float32"))
        self.assertEqual((table["Grant"].access,table["Permission"].access),("RW","RO"))
        want = [i.new_tag for i in items if i.new_tag]+[plc("Keep")]
        self.assertFalse(build_plan(tags,want,self.image[0],binding=b).items)
        self.assertFalse(plan_inventory(b,"repeat",tags,want,*self.image,{})[0].items)
        self.assertEqual(len(self.db.list_backups(b.binding_id)),1)
        with patch("engine.core.orchestrator._stu_processes",return_value={}):
            self.engine.rollback(b.binding_id, result["backup_id"])
        self.assertEqual(_sha(f.project), f.original)
        self.assertCountEqual(self.db.list_mappings(b.binding_id),baseline)

    def test_preview_cache_and_sidecar_rotation(self):
        f = self.f
        self.plan(self.remove)
        for _ in range(2):
            pre = self.engine.apply(f.binding.binding_id, "private", dry_run=True)
            self.assertEqual(pre["applied_count"], 1)
            self.assertNotIn(hot.DELETE, f.events)
        self.assertEqual(f.events.count("capabilities"), 1)
        submit = self.engine._executor(f.binding, [self.remove], {}, f.row, False)
        submit()
        backup = create_backup(f.project, f.root / "original")
        f.project.with_suffix(".MCS.bak").write_bytes(f.project.read_bytes())
        self.assertTrue(submit(dry_run=False, backup=backup).receipt["native_compile_verified"])

    def test_manual_reference_cannot_force_delete(self):
        for kind in ("declared", "consumer", "static_consumer"):
            self.f.problem = kind
            item = replace(self.remove, hmi_references=["画面1.温度计"] if kind == "declared" else [])
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "画面/策略.*保存并关闭"):
                self.engine._executor(self.f.binding, [item], {}, self.f.row, False)()
        self.assertNotIn(hot.DELETE, self.f.events)

    def test_foreign_and_protected_blocked(self):
        for n in ("InputSTime", "InputETime", "InputUser1", "InputUser2", "设备0_通讯状态"):
            self.assertIsNone(hot.check_selection([self.deletion(n, 2)]))
        for n in ("$内置", "$通信状态"):
            with self.assertRaises(ValueError):
                hot.check_selection([self.deletion(n, 2)])
        self.f.problem = "foreign"
        with self.assertRaises(ValueError):
            self.commit(self.remove, manual=True)
        self.assertNotIn(hot.DELETE, self.f.events)

    def test_f4_no_save_and_no_second_submission(self):
        f = self.f
        f.problem = "F4"
        with self.assertRaisesRegex(RuntimeError, "F4.*禁止保存"):
            self.commit(self.remove)
        self.assertNotIn("project-save", f.events)
        self.assertEqual(_sha(f.project), f.original)
        with self.assertRaises(ValueError):
            self.engine.apply(f.binding.binding_id, "private")
        self.assertEqual(f.events.count(hot.DELETE), 1)
        self.assertEqual(len(self.db.list_mappings(f.binding.binding_id)), 1)

    def test_middle_delete_in_contiguous_catalog_is_blocked_before_send(self):
        f = self.f
        self.image = ([], [])
        for index in range(16):
            name = "Old" if index == 12 else f"Keep{index}"
            self.image = f.join(self.image, f.entry(name, index, orphan=index < 5))
        with patch.object(hot, "is_verified_v2", return_value=False), self.assertRaisesRegex(ValueError, "绑定错位.*离线"):
            self.commit(self.deletion("Old", 12))
        self.assertFalse({hot.DELETE, "compile", "project-save"}.intersection(f.events))
        self.assertEqual(_sha(f.project), f.original)
        image = (hot._identities(self.image[0]), {}, [])
        hot._guard_dense_ids(f.binding, image, {12, 13, 14, 15}, True)
        hot._guard_dense_ids(f.binding, image, {12}, False)
        hot._guard_dense_ids(replace(f.binding, plc_platform="inovance_ifa"), image, {12}, True)

    def test_f4_renumbered_survivor_never_saved_or_retried(self):
        f = self.f
        f.problem = "reindex"
        with self.assertRaisesRegex(RuntimeError, "保存前.*编号改变.*禁止重放"):
            self.commit(self.remove)
        self.assertNotIn("project-save", f.events)
        self.assertEqual(_sha(f.project), f.original)
        with self.assertRaises(ValueError):
            self.engine.apply(f.binding.binding_id, "private")
        self.assertEqual(f.events.count(hot.DELETE), 1)

    def test_unknown_failures_no_retry(self):
        f = self.f
        for problem in ("timeout", "partial", "closed", "wrong_removal", "dirty_save", "drift"):
            with self.subTest(problem=problem):
                f.events.clear()
                f.problem = problem
                self.image = f.join(f.entry("Old", 2), f.entry("Keep", 7))
                f.project.write_bytes(b"before")
                submit = self.engine._executor(f.binding, [self.remove], {}, dict(f.row), False)
                submit()
                backup = create_backup(f.project, f.root / "backup")
                for _ in range(2):
                    with self.assertRaisesRegex((ValueError, RuntimeError), "禁止重放"):
                        submit(dry_run=False, backup=backup)
                self.assertEqual(f.events.count(hot.DELETE), 1)
                if problem not in ("dirty_save", "drift"):
                    self.assertNotIn("compile", f.events)

    def test_same_pid_upgrade_and_committed_private_pin(self):
        f = self.f
        self.switch = True
        f.connection.write_text(json.dumps(self.doc("d"*64)), encoding="utf-8")
        prior = f.connection.read_bytes()
        with patch.object(caps, "_prepare", return_value=self.doc()) as prepare:
            self.commit(self.remove, manual=True)
        prepare.assert_called_once()
        self.assertEqual(f.connection.read_bytes(), prior)
        self.assertEqual(f.events.count("capabilities"), 2)
        entry, = self.db.list_backups(f.binding.binding_id)
        saved = Path(entry["backup_path"]).with_name("stu_connection.json")
        self.assertEqual(json.loads(saved.read_bytes())["active_engine"]["sha256"], caps.ENGINE_SHA256)

    def test_mixed_rejects_deferred_add_before_deleting(self):
        f = self.f
        add = replace(f.add, item_id="add")
        f.native.side_effect = lambda *a: lambda **kw: RealExecution([], [], [],
            [dict(item_id="add", accepted=True)], dict(preflight_passed=False))
        with self.assertRaisesRegex(ValueError, "预检未通过"):
            self.commit(self.remove, add)
        self.assertNotIn(hot.DELETE, f.events)
        self.assertEqual(_sha(f.project), f.original)

    def test_mixed_add_and_comment(self):
        f = self.f
        f.problem = "rotate"
        add = replace(f.add, item_id="add", canonical_key="tia::New",
                      new_tag=replace(f.add.new_tag, canonical_key="tia::New", mcgs_kind=1, comment="创建"))
        item = self.deletion("Keep", 7)
        edit = replace(item, action=Action.UPDATE_METADATA, new_tag=replace(item.old_tag, comment="改备注"))
        def added(binding, items, modes, row, work, allow_static_cleanup):
            self.assertEqual([i.action for i in items], [Action.ADD])
            def submit(*, dry_run, backup):
                self.assertEqual(_sha(f.project), row["snapshot_sha256"])
                if not dry_run:
                    self.assertEqual(backup["source_sha256"], _sha(f.project))
                    self.image = f.join(self.image, f.entry("New", 25, comment="创建"))
                    f.project.write_bytes(b"added")
                    f.events.append("import")
                return RealExecution(self.image[0], [replace(add.new_tag, hmi_channel_path="DB.New",
                    hmi_var_id=25, hmi_var_name="New")], [], [dict(item_id="add", accepted=True)],
                    dict(project_sha256=_sha(f.project), committed=not dry_run, native_compile_verified=not dry_run))
            return submit
        f.native.side_effect = added
        result = self.commit(self.remove, add, edit)
        self.assertEqual(result["applied_count"], 3)
        self.assertEqual(len(self.db.list_backups(f.binding.binding_id)), 1)
        record, = self.db.list_backups(f.binding.binding_id)
        record = self.db.get_backup(f.binding.binding_id, record["backup_id"])
        self.assertTrue(verified_delete_checkpoint(f.project, record, sidecar_digest(f.project)))
        self.assertFalse(verified_delete_checkpoint(f.project, record, "a" * 64))
        self.assertEqual([k for k in f.events if k in (hot.DELETE, "compile", "project-save", "import", "data-edit")],
            [hot.DELETE, "compile", "project-save", "import", "data-edit", "compile", "project-save"])
        self.assertEqual({t.hmi_var_name:t.comment for t in self.db.list_mappings(f.binding.binding_id)},
                         {"New":"创建", "Keep":"改备注"})
