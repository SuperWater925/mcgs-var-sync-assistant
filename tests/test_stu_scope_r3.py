"""Detached Stu scope checks from XML and binary archives through the ledger."""
from contextlib import chdir
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engine.adapters.hmi import mcgs_stu_batch as batch, stu_inventory
from engine.adapters.hmi import mcgs_stu_cleanup as cleanup
from engine.adapters.plc.simaticml import SimaticML
from engine.core.diff_engine import build_plan
from engine.core.hmi_reference_scanner import VariableReferenceReport
from engine.core.registry_db import RegistryDB
from engine.core.reconciler import ReconcileAction, ReconcilePlan, reconcile
from engine.core.unified import plan_inventory
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction as Action, DiffItem
from tests import test_stu_archive_v013 as wire


def setUpModule():
    wire.setUpModule()
    global w, codec
    w, codec = wire.w, wire.codec


def tree(*, roots=(("A", "Line"), ("B", "Line.Blocks")), units=(), folder=()):
    types = [w.structure("ROOT", *(w.member(alias, cpu) for cpu, alias in roots)),
             codec.SymbolType(0, 0, "Bool", "", 1, 2)]
    for cpu, alias in roots:
        types.append(w.structure(cpu, w.member("Blocks", cpu + "_group")))
        nodes = units or (None,)
        if units:
            types.append(w.structure(cpu + "_group", *(w.member(u, cpu + u) for u in units)))
        for unit in nodes:
            base = cpu + (unit or "")
            parent = base if unit else cpu + "_group"
            for i, part in enumerate(folder):
                name = base + "_folder" + str(i)
                types.append(w.structure(parent, w.member(part, name)))
                parent = name
            types.extend((w.structure(parent, w.member("DB", base + "_DB")),
                          w.structure(base + "_DB", w.member("X", "Bool"), w.member("Y", "Bool"),
                                      w.member("Levels", base + "_array")),
                          codec.SymbolType(1, 19, base + "_array", "", 1, 2, "Bool", ((-1, 0),))))
    return codec.SymbolTree("ROOT", tuple(types))


def make_archive(model, *paths, shared=False, cpu="A"):
    wd, od = wire.fixture(*paths, shared=shared)
    doc = codec.checked_archive(wd)
    doc.device.driver.tree = model
    doc.device.driver.project_list = tuple(codec.SymbolProject(m.type_name, 1) for m in codec.plc_roots(model))
    doc.device.channels = tuple(replace(c, is_array_elem="[" in c.plc_tag.value) for c in doc.device.channels)
    return cleanup._Archive(doc.encode(), od, dict(driver=cleanup.S7, device="", cpu=cpu),
                            wire.native, codec, wire.ft)


def symbol(name):
    return CanonicalTagIR(canonical_key="tia::DB." + name, symbolic_path="DB." + name,
                          container_kind="global_db", container_name="DB", symbol_parts=["DB", name],
                          canonical_type="Bool", mcgs_kind=1, access="RW", db_number=5,
                          external_visible=True, external_accessible=True, external_writable=True)


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "synthetic.MCS"
        self.path.write_bytes(b"detached")
        self.sha = wire.digest(self.path.read_bytes())
        self.binding = BindingConfig(hmi_mode="offline_mcs", plc_cpu="A", hmi_device="设备测试",
                                     hmi_project_path=str(self.path), hmi_options={"device_row": 7})
        self.db = RegistryDB(self.root / "ledger.sqlite")
        self.addCleanup(self.db.close)
        self.db.save_binding(self.binding)

    def read_archive(self, archive, *, cpu, tags=None):
        export = wire.DetachedExport(archive.wd, archive.od, self.sha)

        def run(command, *, cwd, payload):
            with chdir(cwd), patch("engine.adapters.hmi.jet_inventory.JetInventory", return_value=export):
                result = cleanup._run_archive(json.loads(payload), wire.SCRIPTS.parent, wire.native, codec, wire.ft)
            return json.loads(json.dumps(result))

        reader = cleanup.McgsStuCleanupBridge(work_root=self.root)
        with patch.object(cleanup, "_run", side_effect=run):
            return reader.read_offline(replace(self.binding, plc_cpu=cpu), plc_tags=tags)

    def standalone(self, archive, tags, *, indexed=True, binding=True, empty_bound=False):
        cpu = archive.root_owners.get(archive.selected_root, "")
        inventory = self.read_archive(archive, cpu=cpu, tags=tags if indexed else None)
        channels, (var,) = inventory.channels, inventory.variables
        self.refs = {var.var_name.casefold(): dict(var_id=19, var_name=var.var_name, is_system=False,
                     project_sha256=self.sha, device_channels=list(var.bound_channels),
                     scan_complete=True, uncovered_areas=[], external_references=[])}
        if empty_bound:
            var = replace(var, bound_channels=())
        plan = reconcile(tags, channels, [var], self.refs, binding=self.binding if binding else None)
        self.auto = [i for i in plan.items if i.execution_tier == "auto_apply"]
        self.inputs = (channels, var)
        return ReconcilePlan.from_json(plan.to_json())

    def inspect(self, archive, commands):
        with patch.object(archive, "references", return_value=self.refs):
            return cleanup._inspect_operations(archive, None, None,
                dict(operations=json.loads(json.dumps(commands)), sha=self.sha, cpu=self.binding.plc_cpu))

    def assert_preserved(self, archive, plan):
        self.assertFalse(any(i.approved_channel_paths for i in plan.items))
        self.assertFalse(any(i.action in (ReconcileAction.PLC_DELETED_CHANNEL,
                         ReconcileAction.ORPHAN_HMI_VARIABLE) for i in self.auto))
        wd, od, proof = archive.project([], None)
        self.assertEqual(proof["removed_paths"], [])
        self.assertEqual((wd, od), (archive.wd, archive.od))
        self.assertEqual([c.encode() for c in codec.checked_archive(wd).device.channels],
                         [c.encode() for c in archive.channels])

    def test_f3_a_unindexed_live_y_and_indexed_control(self):
        paths = ("Line.Blocks.DB.X", "Line.Blocks.DB.Y")
        for indexed in (False, True):
            with self.subTest(indexed=indexed):
                doc = make_archive(tree(), *paths, shared=True)
                plan = self.standalone(doc, [symbol("Y")], indexed=indexed)
                self.assert_preserved(doc, plan)
                self.assertFalse(self.auto)
                self.assertEqual([i.channel.hmi_channel_path for i in plan.items
                                  if i.action == ReconcileAction.MATCHED], [paths[1]] if indexed else [])
                channels, var = self.inputs
                forged = cleanup.ReconcileItem(ReconcileAction.PLC_DELETED_CHANNEL, variable=var,
                    channel=channels[0], cleanup_mode=cleanup.DELETE, approved_channel_paths=paths)
                for grants in (None, {forged.item_id: paths}):
                    with self.assertRaises(ValueError):
                        cleanup.McgsStuCleanupBridge._prepare([forged], self.refs, self.sha, {},
                            manual_item_ids={forged.item_id}, approved_by_item=grants)
                op = dict(mode=cleanup.DELETE, variable=var, channel=channels[0], manual=True,
                          approved_channel_paths=paths)
                with self.assertRaises(ValueError):
                    doc.project([op], None)
                if not indexed:
                    with self.assertRaises(ValueError):
                        doc.project([dict(op, missing_channel_paths=paths)], None)
                self.assertEqual(doc.encode(), doc.wd)

    def test_f3_a_stale_empty_index_cannot_prove_y_missing_from_current_export(self):
        doc = make_archive(tree(), "Line.Blocks.DB.X", "Line.Blocks.DB.Y", shared=True)
        self.standalone(doc, [])
        channels, var = self.inputs
        plan = reconcile([symbol("Y")], channels, [var], self.refs, binding=self.binding)
        self.auto = [i for i in plan.items if i.execution_tier == "auto_apply"]
        self.assert_preserved(doc, plan)
        self.assertFalse(self.auto)

    def test_f3_a_single_b_alias_a_missing_or_wrong_binding_never_grants(self):
        paths = ("A.Blocks.DB.X", "A.Blocks.DB.Y")
        for binding in (False, True):
            with self.subTest(binding=binding):
                doc = make_archive(tree(roots=(("B", "A"),)), *paths, cpu="B", shared=True)
                plan = self.standalone(doc, [], binding=binding)
                self.assert_preserved(doc, plan)
                channels, var = self.inputs
                forged = cleanup.ReconcileItem(ReconcileAction.PLC_DELETED_CHANNEL, variable=var,
                    channel=channels[0], cleanup_mode=cleanup.DELETE, approved_channel_paths=paths,
                    missing_channel_paths=paths)
                cmds = cleanup.McgsStuCleanupBridge._prepare([forged], self.refs, self.sha, {})
                with self.assertRaisesRegex(ValueError, "CPU"):
                    self.inspect(doc, cmds)
                unresolved = make_archive(tree(roots=(("B", "A"),)), *paths, cpu="", shared=True)
                with self.assertRaises(ValueError):
                    unresolved.project([dict(mode=cleanup.DELETE, variable=var, manual=True,
                        channel=channels[0], approved_channel_paths=paths, missing_channel_paths=paths)], None)
                self.assertEqual(unresolved.encode(), doc.wd)
                self.assertEqual(doc.encode(), doc.wd)

    def test_f3_a_verified_empty_manifest_can_retire_both_selected_channels(self):
        paths = ("Line.Blocks.DB.X", "Line.Blocks.DB.Y")
        doc = make_archive(tree(), *paths, shared=True)
        plan = self.standalone(doc, [])
        self.assertEqual(self.auto, plan.items)
        item, = plan.items
        self.assertEqual(item.approved_channel_paths, paths)
        commands = cleanup.McgsStuCleanupBridge._prepare(plan.items, self.refs, self.sha, {})
        wd, od, proof = doc.project(self.inspect(doc, commands), None)
        self.assertEqual(proof["removed_paths"], list(paths))
        self.assertFalse(codec.checked_archive(wd).device.channels)
        self.assertFalse(codec.checked_objdata(od)[1])

    def revoked_group(self):
        paths = tuple("Line.Blocks.Unit.Group.DB." + name for name in "XY")
        doc = make_archive(tree(units=("Unit",), folder=("Group",)), *paths, shared=True)
        tags = [replace(symbol(n), unit_name="Unit", folder_path=["Group"], symbolic_path="Unit/DB." + n,
                        canonical_key="tia::Unit/DB." + n, external_visible=n != "X",
                        external_accessible=n != "Y", content_hash="") for n in "XY"]
        return doc, tags, paths

    def test_f3_y_per_path_revocation_round_trip_through_real_projection(self):
        doc, tags, paths = self.revoked_group()
        plan = self.standalone(doc, tags)
        item, = plan.items
        self.assertEqual(plan.items, self.auto)
        self.assertEqual(item.approved_channel_paths, paths)
        commands = cleanup.McgsStuCleanupBridge._prepare(plan.items, self.refs, self.sha, {})
        wd, od, proof = doc.project(self.inspect(doc, commands), None)
        self.assertEqual(proof["removed_paths"], list(paths))
        self.assertFalse(codec.checked_archive(wd).device.channels)
        self.assertFalse(codec.checked_objdata(od)[1])

    def test_f3_y_no_bound_inventory_or_live_peer_never_grants(self):
        doc, tags, _ = self.revoked_group()
        for empty in (True, False):
            active = tags if empty else [tags[0], replace(tags[1], external_accessible=True)]
            with self.subTest(empty=empty):
                self.assert_preserved(doc, self.standalone(doc, active, empty_bound=empty))

    def test_f3_y_one_missing_one_revoked_keeps_separate_proofs_in_either_order(self):
        x, y = "Line.Blocks.DB.X", "Line.Blocks.DB.Y"
        revoked = replace(symbol("Y"), external_visible=False, content_hash="")
        for paths in ((x, y), (y, x)):
            doc = make_archive(tree(), *paths, shared=True)
            plan = self.standalone(doc, [revoked])
            item, = plan.items
            self.assertEqual(self.auto, plan.items)
            self.assertEqual(item.missing_channel_paths, (x,))
            self.assertEqual(item.revoked_by_path, {y: revoked})
            command, = cleanup.McgsStuCleanupBridge._prepare([item], self.refs, self.sha, {})
            with self.assertRaises(ValueError):
                self.inspect(doc, [dict(command, missing_channel_paths=(x, y))])
            wd, od, proof = doc.project(self.inspect(doc, [command]), None)
            self.assertEqual(proof["removed_paths"], [x, y])
            self.assertFalse(codec.checked_archive(wd).device.channels)
            self.assertFalse(codec.checked_objdata(od)[1])

    def test_f3_y_unified_auto_subset_rechecks_xml_and_rejects_live_peer(self):
        root = self.root / "raw"
        (root / "db").mkdir(parents=True)
        stamp = "2026-12-11T08:50:00Z"
        self.binding.plc_project_path = str(self.root / "synthetic.ap21")

        def export(access):
            data = f"""<Document><DocumentInfo><ExportSetting>WithDefaults</ExportSetting></DocumentInfo>
            <SW.Blocks.GlobalDB Name="DB" Number="5"><AttributeList><Interface><Sections><Section Name="Static">
            <Member Name="X" Datatype="Bool" ExternalVisible="false" ExternalAccessible="true" ExternalWritable="true"/>
            <Member Name="Y" Datatype="Bool" ExternalAccessible="{access}" ExternalVisible="true" ExternalWritable="true"/>
            </Section></Sections></Interface></AttributeList></SW.Blocks.GlobalDB></Document>""".encode()
            (root / "db/DB.xml").write_bytes(data)
            capture = dict(ok=True, schema="tia-openness-collector/v1", command="export",
                access_mode="attach", cpu_name="A", raw_root=str(root),
                project=dict(path=self.binding.plc_project_path, tia_major_version=21, process_id=123,
                             saved_last_modified_utc=stamp, is_modified=False),
                capture=dict(saved_revision_stable=True, save_state_known=True, preview_only=False, complete=True,
                             db_inventory=["DB"], tag_table_inventory=[], udt_inventory=[]),
                cache_index={"db/DB.xml": dict(name="Unit/DB", source_name="DB", collection="db", unit_name="Unit",
                              folder_path=["Group"], modified_utc=stamp, sha256=wire.digest(data))})
            (root / "collector_receipt.json").write_text(json.dumps(capture), encoding="utf8")
            return SimaticML().read(root, capture, {})[0]

        doc, _, paths = self.revoked_group()
        tags = export("false")
        plan, adopted = self.scan(doc, tags)
        self.assertFalse(adopted)
        item, = [DiffItem.from_dict(i.to_dict()) for i in plan.items if i.execution_tier == "auto_apply"]
        self.assertEqual(item.action, Action.VISIBILITY_REVOKED)
        self.assertEqual(item.approved_channel_paths, paths)
        self.standalone(doc, tags)
        inventory = self.read_archive(doc, cpu="A")
        inventory.reference_map = self.refs
        reader = cleanup.McgsStuCleanupBridge(work_root=self.root)

        def project(binding, target, commands, sha, *args, mixed, **kwargs):
            req = json.loads(json.dumps(dict(operations=commands, sha=sha, cpu=binding.plc_cpu, mixed=mixed)))
            with patch.object(doc, "references", return_value=self.refs):
                ops = cleanup._inspect_operations(doc, None, None, req)
            self.assertEqual({p: t.symbolic_path for p, t in ops[0]["revoked_by_path"].items()},
                             dict(zip(paths, ("Unit/DB.X", "Unit/DB.Y"))))
            return doc.project(ops, None)

        def execute():
            with patch.object(reader, "_commit", side_effect=project):
                return reader.execute_mixed(self.binding, [item], inventory=inventory,
                    reference_map=self.refs, expected_sha256=self.sha, raw_root=root)

        live, _ = self.scan(doc, export("true"))
        self.assertFalse(any(i.approved_channel_paths for i in live.items))
        with self.assertRaises(ValueError):
            execute()
        self.assertEqual(doc.encode(), doc.wd)
        export("false")
        wd, od, proof = execute()
        self.assertEqual(proof["removed_paths"], list(paths))
        self.assertFalse(codec.checked_archive(wd).device.channels)
        self.assertFalse(codec.checked_objdata(od)[1])

    def test_f3_y_forged_path_proofs_fail_child_and_projection_independently(self):
        doc, tags, (x, y) = self.revoked_group()
        plan = self.standalone(doc, tags)
        cmd, = cleanup.McgsStuCleanupBridge._prepare(plan.items, self.refs, self.sha, {})
        op, = self.inspect(doc, [cmd])
        for evidence in ({}, {x: tags[0]}, {x: tags[0], y: tags[0]}, {x: tags[1], y: tags[0]},
                         {x: tags[0], y: replace(tags[0], symbol_parts=tags[1].symbol_parts)},
                         {x: tags[0], y: replace(tags[1], external_accessible=True)},
                         {x: tags[0], y: replace(tags[1], eligibility="pending_validation")},
                         {x: tags[0], y: replace(tags[1], folder_path=["Other"])},
                         {x: tags[0], y: tags[1], "unknown": tags[0]}):
            with self.subTest(keys=list(evidence)):
                payload = {p: t.to_dict() for p, t in evidence.items()}
                with self.assertRaises(ValueError):
                    self.inspect(doc, [dict(cmd, manual=True, revoked_by_path=payload)])
                with self.assertRaises(ValueError):
                    doc.project([dict(op, manual=True, revoked_by_path=evidence)], None)
                self.assertEqual(doc.encode(), doc.wd)

    def scan(self, archive, tags, history=()):
        export = wire.DetachedExport(archive.wd, archive.od, self.sha)
        refs = {}
        for obj in archive.objects:
            var = archive.variable(obj)
            refs[var.var_name.casefold()] = VariableReferenceReport(
                var.var_name, var.var_id, False, var.bound_channels, (), True)

        def run(command, *, cwd, payload):
            with chdir(cwd), patch("engine.adapters.hmi.jet_inventory.JetInventory", return_value=export):
                result = cleanup._run_archive(json.loads(payload), wire.SCRIPTS.parent, wire.native, codec, wire.ft)
            return json.loads(json.dumps(result))

        with patch.object(cleanup, "_run", side_effect=run), patch.object(
                wire.bridge, "_verify_stu_project", side_effect=lambda b: b), patch.object(
                stu_inventory, "_references", return_value=refs):
            self.channels, variables, proofs = stu_inventory.snapshot_full(
                self.binding, None, tags, self.sha, self.root, baseline=history)
        self.refresh = []
        return plan_inventory(self.binding, "test", history, tags, self.channels, variables, proofs,
                              refresh=self.refresh)

    def table_archive(self, members="XY", *, unit=None, table="Table1"):
        types = [w.structure("ROOT", w.member("Line", "A")),
                 w.structure("A", w.member("Tags", "Tables")),
                 codec.SymbolType(0, 0, "Bool", "", 1, 2),
                 w.structure("Signals", w.member("X", "Bool"), w.member("Y", "Bool"))]
        if unit:
            types.append(w.structure("Tables", w.member(unit, "Scoped")))
        types.append(w.structure("Scoped" if unit else "Tables", w.member(table, "Signals")))
        prefix = "Line.Tags." + (unit + "." if unit else "") + table + "."
        return make_archive(codec.SymbolTree("ROOT", tuple(types)),
                            *(prefix + name for name in members), shared=True)

    def table_export(self, table, members="XY", *, unit=None, revoked=False):
        root = self.root / "raw"
        (root / "tag_tables").mkdir(parents=True, exist_ok=True)
        self.binding.plc_project_path = str(self.root / "synthetic.ap21")
        stamp = "2026-12-11T08:50:00Z"
        body = "".join(f'<SW.Tags.PlcTag Name="{name}" DataTypeName="Bool" '
                       f'LogicalAddress="%M0.{"XYZ".index(name)}" ExternalAccessible="true" '
                       f'ExternalVisible="{str(not revoked).lower()}" ExternalWritable="true"/>'
                       for name in members)
        data = (f'<Document><DocumentInfo><ExportSetting>WithDefaults</ExportSetting></DocumentInfo>'
                f'<SW.Tags.PlcTagTable Name="{table}"><ObjectList>{body}</ObjectList>'
                f'</SW.Tags.PlcTagTable></Document>').encode()
        rel = "tag_tables/opaque.xml"
        (root / rel).write_bytes(data)
        record = dict(name=(unit + "/" if unit else "") + table, source_name=table, unit_name=unit,
                      collection="tag_tables", modified_utc=stamp, sha256=wire.digest(data))
        receipt = dict(ok=True, schema="tia-openness-collector/v1", command="export",
            access_mode="attach", cpu_name="A", raw_root=str(root), cache_index={rel: record},
            project=dict(path=self.binding.plc_project_path, tia_major_version=21, process_id=123,
                         saved_last_modified_utc=stamp, is_modified=False),
            capture=dict(saved_revision_stable=True, save_state_known=True, preview_only=False,
                         complete=True, db_inventory=[], tag_table_inventory=[table], udt_inventory=[]))
        (root / "collector_receipt.json").write_text(json.dumps(receipt), encoding="utf8")
        tags, _, _, warnings = SimaticML().read(root, receipt, {})
        self.assertFalse(warnings)
        self.assertEqual([(t.canonical_key, t.container_name, t.logical_address, t.canonical_type) for t in tags],
            [("tia::" + (unit + "/" if unit else "") + n, table, "%M0." + str("XYZ".index(n)), "Bool")
             for n in members])
        if not revoked:
            self.assertTrue(all(t.access == "RW" and t.eligibility == "eligible" for t in tags))
        return tags

    def table_history(self):
        from types import SimpleNamespace
        from engine.core.orchestrator import Orchestrator

        tags = self.table_export("Table1")
        bid = self.binding.binding_id
        for members in ("X", "XY"):
            tracked = self.db.list_mappings(bid)
            _, additions = self.scan(self.table_archive(members), tags, tracked)
            self.assertEqual([t.symbolic_path for t in additions], [members[-1]])
            Orchestrator._refresh_matches(SimpleNamespace(db=self.db), bid, tracked, additions)
        other = RegistryDB(self.db.path)
        try:
            rows = other.list_mappings(bid)
        finally:
            other.close()
        self.assertCountEqual([(t.hmi_channel_path, t.hmi_var_id) for t in rows],
                              [("Line.Tags.Table1." + n, 19) for n in "XY"])
        return rows

    def project_table_selection(self, doc, item):
        inventory = self.read_archive(doc, cpu="A")
        inventory.reference_map = self.refs
        reader = cleanup.McgsStuCleanupBridge(work_root=self.root)

        def project(binding, target, commands, sha, *args, mixed, **kwargs):
            req = json.loads(json.dumps(dict(operations=commands, sha=sha, cpu=binding.plc_cpu, mixed=mixed)))
            with patch.object(doc, "references", return_value=self.refs):
                ops = cleanup._inspect_operations(doc, None, None, req)
            return doc.project(ops, None)

        with patch.object(reader, "_commit", side_effect=project):
            return reader.execute_mixed(self.binding, [DiffItem.from_dict(item.to_dict())], inventory=inventory,
                reference_map=self.refs, expected_sha256=self.sha, raw_root=self.root / "raw")

    def test_a1_table_move_live_xy_or_only_y_blocks_shared_retirement(self):
        history = self.table_history()
        for members in ("XY", "Y"):
            tags = self.table_export("Table2", members)
            doc = self.table_archive()
            with self.subTest(members=members, mode="standalone"):
                plan = self.standalone(doc, tags)
                self.assert_preserved(doc, plan)
                self.assertFalse(self.auto)
                self.assertFalse(any(i.action == ReconcileAction.MATCHED for i in plan.items))
            for prior in ([], history):
                with self.subTest(members=members, tracked=bool(prior)):
                    plan, adopted = self.scan(doc, tags, prior)
                    self.assertFalse(adopted)
                    self.assertFalse(self.refresh)
                    self.assertTrue(any(i.action == Action.CONFLICT_HMI_DRIFT for i in plan.items))
                    auto = [i for i in plan.items if i.execution_tier == "auto_apply"]
                    wd, od, proof = self.project_table_selection(doc, auto[0]) if auto else doc.project([], None)
                    self.assertEqual(proof["removed_paths"], [])
                    self.assertEqual((wd, od), (doc.wd, doc.od))
                    self.assertEqual(len(codec.checked_archive(wd).device.channels), 2)
                    self.assertEqual([o.id for o in codec.checked_objdata(od)[1]], [19])
                    self.assertFalse(any(i.approved_channel_paths for i in plan.items))
                    self.assertFalse(auto)

    def test_a1_replayed_auto_subset_rechecks_moved_table_before_projection(self):
        history = self.table_history()
        doc = self.table_archive()
        empty = self.table_export("Table2", "")
        self.standalone(doc, empty)
        retired, _ = self.scan(doc, empty, history)
        item, = [i for i in retired.items if i.execution_tier == "auto_apply"]
        self.assertEqual(item.action, Action.DELETE)
        self.assertEqual(item.approved_channel_paths, tuple(doc.by_path))
        for members in ("XY", "Y"):
            with self.subTest(members=members):
                self.table_export("Table2", members)
                current = self.table_archive()
                with self.assertRaisesRegex(ValueError, "退役|存活"):
                    self.project_table_selection(current, item)
                self.assertEqual(current.encode(), doc.wd)
                self.assertEqual(current.od, doc.od)
        self.table_export("Table2", "")
        wd, od, proof = self.project_table_selection(doc, item)
        self.assertEqual(proof["removed_paths"], list(doc.by_path))
        self.assertFalse(codec.checked_archive(wd).device.channels)
        self.assertFalse(codec.checked_objdata(od)[1])

    def test_a1_unchanged_table_matches_both_and_exact_revocation_can_retire(self):
        history = self.table_history()
        doc = self.table_archive()
        exact = self.table_export("Table1")
        plan = self.standalone(doc, exact)
        self.assertEqual([i.action for i in plan.items], [ReconcileAction.MATCHED] * 2)
        self.assert_preserved(doc, plan)
        self.assertFalse(self.scan(doc, exact, history)[0].items)
        revoked = self.table_export("Table1", revoked=True)
        plan, _ = self.scan(doc, revoked, history)
        item, = [i for i in plan.items if i.execution_tier == "auto_apply"]
        self.assertEqual(item.action, Action.VISIBILITY_REVOKED)
        wd, od, proof = self.project_table_selection(doc, item)
        self.assertEqual(proof["removed_paths"], list(doc.by_path))
        self.assertFalse(codec.checked_archive(wd).device.channels)
        self.assertFalse(codec.checked_objdata(od)[1])

    def test_a1_table_move_does_not_merge_units(self):
        for unit in ("UnitA", "UnitB"):
            with self.subTest(unit=unit):
                doc = self.table_archive(unit="UnitA")
                moved = self.table_export("Table2", "Y", unit=unit)
                plan = self.standalone(doc, moved)
                self.assert_preserved(doc, plan)
                self.assertFalse(any(i.action == ReconcileAction.MATCHED for i in plan.items))
                unified, adopted = self.scan(doc, moved)
                self.assertFalse(adopted)
                conflicts = {key for c in self.channels for key in getattr(c, "disputed_table_keys", ())}
                self.assertEqual(conflicts, {"tia::unita/y"} if unit == "UnitA" else set())
                self.assertFalse(any(i.approved_channel_paths for i in unified.items))
                if unit == "UnitA":
                    self.assertFalse([i.action for i in unified.items if i.execution_tier == "auto_apply"])
        # A different software unit's declaration cannot be the former global member.
        doc = self.table_archive()
        tags = self.table_export("Table2", "Y", unit="UnitB")
        self.standalone(doc, tags)
        plan, _ = self.scan(doc, tags)
        item, = [i for i in plan.items if i.action == Action.DELETE and i.execution_tier == "auto_apply"]
        wd, od, proof = self.project_table_selection(doc, item)
        self.assertEqual(proof["removed_paths"], list(doc.by_path))
        self.assertFalse(codec.checked_archive(wd).device.channels)
        self.assertFalse(codec.checked_objdata(od)[1])

    def test_a1_moved_y_is_not_authority_to_adopt_or_to_block_unrelated_z(self):
        history = self.table_history()
        doc = self.table_archive()
        tags = self.table_export("Table2", "YZ")
        plan = self.standalone(doc, tags)
        self.assert_preserved(doc, plan)
        self.assertEqual([(i.action, i.canonical_key) for i in self.auto],
                         [(ReconcileAction.PLC_ONLY_NEW, "tia::Z")])
        channels, var = self.inputs
        stale = reconcile(self.table_export("Table3", "YZ"), channels, [var], self.refs, binding=self.binding)
        self.assertFalse(any(i.execution_tier == "auto_apply" for i in stale.items))
        tags = self.table_export("Table2", "YZ")
        for prior in ([], history):
            with self.subTest(tracked=bool(prior)):
                unified, adopted = self.scan(doc, tags, prior)
                self.assertFalse(adopted)
                self.assertFalse(any(i.approved_channel_paths for i in unified.items))
                self.assertEqual([(i.action, i.canonical_key) for i in unified.items
                                  if i.execution_tier == "auto_apply"], [(Action.ADD, "tia::Z")])

    def test_a1_move_skips_one_native_table_segment_before_parsing_indices(self):
        tags = self.table_export("Table2", "Y")
        for table in ("Table[1]", '"Table[1]"', '"Table.1"'):
            with self.subTest(table=table):
                doc = self.table_archive(table=table)
                self.assert_preserved(doc, self.standalone(doc, tags))
                self.assertFalse(self.auto)
                plan, adopted = self.scan(doc, tags)
                self.assertFalse(adopted)
                self.assertFalse(any(i.approved_channel_paths or i.execution_tier == "auto_apply"
                                     for i in plan.items))

    def test_n01_shared_other_root_is_never_retired_even_with_history(self):
        for peer in ("X", "Y"):
            a, b = "Line.Blocks.DB.X", "Line.Blocks.Blocks.DB." + peer
            archive = make_archive(tree(), a, b, shared=True)
            old = replace(symbol("X"), hmi_channel_path=a, hmi_var_id=19, hmi_var_name="Signal19")
            for history in ([], [old]):
                for tags in ([], [symbol("Y")]):
                    with self.subTest(peer=peer, history=bool(history), tags=bool(tags)):
                        plan, adopted = self.scan(archive, tags, history)
                        self.assertFalse(any(i.approved_channel_paths or i.action in (
                            Action.DELETE, Action.ORPHAN_HMI_VARIABLE, Action.RENAME_CANDIDATE)
                            for i in plan.items), plan.items)
                        self.assertFalse(adopted)
                        self.assertEqual([c.native_cpu for c in self.channels], ["A", "B"])
                        self.assertEqual([c.native_root for c in self.channels], ["Line", "Line.Blocks"])

    def test_n01_foreign_same_name_cannot_be_adopted_refreshed_or_manually_removed(self):
        path = "Line.Blocks.Blocks.DB.X"
        archive = make_archive(tree(), path)
        old = replace(symbol("X"), hmi_channel_path=path, hmi_var_id=123, hmi_var_name="Wrong")
        for history in ([], [old]):
            plan, adopted = self.scan(archive, [symbol("X")], history)
            self.assertFalse(adopted or self.refresh)
            self.assertFalse(any(i.action in (Action.DELETE, Action.ORPHAN_HMI_VARIABLE) for i in plan.items))
        op = dict(mode=cleanup.DELETE, variable=archive.variable(archive.ids[19]), manual=True,
                  channel=self.channels[0], approved_channel_paths=(path,))
        with self.assertRaises(ValueError):
            archive.project([op], None)

    def test_n01_overlapping_alias_is_selected_by_root_and_not_first_path_segment(self):
        self.binding.plc_cpu = "B"
        first, second = "Line.Blocks.DB.X", "Line.Blocks.Blocks.DB.X"
        archive = make_archive(tree(), first, second, cpu="B")
        plan, adopted = self.scan(archive, [symbol("X")])
        self.assertFalse(plan.items)
        self.assertEqual([t.hmi_channel_path for t in adopted], [second])
        self.assertEqual([c.occupancy_only for c in self.channels], [True, False])
        self.assertEqual(archive.s7_path(symbol("X")), second)
        self.assertEqual([c.native_cpu for c in self.channels], ["A", "B"])
        self.binding.plc_cpu = ""
        plan, adopted = self.scan(archive, [])
        self.assertFalse(adopted)
        self.assertTrue(all(c.occupancy_only for c in self.channels))
        self.assertTrue(plan.items and all(i.action == Action.CONFLICT_HMI_DRIFT for i in plan.items))

    def test_n01_manual_group_even_with_all_paths_denied_but_selected_only_is_allowed(self):
        a, b = "Line.Blocks.DB.X", "Line.Blocks.Blocks.DB.Y"
        for shared in (True, False):
            original = make_archive(tree(), a, b, shared=shared)
            var = original.variable(original.ids[19])
            channel = original.channel(original.channels[0])
            old = replace(symbol("X"), hmi_channel_path=a, hmi_var_id=19, hmi_var_name=var.var_name)
            item = DiffItem(action=Action.DELETE, old_tag=old, hmi_var_id=19, hmi_var_name=var.var_name,
                            canonical_key=old.canonical_key, requires_reference_check=True,
                            approved_channel_paths=var.bound_channels)
            op = dict(mode=cleanup.DELETE, channel=channel, variable=var, manual=True,
                      approved_channel_paths=var.bound_channels)
            if shared:
                inv = cleanup.CleanupInventory([original.channel(ch) for ch in original.channels], [var], {},
                                               dict(project_sha256=self.sha))
                with (patch.object(cleanup.McgsStuCleanupBridge, "read_offline", return_value=inv),
                      patch.object(stu_inventory, "_references", return_value={})):
                    for ids in (set(), {item.item_id}):
                        with self.assertRaisesRegex(ValueError, "CPU"):
                            stu_inventory.native_executor(self.binding, [item], {},
                                dict(snapshot_sha256=self.sha, run_id="test", manual_item_ids=ids),
                                self.root, False)
                with self.assertRaises(ValueError):
                    original.project([op], None)
            else:
                plan, _ = self.scan(original, [])
                self.assertEqual([i.approved_channel_paths for i in plan.items if i.action == Action.DELETE], [(a,)])
                op.update(channel=self.channels[0], missing_channel_paths=(a,))
                wd, od, proof = original.project([op], None)
                self.assertEqual(proof["removed_paths"], [a])
                actual = cleanup._Archive(wd, od, dict(driver=cleanup.S7, device="", cpu="A"),
                                          wire.native, codec, wire.ft)
                original.verify_foreign_bindings(actual)
                self.assertEqual(list(actual.by_path), [b])

    def test_n02_real_xml_units_to_ir_archive_and_sqlite_replay(self):
        units = ("Cell-A", "Cell-B")
        raw = self.root / "raw"
        (raw / "db").mkdir(parents=True)
        receipt = dict(capture={"db_inventory": ["DB", "DB"]}, cache_index={})
        for unit in units:
            rel = f"db/{unit}.xml"
            data = b"""<Document><DocumentInfo><ExportSetting>WithDefaults</ExportSetting></DocumentInfo>
            <SW.Blocks.GlobalDB Name="DB" Number="5"><AttributeList><Interface><Sections>
            <Section Name="Static"><Member Name="X" Datatype="Bool"/>
            <Member Name="Levels" Datatype="Array[-1..0] of Bool"/></Section>
            </Sections></Interface></AttributeList></SW.Blocks.GlobalDB></Document>"""
            (raw / rel).write_bytes(data)
            receipt["cache_index"][rel] = dict(name=unit + "/DB", source_name="DB", collection="db",
                                                unit_name=unit, folder_path=["Factory", "Group"],
                                                sha256=wire.digest(data))
        tags, _, _, warnings = SimaticML().read(raw, receipt, {})
        self.assertFalse(warnings)
        self.assertEqual(len(tags), 6)
        self.assertTrue(all(t.folder_path == ["Factory", "Group"] for t in tags))
        paths = ["Line.Blocks." + t.symbolic_path.replace("/", ".Factory.Group.") for t in tags]
        archive = make_archive(tree(units=units, folder=("Factory", "Group")), *paths)
        plan, adopted = self.scan(archive, tags)
        self.assertFalse(plan.items, plan.items)
        self.assertEqual({t.hmi_channel_path for t in adopted}, set(paths))
        self.db.save_mappings(self.binding.binding_id, adopted)
        history = self.db.list_mappings(self.binding.binding_id)
        self.assertEqual({t.unit_name for t in history}, set(units))
        self.assertTrue(all(archive.s7_path(t) == t.hmi_channel_path for t in history))
        self.assertFalse(self.scan(archive, tags, history)[0].items)
        legacy = [replace(t, unit_name=None, folder_path=[], content_hash="") for t in history]
        self.assertFalse(self.scan(archive, tags, legacy)[0].items)
        self.assertEqual({t.unit_name for t in self.refresh}, set(units))
        self.assertTrue(all(t.folder_path == ["Factory", "Group"] for t in self.refresh))

    def test_n02_incomplete_folder_or_unit_is_conflict_not_delete_add(self):
        path = "Line.Blocks.Unit.Group.DB.X"
        archive = make_archive(tree(units=("Unit",), folder=("Group",)), path)
        target = replace(symbol("X"), unit_name="Unit", folder_path=["Group"], canonical_key="tia::Unit/DB.X",
                         symbolic_path="Unit/DB.X", content_hash="")
        for change in (dict(unit_name=None), dict(folder_path=[]), dict(folder_path=["Other"])):
            partial = replace(target, **change)
            plan, adopted = self.scan(archive, [partial])
            self.assertFalse(adopted)
            self.assertTrue(plan.items and all(i.action == Action.CONFLICT_HMI_DRIFT for i in plan.items),
                            [(i.action, i.reason) for i in plan.items])
            with self.assertRaises(ValueError):
                archive.s7_path(partial)
        op = dict(mode=cleanup.DELETE, channel=archive.channel(archive.channels[0]), manual=True,
                  variable=archive.variable(archive.ids[19]), approved_channel_paths=(path,))
        with self.assertRaisesRegex(ValueError, "分组"):
            archive.project([op], None)
        with self.assertRaisesRegex(ValueError, "分组"):
            archive.project([dict(op, revoked=target)], None)
        revoked = replace(target, external_visible=False, content_hash="")
        _, _, proof = archive.project([dict(op, revoked=revoked)], None)
        self.assertEqual(proof["removed_paths"], [path])

    def test_n02_rename_score_cannot_bridge_units_or_folders(self):
        old = replace(symbol("X"), unit_name="A", folder_path=["One"], db_bit_offset=0, comment="same")
        for change in (dict(unit_name="B"), dict(folder_path=["Two"])):
            new = replace(old, canonical_key="tia::DB.Y", symbolic_path="DB.Y", **change)
            self.assertNotIn(Action.RENAME_CANDIDATE, [i.action for i in build_plan([old], [new]).items])

    def test_n02_unqualified_native_leaf_does_not_absorb_a_scoped_symbol(self):
        archive = make_archive(tree(), "Line.Blocks.DB.X")
        target = replace(symbol("X"), unit_name="Unit", canonical_key="tia::Unit/DB.X",
                         symbolic_path="Unit/DB.X", content_hash="")
        for item in (target, replace(target, unit_name=None)):
            plan, adopted = self.scan(archive, [item])
            self.assertFalse(adopted)
            self.assertTrue(plan.items and all(i.action == Action.CONFLICT_HMI_DRIFT for i in plan.items),
                            [(i.action, i.reason) for i in plan.items])

    def test_n19_only_target_dtos_required_and_wrong_root_or_missing_dto_rejected(self):
        a, b = "Line.Blocks.DB.X", "Line.Blocks.Blocks.DB.X"
        pre = make_archive(tree(), a, b)
        model = tree()
        rows = tuple(codec.S7PlusChannel(".".join(p), "Test", 1, 2, "[" in p[-1])
                     for p, typ, _ in model.iter_members() if typ and p[0] == "Line")
        selected = codec.S7PlusSelection(w.selection().cache, model, rows)
        old = replace(symbol("X"), hmi_channel_path=a, hmi_var_id=19, hmi_var_name="Signal19", rw_dir=2)
        new = replace(symbol("X"), access="RO", external_writable=False)
        update = DiffItem(action=Action.UPDATE_ACCESS, old_tag=old, new_tag=new, hmi_var_id=19,
                          hmi_var_name=old.hmi_var_name, canonical_key=old.canonical_key)
        row = dict(w.tag("global_db", ["DB", "X"], table="DB", writable=False), db_number=5, plc_tag="DB.X")
        config = dict(options={"aglink_cache": "synthetic"}, manifest=wire.manifest(row, cpu="A"),
                      policy="tia", updates=[update.to_dict()])

        def project(selection, cpu="A"):
            with patch.object(batch, "_selection", return_value=(
                    pre.wd, selection, {"DB.X": a}, "synthetic")):
                return batch.rename_symbols(pre, dict(config, manifest=wire.manifest(row, cpu=cpu)), [], self.root)

        with self.assertRaisesRegex(ValueError, "incomplete"):
            project(replace(selected, channels=rows[:-1]))
        with self.assertRaisesRegex(ValueError, "CPU"):
            project(selected, "B")
        damaged = tree()
        damaged.by_name()["B_DB"].members = (w.member("Y", "Bool"),)
        with self.assertRaisesRegex(ValueError, "非目标"):
            project(replace(selected, tree=damaged))
        damaged = tree()
        damaged.by_name()["B_DB"].members[0].type_name = "B_array"
        with self.assertRaisesRegex(ValueError, "非目标"):
            project(replace(selected, tree=damaged))
        result = project(selected)
        self.assertEqual(result["directions"], {a: 0})
        wd, od, _ = pre.project([], None, symbols=result, updates=[update])
        reread = cleanup._Archive(wd, od, dict(driver=cleanup.S7, device="", cpu="A"),
                                  wire.native, codec, wire.ft)
        self.assertEqual([ch.rw_dir for ch in reread.channels], [0, 2])
        pre.verify_foreign_bindings(reread)
        reread.channels[1] = replace(reread.channels[1], ch_index=77)
        with self.assertRaisesRegex(ValueError, "非目标"):
            pre.verify_foreign_bindings(reread)
        reread.channels[1] = pre.channels[1]
        reread.ids[20].comment = w.MfcString.new("tamper")
        with self.assertRaisesRegex(ValueError, "非目标"):
            pre.verify_foreign_bindings(reread)

    def test_n19_mixed_rename_without_other_cpu_dtos(self):
        path, peer = "Line.Blocks.DB.X", "Line.Blocks.Blocks.DB.X"
        pre = make_archive(tree(), path, peer)
        tag = symbol("Y")
        op = dict(mode=cleanup.REBIND, variable=pre.variable(pre.ids[19]),
                  channel=pre.channel(pre.channels[0]), target=tag)
        row = dict(w.tag("global_db", ["DB", "Y"], table="DB"), db_number=5, plc_tag="DB.Y")
        cache = self.root / "source.aglink"
        cache.write_bytes(w.selection().cache)
        manifest = wire.manifest(row, cpu="A")
        manifest["provenance"] = {"aglink_cache_sha256": wire.digest(cache.read_bytes())}
        config = dict(options={"aglink_cache": str(cache)}, manifest=manifest, policy="native", updates=[])
        model = tree()

        def probe(args, directory, log, timeout, **options):
            if args[0].endswith("NativeTreeProbe.exe"):
                Path(args[3]).write_bytes(w.tlv([(3, model.encode())]).encode())
            elif args[0].endswith("NativeChannelProbe.exe"):
                paths = Path(args[2][1:]).read_text(encoding="utf-8").splitlines()
                self.assertEqual(paths, ["Line.Blocks.DB." + leaf for leaf in ("X", "Y", "Levels[-1]", "Levels[0]")])
                records = [f"selected_channel_count={len(paths)}"]
                for i, key in enumerate(paths):
                    records.extend((
                        f"meta\t{key}\t00\t0\t{int('[' in key)}\t\t{key}\t{key}\t{key}\tType",
                        f"record\t{i}\t{key}\t{key}\tTest\t\t0\t-1\t-1\t1\t2\t1",
                    ))
                log.write_text("\n".join(records), encoding="utf-8")

        with (patch("engine.adapters.hmi.s7_cache._vendor", return_value=self.root),
              patch.object(wire.source, "stage_driver", return_value={"test.ui": "a"*64}),
              patch.object(wire.source, "_execute", side_effect=probe)):
            symbols = batch.rename_symbols(pre, config, [op], self.root)
        self.assertEqual(symbols["selection"].provenance["native_dto_count"], 4)
        wd, od, proof = pre.project([op], None, symbols=symbols)
        self.assertEqual(proof["changed_paths"], {path: "Line.Blocks.DB.Y"})
        self.assertEqual(od, pre.od)
        self.assertEqual(codec.checked_archive(wd).device.channels[1].encode(), pre.channels[1].encode())
