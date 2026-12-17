"""Two-level Pro DB moves, from anonymous SimaticML to serialized patch readback."""
from contextlib import chdir
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from engine.adapters.hmi import mcgs_pro_bridge as pro, s7_cache
from engine.adapters.plc.simaticml import SimaticML, _skill
from engine.core.naming import native_name
from engine.core.reconciler import HmiVariableRecord
from engine.core.unified import plan_inventory
from engine.ir.models import BindingConfig, DiffAction, SyncPlan
from tests.test_pro_s7_compat import (
    ALIAS, CPU, SCRIPTS, ProDriverPayload, TypeMember, align_tree, grouped_catalog, payload, wire,
)

OLD = "Drive.MotorA.Enable"
ADD = "Drive.Axes[0].Enable"
FLAT = ALIAS + ".Blocks."
GROUPED = FLAT + "Hall.Rack."
PEER = "Line-B.Blocks.Drive.MotorA.Enable"
OLD_CACHE = b"AGLINK\0\0flat"
DEVICE = "设备0"


def catalog(dual, *, nested):
    tree = grouped_catalog(nested=nested)
    if dual:
        # Put the other owner first, with the same PLC member under its own DB.
        types = tree.by_name()
        types["Root"].members = (TypeMember("Line-B", "Peer", "", 0), *types["Root"].members)
        for name, field, child in (("Peer", "Blocks", "Peer.Blocks"),
                                   ("Peer.Blocks", "Drive", "Peer.Blocks.Drive"),
                                   ("Peer.Blocks.Drive", "MotorA", "Peer.Blocks.Drive.MotorA"),
                                   ("Peer.Blocks.Drive.MotorA", "Enable", "Bool")):
            tree.types += (replace(types[CPU], name=name, members=(TypeMember(field, child, "", 0),)),)
    return tree


def source(work, incoming, cached):
    project = work / "anonymous.ap21"
    project.write_bytes(b"synthetic snapshot")
    xml = work / "drive.xml"
    flags = 'ExternalVisible="true" ExternalAccessible="true" ExternalWritable="true"'
    xml.write_text(f"""<SW.Blocks.GlobalDB Name="Drive" Number="17"><AttributeList><Interface>
      <Sections><Section Name="Static">
      <Member Name="MotorA" Datatype="Struct" {flags}><Member Name="Enable" Datatype="Bool" {flags}/></Member>
      <Member Name="Axes" Datatype="Array[-1..0] of Struct" {flags}>
        <Member Name="Enable" Datatype="Bool" {flags}/>
      </Member></Section></Sections></Interface></AttributeList></SW.Blocks.GlobalDB>""", encoding="utf8")
    receipt = dict(schema="tia-openness-collector/v1", ok=True, command="export", access_mode="attach",
                   cpu_name=CPU, raw_root=str(work), project=dict(path=str(project), is_modified=False,
                       saved_last_modified_utc="2026-01-01T00:00:00Z", tia_major_version=21),
                   capture=dict(complete=True, preview_only=False, saved_revision_stable=True,
                                save_state_known=True, db_inventory=["Drive"]),
                   cache_index={xml.name: dict(collection="db", name="Drive", source_name="Drive",
                                    folder_path=["Hall", "Rack"], sha256=sha256(xml.read_bytes()).hexdigest())})
    (work / "collector_receipt.json").write_text(json.dumps(receipt), encoding="utf8")
    tags, *_ = SimaticML().read(work, receipt, {})
    cache, detached = work / "symbols.aglink", work / "source.json"
    cache.write_bytes(wire.CACHE)
    scan = s7_cache.scan_manifest(work, receipt)
    manifest = s7_cache._attest(scan, s7_cache._fingerprints(project), cache, "synthetic",
                                {"AGLink40.dll": sha256(b"anonymous driver").hexdigest()})
    _skill()[1].write_manifest(detached, manifest)
    options = dict(aglink_cache=str(cache), tia_tags_manifest=str(detached))
    if cached:
        inner = wire.directory(((3, incoming.encode()),))
        if s7_cache.interpreters is not None:
            paths, path_file = s7_cache._cached_paths("mcgs_pro", manifest, cache, tree=inner)
        else:
            # The pre-3.14 fallback would start a real driver worker.
            paths = json.loads(s7_cache._decode_mapping(json.dumps(manifest).encode(), inner, None))
            path_file = work / "native_paths.json"
            path_file.write_text(json.dumps(paths), encoding="utf8")
        options.update(native_paths=paths, native_paths_file=str(path_file))
    binding = BindingConfig(plc_project_path=str(project), plc_cpu=CPU, hmi_device=DEVICE,
                            hmi_platform="mcgs_pro", hmi_mode="offline_mcp",
                            hmi_driver="siemens_s7plus", hmi_options=options)
    return binding, tags, manifest


def export(wd, od):
    blobs = {("WndDevice", "1"): wd, ("System", "ObjData"): od}
    index = dict(project_family="Pro", project_version="McgsPro 3.5.2.12210", sha256=sha256(wd + od).hexdigest())
    fingerprints = {table: {key: {"lbObjects" if table == "WndDevice" else "lbContext":
                                  f"binary:{len(data)}:{sha256(data).hexdigest()}"}}
                    for (table, key), data in blobs.items()}
    return SimpleNamespace(index=index, rows=blobs, fp={"fingerprints": fingerprints},
                           blob=lambda table, key, field: blobs[table, key])


def archive(directory, layout, reuse, incoming, manifest):
    dual = directory == "dual"
    owner = ProDriverPayload.parse(payload(declared="" if directory == "blank" else CPU, indices=()))
    owner.tree = catalog(dual, nested=layout == "grouped")
    if dual:
        owner.project_list = (wire.codec.SymbolProject("Peer", 1), *owner.project_list)
    owner.select_cpu(CPU)
    prefix = GROUPED if layout == "grouped" else FLAT
    rows = [(prefix + OLD, "Existing", 9)]
    if dual:
        rows.insert(0, (PEER, "Sibling", 8))
    owner.indices = tuple(owner.scalar_paths().index(path) for path, _, _ in rows)
    if layout == "flat":
        owner.cache = OLD_CACHE
    elif layout == "projected":
        # The saved display tree is flat, but its original cache is already grouped.
        owner.tree = align_tree(owner, incoming, manifest=manifest, cache=wire.CACHE)
    wd = wire.wnd(private=owner.encode(), channels=[wire.channel(*row) for row in rows])
    records = [wire.record(name, ident) for _, name, ident in rows]
    if reuse:
        records.append(wire.record("NewAxis", 10))
    return export(wd, wire.database(*records))


def channels(result):
    info = result["receipt"]
    return pro._channels(result["channels"], info["root_alias"], info["root_groups"])


class GroupedReadbackTests(unittest.TestCase):
    def test_flat_to_grouped_add(self):
        self.run_cases("flat", cached=False, reuse=False)

    def test_flat_to_grouped_reuse(self):
        self.run_cases("flat", cached=False, reuse=True)

    def test_cached_paths_from_flat_tree(self):
        self.run_cases("flat", cached=True)

    def test_previously_projected_tree(self):
        self.run_cases("projected", cached=True)

    def test_original_tree_already_grouped(self):
        self.run_cases("grouped", cached=True)

    def run_cases(self, layout, *, cached, reuse=None):
        if not sys.flags.isolated:
            # exact_s7_plan requires a disposable isolated interpreter.
            code = ("import sys, unittest\nsys.path.insert(0, sys.argv[1])\n"
                    "unittest.main('tests.test_pro_grouped_readback', argv=['anonymous',sys.argv[2]])")
            with tempfile.TemporaryDirectory() as tmp:
                child = subprocess.run([sys.executable, "-B", "-X", "utf8", "-I", "-c", code,
                                        str(SCRIPTS.parents[2]), "GroupedReadbackTests." + self._testMethodName],
                                       cwd=tmp, capture_output=True, timeout=45, text=True, encoding="utf8",
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.assertEqual(child.returncode, 0, child.stderr)
            return

        self.enterContext(patch.dict(os.environ, MCGS_ENGINEERING_ROOT=str(SCRIPTS.parent)))
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]))
        for directory in ("blank", "named", "dual"):
            for used in ((False, True) if reuse is None else (reuse,)):
                with self.subTest(directory=directory, reuse=used), tempfile.TemporaryDirectory() as tmp, chdir(tmp):
                    self.roundtrip(directory, layout, cached, used)

    def roundtrip(self, directory, layout, cached, reuse):
        import native_tool
        import s7plus_native_source
        import sync_plc_to_hmi_offline as offline
        from pro_s7plus_payload import decoded_tree_proof

        work = Path.cwd()
        dual = directory == "dual"
        incoming = catalog(dual, nested=True)
        binding, tags, detached = source(work, incoming, cached)
        self.assertEqual({t.symbolic_path for t in tags}, {OLD, "Drive.Axes[-1].Enable", ADD})
        self.assertTrue(all(t.folder_path == ["Hall", "Rack"] and t.access == "RW" for t in tags))
        if cached:
            self.assertEqual(binding.hmi_options["native_paths"][ADD], GROUPED + ADD)
        manifest = pro._manifest(binding, work)
        original = archive(directory, layout, reuse, incoming, detached)
        request = dict(row="1", cpu=CPU, device=DEVICE, inventory=True, policy=binding.s7plus_direction_policy,
                       driver_context=pro._driver_context(binding), comments=[],
                       options=dict(aglink_cache=binding.hmi_options["aglink_cache"]))

        def decode(cache, digest, vendor, work, probe_root):
            data = cache.read_bytes()
            self.assertEqual(sha256(data).hexdigest(), digest)
            tree = {OLD_CACHE: catalog(dual, nested=False), wire.CACHE: incoming}[data]
            return data, wire.directory(((3, tree.encode()),))

        # Only the vendor directory, saved cache probe and native selection are synthetic.
        paths = wire.codec.root_catalog(incoming, CPU)[0]
        rows = tuple(wire.codec.S7PlusChannel(path, "Enable", 1, 2, "[" in path) for path in paths)
        selection = wire.codec.S7PlusSelection(wire.CACHE, incoming, rows, decoded_tree_proof(wire.CACHE, incoming))
        with patch.object(s7_cache, "_vendor", return_value=work), \
                patch.object(s7_cache, "_tree_payload", side_effect=decode), \
                patch.object(s7plus_native_source, "prepare_selection", return_value=selection):
            before, doc, od = pro._read_export(original, wire.codec, request, manifest)
            prior = channels(before)
            self.assertEqual(prior.root_alias, ALIAS)
            variables = [HmiVariableRecord(v["name"], v["native_id"], v["native_type"], v["comment"] or "",
                                           v.get("is_system", False),
                                           tuple(c.hmi_channel_path for c in prior if c.hmi_var_id == v["native_id"]))
                         for v in before["variables"]]
            if reuse:
                tags = [replace(t, hmi_var_name="NewAxis", alias_locked=True) if t.symbolic_path == ADD else t
                        for t in tags]
            plan, _ = plan_inventory(binding, "anonymous", [], tags, prior, variables, {})
            reviewed = SyncPlan.from_dict(json.loads(plan.to_json()))
            item, = [i for i in reviewed.items if i.symbolic_path == ADD]
            self.assertEqual(item.action, DiffAction.ADD)
            self.assertEqual(item.execution_tier, "require_confirm" if reuse else "auto_apply")
            self.assertIs(item.alias_locked, reuse)
            name = pro._add_name(binding, item, item.new_tag)
            manifest = pro._manifest(binding, work, [item])
            request["selected"] = [dict(symbol=item.symbolic_path, alias=name, id=item.hmi_var_id,
                                         locked=item.alias_locked, reviewed_path=item.native_channel_path,
                                         kind=item.new_tag.mcgs_kind, writable=pro._tia_direction(item.new_tag) != 0,
                                         comment=pro.notes.comment(item.new_tag.comment))]
            patch_file, _, evidence = pro._prepare(native_tool, wire.codec, offline, original, doc, od,
                                                   request, manifest, before)
            target = (GROUPED if layout == "grouped" else FLAT) + ADD
            # A legacy flat DB lacks evidence of the new folders at preview time.
            # A verified saved projection, in contrast, already proves the flat path.
            preview = GROUPED + ADD if cached and layout == "flat" else target
            self.assertEqual(item.native_channel_path, preview)
            self.assertEqual(name, "NewAxis" if reuse else native_name("mcgs_pro", "siemens_s7plus", DEVICE, preview))
            allocations = evidence["allocations"]
            row, = allocations
            self.assertEqual((row["path"], row["symbol"], row["hmi_name"], row["objdata_id"], row["kind"],
                              row["planned_access"], row["reused"]), (target, ADD, name, 10, 1, 2, reuse))
            self.assertEqual(pro._upserts([item], prior, allocations, dry_run=True), [])

            delta = offline.siemens_expected_delta(patch_file, "1", original.index["sha256"])
            expected = {("WndDevice", "1", "lbObjects")}
            if not reuse:
                expected.add(("System", "ObjData", "lbContext"))
            self.assertEqual(set(delta), expected)
            wd = (patch_file.parent / "WndDevice_1_lbObjects.bin").read_bytes()
            data = od if reuse else (patch_file.parent / "System_ObjData_lbContext.bin").read_bytes()
            after, current, _ = pro._read_export(export(wd, data), wire.codec, request, manifest)
            saved = current.require_selection_source().select_cpu(CPU)
            self.assertEqual(saved.cache, wire.CACHE)
            self.assertEqual(saved.project_list, doc.require_selection_source().project_list)
            self.assertEqual({m.type_name: m.name for m in wire.codec.plc_roots(saved.tree)},
                             {CPU: ALIAS, "Peer": "Line-B"} if dual else {CPU: ALIAS})
            self.assertEqual(saved.indices, (0, 1, 3) if dual else (0, 2))
            self.assertEqual([c.encode() for c in current.target().channels[:-1]],
                             [c.encode() for c in doc.target().channels])
            result = channels(after)
            self.assertEqual(result.root_alias, ALIAS)
            self.assertEqual([(c.hmi_channel_path, c.hmi_var_name, c.hmi_var_id) for c in result],
                             ([(PEER, "Sibling", 8)] if dual else []) +
                             [((GROUPED if layout == "grouped" else FLAT) + OLD, "Existing", 9), (target, name, 10)])
            if dual:
                self.assertEqual(result[0].canonical_key, "tia::" + PEER)
            with self.subTest(readback=result[-1].canonical_key, name=name, ident=result[-1].hmi_var_id):
                updated, = pro._upserts([item], result, allocations, dry_run=False)
                self.assertEqual([c.canonical_key for c in result[-2:]], ["tia::" + OLD, "tia::" + ADD])
                self.assertEqual((updated.canonical_key, updated.hmi_channel_path, updated.hmi_var_name,
                                  updated.hmi_var_id, updated.alias_locked), ("tia::" + ADD, target, name, 10, reuse))
