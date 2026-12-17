"""B-1. Detached SimaticML and serialized Stu trees, without a live session."""
from dataclasses import replace
import json
import unittest
from unittest.mock import Mock, patch

from engine.adapters.hmi import mcgs_stu_bridge as stu, mcgs_stu_cleanup as cleanup
from engine.adapters.hmi import s7_cache, stu_bindings, stu_delete, stu_inventory
from engine.adapters.plc.tia_portal import TiaPortalAdapter, _check_cpu
from engine.core.orchestrator import Orchestrator
from engine.core.reconciler import reconcile, ReconcileAction
from engine.core.unified import plan_inventory
from engine.ir.models import DiffAction
from tests import test_stu_scope_r3 as scope


def setUpModule():
    scope.setUpModule()


X, Y = "Line.Blocks.DB.X", "Line.Blocks.DB.Y"
IDENTITY = dict(device_name="A", plc_name="CPU", qualified_name="A/CPU")


class StationScopeTests(unittest.TestCase):
    def setUp(self):
        self.case = scope.ScopeTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.root = self.case.root
        self.raw = self.root / "raw"
        (self.raw / "db").mkdir(parents=True)
        self.base = replace(self.case.binding, plc_project_path=str(self.root / "mock.ap21"))
        self.reader = cleanup.McgsStuCleanupBridge(work_root=self.root)

    def export(self, selector, point):
        xml = f"""<Document><DocumentInfo><ExportSetting>WithDefaults</ExportSetting></DocumentInfo>
            <SW.Blocks.GlobalDB Name="DB" Number="5"><AttributeList><Interface><Sections><Section Name="Static">
            <Member Name="{point}" Datatype="Bool" ExternalAccessible="true" ExternalVisible="true" ExternalWritable="true"/>
            </Section></Sections></Interface></AttributeList></SW.Blocks.GlobalDB></Document>""".encode()
        (self.raw / "db/DB.xml").write_bytes(xml)
        stamp = "2026-12-11T08:50:00Z"
        receipt = dict(ok=True, schema="tia-openness-collector/v1", command="export", access_mode="attach",
                       cpu_name="CPU", raw_root=str(self.raw), **IDENTITY,
                       project=dict(path=self.base.plc_project_path, tia_major_version=21, is_modified=False,
                                    saved_last_modified_utc=stamp, process_id=123),
                       capture=dict(complete=True, saved_revision_stable=True, preview_only=False, save_state_known=True,
                                    db_inventory=["DB"], tag_table_inventory=[], udt_inventory=[]),
                       cache_index={"db/DB.xml": dict(name="DB", source_name="DB", collection="db",
                                                      modified_utc=stamp, sha256=scope.wire.digest(xml))})
        (self.raw / "collector_receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        binding = replace(self.base, plc_cpu=selector)
        source = TiaPortalAdapter(self.case.db, self.root / "cache")
        self.tags = source.collect(binding, raw_root=self.raw, force_full=True)
        self.assertEqual([t.symbolic_path for t in self.tags], ["DB." + point])
        self.assertEqual(source.last_receipt["resolved_cpu"], "A/CPU")
        self.case.binding = Orchestrator._for_cpu(binding, receipt["cpu_name"], IDENTITY)
        self.assertEqual(self.case.binding.plc_cpu, "A/CPU")
        self.assertEqual(binding.plc_cpu, selector)
        self.manifest = stu._manifest(self.case.binding, self.raw)

    @staticmethod
    def archive(owner, paths=(X, Y)):
        return scope.make_archive(scope.tree(roots=((owner, "Line"),)), *paths, cpu="CPU")

    def inventory(self, archive):
        inv = self.case.read_archive(archive, cpu="CPU", tags=self.tags)
        inv.reference_map = {v.var_name.casefold(): dict(
            var_id=v.var_id, var_name=v.var_name, is_system=False, project_sha256=self.case.sha,
            device_channels=list(v.bound_channels), scan_complete=True, uncovered_areas=[], external_references=[])
            for v in inv.variables}
        return inv

    def test_runtime_uses_verified_station_not_user_options_and_preserves_stationless_solo(self):
        for selector in ("", "CPU", "a", "a/Cpu"):
            with self.subTest(selector=selector):
                binding = replace(self.base, plc_cpu=selector, hmi_options={
                    "tia_cpu_identity": dict(IDENTITY, device_name="B", qualified_name="B/CPU")})
                for label in ("CPU", "A/CPU"):
                    self.assertEqual(Orchestrator._for_cpu(binding, label, IDENTITY).plc_cpu, "A/CPU")
                self.assertEqual(binding.plc_cpu, selector)
                with self.assertRaises(ValueError):
                    Orchestrator._for_cpu(binding, "B/CPU", IDENTITY)
        solo = dict(cpu_name="Solo", plc_name="Solo", qualified_name="Solo", device_name=None)
        self.assertEqual(_check_cpu(solo, "solo"), "Solo")
        with self.assertRaisesRegex(ValueError, "绑定"):
            _check_cpu(solo, "Line/Solo")

    def test_cross_station_short_or_empty_rejected_before_snapshot_and_never_authorized_by_planners(self):
        foreign = self.archive("B/CPU")
        for selector in ("", "CPU", "A", "A/CPU"):
            for point in ("Y", "Z"):
                with self.subTest(selector=selector, point=point):
                    self.export(selector, point)
                    with self.assertRaisesRegex(ValueError, "PLC|CPU"):
                        self.case.scan(foreign, self.tags)
                    inv = self.inventory(foreign)
                    plan, adopted = plan_inventory(self.case.binding, "test", [], self.tags, inv.channels,
                                                   inv.variables, inv.reference_map)
                    self.assertFalse(adopted)
                    self.assertFalse(any(i.approved_channel_paths or i.action == DiffAction.DELETE for i in plan.items))
                    standalone = reconcile(self.tags, inv.channels, inv.variables, inv.reference_map,
                                           binding=self.case.binding)
                    self.assertFalse(any(i.approved_channel_paths or i.action in (
                        ReconcileAction.MATCHED, ReconcileAction.PLC_DELETED_CHANNEL) for i in standalone.items))
                    self.assertEqual(foreign.project([], None)[:2], (foreign.wd, foreign.od))

    def test_same_station_and_unique_bare_tree_keep_adoption_and_exact_projection(self):
        for owner in ("A/CPU", "CPU"):
            for selector, point in (("CPU", "Y"), ("", "Z"), ("A", "Y")):
                with self.subTest(owner=owner, selector=selector, point=point):
                    self.export(selector, point)
                    doc = self.archive(owner)
                    plan, adopted = self.case.scan(doc, self.tags)
                    self.assertEqual([t.hmi_var_id for t in adopted], [20] if point == "Y" else [])
                    deletes = [i for i in plan.items if i.action == DiffAction.DELETE and i.execution_tier == "auto_apply"]
                    expected = [X] if point == "Y" else [X, Y]
                    self.assertCountEqual([p for i in deletes for p in i.approved_channel_paths], expected)
                    inv = self.inventory(doc)

                    def project(binding, target, commands, sha, *args, mixed, **kwargs):
                        self.assertEqual(binding.plc_cpu, "A/CPU")
                        request = dict(driver=cleanup.S7, device="", operations=commands, cpu="CPU", mixed=mixed, sha=sha)
                        request = json.loads(json.dumps(request))
                        staged = cleanup._Archive(doc.wd, doc.od, request, scope.wire.native, scope.codec, scope.wire.ft)
                        self.assertEqual(staged.selected_cpu, "A/CPU")
                        with patch.object(staged, "references", return_value=inv.reference_map):
                            ops = cleanup._inspect_operations(staged, None, None, request)
                        with self.assertRaisesRegex(ValueError, "CPU"):
                            staged.project([dict(ops[0], source_cpu="B/CPU")], None)
                        return staged.project(ops, None)

                    with patch.object(self.reader, "_commit", side_effect=project):
                        wd, od, proof = self.reader.execute_mixed(
                            replace(self.base, plc_cpu=selector), deletes, inventory=inv,
                            reference_map=inv.reference_map, expected_sha256=self.case.sha, raw_root=self.raw)
                    self.assertCountEqual(proof["removed_paths"], expected)
                    self.assertEqual([ch.plc_tag.value for ch in scope.codec.checked_archive(wd).device.channels],
                                     [Y] if point == "Y" else [])
                    self.assertEqual([obj.id for obj in scope.codec.checked_objdata(od)[1]], [20] if point == "Y" else [])

    def test_foreign_legacy_approval_fails_mixed_and_child_even_with_short_request(self):
        self.export("CPU", "Y")
        for paths in ((X,), (X, Y)):
            with self.subTest(paths=paths):
                doc = self.archive("B/CPU", paths)
                inv = self.inventory(doc)
                legacy = replace(self.base, plc_cpu="CPU")
                plan, _ = plan_inventory(legacy, "old", [], self.tags, inv.channels, inv.variables, inv.reference_map)
                item, = [i for i in plan.items if i.action == DiffAction.DELETE]
                with patch.object(self.reader, "_commit") as commit, self.assertRaisesRegex(ValueError, "CPU"):
                    self.reader.execute_mixed(legacy, [item], inventory=inv, reference_map=inv.reference_map,
                                              expected_sha256=self.case.sha, raw_root=self.raw)
                commit.assert_not_called()
                selected, batch = scope.batch.prepare(legacy, [item], inv, self.case.sha, self.raw, None, rename_modes={})
                batch["retirement_manifest"] = self.manifest
                commands = self.reader._prepare(selected, inv.reference_map, self.case.sha, {},
                    retirement_manifest=self.manifest, approved_by_item={item.item_id: item.approved_channel_paths})
                request = dict(cpu="CPU", operations=commands, mixed=batch, sha=self.case.sha)
                with self.assertRaisesRegex(ValueError, "CPU"):
                    cleanup._inspect_operations(doc, None, None, request)
                self.assertEqual(doc.project([], None)[:2], (doc.wd, doc.od))

    def test_cache_and_tree_cannot_join_different_stations_via_a_bare_key(self):
        self.export("", "Y")
        path = self.root / "source.json"
        path.write_text(json.dumps(self.manifest), encoding="utf-8")
        detached = replace(self.base, plc_cpu="CPU", hmi_options=dict(
            tia_tags_manifest=str(path), aglink_cache="unused"))
        self.assertEqual(s7_cache.prepare_s7(detached, self.raw, self.root).plc_cpu, "A/CPU")
        other = dict(self.manifest, plc=dict(name="CPU", device_name="B", plc_name="CPU", qualified_name="B/CPU"))
        other.pop("manifest_sha256")
        path.write_text(json.dumps(other), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "CPU|PLC"):
            s7_cache.prepare_s7(detached, self.raw, self.root)
        self.assertFalse(stu_bindings.aliases_match({"A/CPU": "Line"}, {"B/CPU": "Line"}, "CPU"))
        self.assertIsNone(stu_bindings.cpu_key(["CPU", "B/CPU"], "CPU"))
        self.assertIsNone(stu_bindings.cpu_key(["CPU", "B/CPU"], "A/CPU"))
        tree = scope.tree(roots=(("CPU", "Line"),))
        selection = scope.codec.S7PlusSelection(b"", tree, (), provenance={"native_plc": "B/CPU"})
        with self.assertRaisesRegex(ValueError, "CPU"):
            scope.codec.selection_cpu(selection, self.manifest, "CPU")
        self.assertEqual(scope.codec.select_root(tree, "A/CPU").type_name, "CPU")

    def test_online_qualified_manifest_beats_short_selector_and_disk_rechecks_owner(self):
        for selector, point in (("", "Y"), ("CPU", "Y"), ("CPU", "Z")):
            self.export(selector, point)
            original, _ = self.case.scan(self.archive("A/CPU"), self.tags)
            approved = [i for i in original.items if i.action == DiffAction.DELETE]
            self.assertTrue(approved)
            for owner in ("A/CPU", "B/CPU", "CPU"):
                with self.subTest(selector=selector, point=point, owner=owner):
                    doc = self.archive(owner)
                    inv = self.inventory(doc)
                    device = dict(name=self.base.hmi_device, channel_count=2, channels=[
                        dict(tag_name=c.hmi_channel_path, var_name=c.hmi_var_name, var_type=1, data_type=1,
                             ch_index=i, vector_index=i, rw_dir=2) for i, c in enumerate(inv.channels)])
                    catalogs = (dict(devices=[device], total_device_count=1, device_doc_dirty=0),
                                dict(records=[dict(name=v.var_name, native_id=v.var_id, native_type=1, comment=v.comment)
                                              for v in inv.variables], data_count=2, data_module_dirty=0))
                    options = dict(self.base.hmi_options, saved_root_alias="Line",
                                   native_paths={"DB." + point: "Line.Blocks.DB." + point})
                    binding = replace(self.base, hmi_mode="online_stu", plc_cpu=selector, hmi_options=options)
                    saved = {c.hmi_channel_path: (c.hmi_var_id, c.hmi_var_name, c.mcgs_kind, "Bool", None,
                                                   c.native_cpu, c.native_root, "selected") for c in inv.channels}
                    with patch.object(s7_cache, "match_catalog", side_effect=lambda b, paths, manifest:
                                      stu._match_catalog(scope.codec, paths, manifest)):
                        rows, _ = stu._online_catalog(binding, None, self.manifest, catalogs=catalogs, saved=saved)
                    active = Orchestrator._for_cpu(binding, "CPU", IDENTITY)
                    with patch.object(stu_inventory, "_saved_types", return_value=saved):
                        rows = stu_inventory._typed_online(active, rows, [], self.root, self.case.sha)
                    plan, adopted = plan_inventory(active, "online", [], self.tags, rows, inv.variables, inv.reference_map)
                    auto = [i for i in plan.items if i.execution_tier == "auto_apply"]
                    stu_delete.check_selection(auto)
                    edits = [i for i in auto if i.action == DiffAction.DELETE]
                    if owner == "B/CPU":
                        self.assertTrue(all(c.occupancy_only for c in rows))
                        self.assertFalse(edits or adopted or any(i.approved_channel_paths for i in plan.items))
                    else:
                        self.assertEqual([t.hmi_var_id for t in adopted], [20] if point == "Y" else [])
                        self.assertCountEqual([i.hmi_var_id for i in edits], [19] if point == "Y" else [19, 20])

                    def read_disk(bound, **kwargs):
                        self.assertEqual(bound.plc_cpu, "A/CPU")
                        disk = self.case.read_archive(doc, cpu=bound.plc_cpu, tags=self.tags)
                        disk.reference_map = inv.reference_map
                        return disk

                    image = (stu_delete._identities(rows), {v.var_id: (v.var_name, v.mcgs_kind, v.comment)
                                                           for v in inv.variables})
                    reader = Mock(read_offline=Mock(side_effect=read_disk))
                    if owner == "B/CPU":
                        with self.assertRaisesRegex(ValueError, "CPU|PLC"):
                            stu_delete._verify_disk(reader, active, self.case.sha, image, None, set(), approved)
                    else:
                        disk = stu_delete._verify_disk(reader, active, self.case.sha, image, None, set(), edits)
                        self.assertEqual([c.hmi_var_id for c in disk], [19, 20])
