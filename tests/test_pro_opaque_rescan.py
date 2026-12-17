"""V14-P1-03: inventory after adding an array element under an opaque Pro DB."""
from contextlib import chdir
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from engine.adapters.hmi import mcgs_pro_bridge as pro, mcgs_stu_bridge as stu, s7_cache
from engine.adapters.plc.simaticml import SimaticML, _skill
from engine.core.reconciler import HmiVariableRecord
from engine.core.unified import plan_inventory
from engine.ir.models import BindingConfig, DiffAction
from tests.test_pro_grouped_readback import DEVICE, FLAT, OLD_CACHE, channels, export
from tests.test_pro_s7_compat import ALIAS, CPU, SCRIPTS, grouped, payload, wire

OLD, ADD = "DB.温度[-1]", "DB.温度[0]"
OTHER_CACHE = wire.CACHE[:-1] + b"x"


def source(work):
    (work / "AGLink40.dll").write_bytes(b"anonymous")
    (work / Path(wire.UI).name).write_bytes(b"anonymous")
    project = work / "anonymous.ap21"
    project.write_bytes(b"anonymous")
    xml = work / "opaque.xml"
    xml.write_text("""<SW.Blocks.GlobalDB Name="DB" Number="17"><AttributeList><Interface>
      <Sections><Section Name="Static"><Member Name="温度" Datatype="Array[-1..0] of Real"
        ExternalVisible="true" ExternalAccessible="true" ExternalWritable="true"/>
      </Section></Sections></Interface></AttributeList></SW.Blocks.GlobalDB>""", encoding="utf8")
    receipt = dict(schema="tia-openness-collector/v1", ok=True, command="export", access_mode="attach",
                   cpu_name=CPU, raw_root=str(work), project=dict(path=str(project), is_modified=False,
                       saved_last_modified_utc="2026-01-01T00:00:00Z", tia_major_version=21),
                   capture=dict(complete=True, preview_only=False, saved_revision_stable=True,
                                save_state_known=True, db_inventory=["DB"]),
                   cache_index={xml.name: dict(collection="db", name="DB", source_name="DB",
                                    folder_path=["Folder"], sha256=sha256(xml.read_bytes()).hexdigest())})
    (work / "collector_receipt.json").write_text(json.dumps(receipt), encoding="utf8")
    tags, *_ = SimaticML().read(work, receipt, {})
    cache, detached = work / "symbols.aglink", work / "attested.json"
    cache.write_bytes(wire.CACHE)
    scan = s7_cache.scan_manifest(work, receipt)
    manifest = s7_cache._attest(scan, s7_cache._fingerprints(project), cache, "synthetic",
                                s7_cache._driver_hashes(work))
    _skill()[1].write_manifest(detached, manifest)
    paths, path_file = s7_cache._cached_paths("mcgs_pro", manifest, cache)
    options = dict(aglink_cache=str(cache), tia_tags_manifest=str(detached),
                   native_paths=paths, native_paths_file=str(path_file))
    binding = BindingConfig(plc_project_path=str(project), plc_cpu=CPU, hmi_device=DEVICE,
                            hmi_platform="mcgs_pro", hmi_mode="offline_mcp",
                            hmi_driver="siemens_s7plus", hmi_options=options)
    return binding, tags


def tree_bytes(cache):
    # Even the altered image decodes to the same paths. Only its digest distinguishes it.
    tree = wire.codec.SymbolTree.parse(wire.symbol_tree(cpu=CPU)) if cache == OLD_CACHE else grouped()
    tree.by_name()[tree.root].members[0].name = ALIAS
    return wire.directory(((3, tree.encode()),))


def probe(args, cwd, log, timeout, *, metadata=False):
    if Path(args[0]).name == "NativeTreeProbe.exe":
        Path(args[3]).write_bytes(tree_bytes(Path(args[2]).read_bytes()))
    elif metadata:
        paths = Path(args[2][1:]).read_text("utf8").splitlines()
        lines = [f"selected_channel_count={len(paths)}"]
        for i, (path, row) in enumerate(zip(paths, wire.selection().channels, strict=True)):
            lines.extend((f"meta\t{path}\t00\t0\t{int(row.is_array_element)}\t\t{path}\t{path}\t{path}\t",
                          f"record\t{i}\t{path}\t{path}\t{row.hmi_name}\t\t0\t-1\t-1\t1\t{row.access}\t{row.kind}"))
        log.write_text("\n".join(lines), encoding="utf8")


class OpaqueRescanTests(unittest.TestCase):
    def test_inventory_after_add(self):
        self.enterContext(patch.dict(os.environ, MCGS_ENGINEERING_ROOT=str(SCRIPTS.parent)))
        if not sys.flags.isolated:
            # exact_s7_plan requires a disposable interpreter.
            code = ("import sys, unittest\nsys.path.insert(0, sys.argv[1])\n"
                    "unittest.main('tests.test_pro_opaque_rescan', argv=['anonymous'])")
            with tempfile.TemporaryDirectory() as tmp:
                env = os.environ | dict.fromkeys("HOME USERPROFILE APPDATA LOCALAPPDATA TMP TEMP".split(), tmp)
                child = subprocess.run([sys.executable, "-B", "-X", "utf8", "-I", "-c", code, str(SCRIPTS.parents[2])],
                                       cwd=tmp, env=env, timeout=45, capture_output=True, encoding="utf8",
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.assertEqual(child.returncode, 0, child.stderr)
            return

        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]))
        import s7plus_native_source

        self.enterContext(patch.object(s7plus_native_source, "_execute", probe))
        self.enterContext(patch.object(s7_cache, "_tree_payload", self.decode))
        self.enterContext(patch.object(pro, "_worker", self.transport))
        self.enterContext(patch.object(stu, "_worker", self.transport))  # _cached_paths before Python 3.14
        for declared in (CPU, ""):
            with self.subTest(declared=declared), tempfile.TemporaryDirectory() as tmp, chdir(tmp):
                with patch.dict(os.environ, MCGS_S7PLUS_DRIVER_DIR=tmp):
                    self.roundtrip(Path(tmp), declared)

    def decode(self, cache, digest, vendor, work, probe_root):
        data = cache.read_bytes()
        self.assertEqual(sha256(data).hexdigest(), digest)
        self.assertIn(data, (OLD_CACHE, wire.CACHE, OTHER_CACHE))
        return data, tree_bytes(data)

    def transport(self, work, request):
        with chdir(work):
            if "cache_paths" in request:
                return stu._offline_worker(request)
            self.assertEqual((request["selected"], request["comments"], request["inventory"]), ([], [], True))
            self.assertIs(request["dry_run"], True)
            return pro._offline_worker(request)

    def scan(self, binding, target):
        raw = target.parent

        def inputs():
            return {p: p.read_bytes() for p in raw.rglob("*") if p.is_file()}

        saved = inputs()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                rows, info = pro._offline(binding, Path(tmp), target, sha256(saved[target]).hexdigest(),
                                          raw, items=(), inventory=True)
            finally:
                self.assertEqual(inputs(), saved)
                self.assertEqual((Path(tmp) / "input.MCP").read_bytes(), saved[target])
                self.assertFalse((Path(tmp) / "patch").exists())
            self.assertEqual(info["reader"], "jet4")
            return rows

    def roundtrip(self, work, declared):
        from tests.test_pro_guards_v013 import _pro_jet
        import native_tool
        import sync_plc_to_hmi_offline as offline

        binding, tags = source(work)
        options = binding.hmi_options
        self.assertEqual(options["native_paths"], {key: FLAT + "Folder." + key for key in (OLD, ADD)})
        wd = wire.wnd(private=payload(declared=declared, indices=(3,), cache=OLD_CACHE),
                      channels=[wire.channel(FLAT + OLD, "Existing", 9, 2)])
        od = wire.database(wire.record("Existing", 9, 2))
        target = work / "before.MCP"
        target.write_bytes(_pro_jet(od, wd))
        prior = self.scan(binding, target)
        self.assertEqual([(c.hmi_channel_path, c.hmi_var_id) for c in prior], [(FLAT + OLD, 9)])

        original = export(wd, od)
        request = dict(row="1", cpu=CPU, device=DEVICE, inventory=True, policy=binding.s7plus_direction_policy,
                       driver_context=pro._driver_context(binding), comments=[],
                       options=dict(aglink_cache=options["aglink_cache"]))
        before, doc, od = pro._read_export(original, wire.codec, request, pro._manifest(binding, work))
        variables = [HmiVariableRecord(v["name"], v["native_id"], v["native_type"], v["comment"] or "",
                                       v.get("is_system", False),
                                       tuple(c.hmi_channel_path for c in prior if c.hmi_var_id == v["native_id"]))
                     for v in before["variables"]]
        plan, _ = plan_inventory(binding, "anonymous", [], tags, prior, variables, {})
        item, = [i for i in plan.items if i.symbolic_path == ADD]
        self.assertEqual((item.action, item.native_channel_path), (DiffAction.ADD, FLAT + "Folder." + ADD))
        manifest = pro._manifest(binding, work, [item])
        name = pro._add_name(binding, item, item.new_tag)
        request["selected"] = [dict(symbol=ADD, alias=name, id=item.hmi_var_id, locked=item.alias_locked,
                                    reviewed_path=item.native_channel_path, kind=item.new_tag.mcgs_kind,
                                    writable=pro._tia_direction(item.new_tag) != 0, comment="")]
        patch_file, _, evidence = pro._prepare(native_tool, wire.codec, offline, original, doc, od,
                                               request, manifest, before)
        self.assertEqual(set(offline.siemens_expected_delta(patch_file, "1", original.index["sha256"])),
                         {("WndDevice", "1", "lbObjects"), ("System", "ObjData", "lbContext")})
        wd = (patch_file.parent / "WndDevice_1_lbObjects.bin").read_bytes()
        od = (patch_file.parent / "System_ObjData_lbContext.bin").read_bytes()
        after, current, _ = pro._read_export(export(wd, od), wire.codec, request, manifest)
        saved = current.require_selection_source()
        self.assertEqual((saved.indices, saved.cache, saved.project_list[0].name), ((3, 4), wire.CACHE, declared))
        result = channels(after)
        updated, = pro._upserts([item], result, evidence["allocations"], dry_run=False)
        self.assertEqual((updated.canonical_key, updated.hmi_var_id, updated.hmi_channel_path),
                         ("tia::" + ADD, 10, FLAT + ADD))
        self.check_rows(result, name)

        target = work / "after.MCP"
        target.write_bytes(_pro_jet(od, wd))
        with self.subTest(scan="unchanged"):
            self.check_rows(self.scan(binding, target), name)
        self.check_tampering(binding, target)

        # A different embedded TLV 5 can still decode to the very same tree.
        saved.cache = OTHER_CACHE
        current.target().payload = saved.encode()
        altered = work / "altered.MCP"
        altered.write_bytes(_pro_jet(od, current.encode()))
        with self.subTest(tampered="TLV 5"), self.assertRaisesRegex(ValueError, "Ambiguous Pro DB|缓存摘要"):
            self.scan(binding, altered)

    def check_tampering(self, binding, target):
        # Keep the manifest's own digest valid when changing the cache digest.
        options = binding.hmi_options
        cache, detached = Path(options["aglink_cache"]), Path(options["tia_tags_manifest"])
        wrong = json.loads(detached.read_bytes())
        wrong.pop("manifest_sha256")
        wrong["provenance"]["aglink_cache_sha256"] = sha256(OTHER_CACHE).hexdigest()
        rules = _skill()[1]
        forged = rules.canonical_payload(rules.normalize_manifest(wrong)) + b"\n"
        for path, data in ((cache, OTHER_CACHE), (detached, forged)):
            original = path.read_bytes()
            path.write_bytes(data)
            with self.subTest(tampered=path.name), self.assertRaisesRegex(ValueError, "AGLink.*摘要"):
                self.scan(binding, target)
            path.write_bytes(original)

    def check_rows(self, rows, name):
        self.assertEqual([(c.canonical_key, c.hmi_var_id, c.hmi_channel_path, c.hmi_var_name) for c in rows],
                         [("tia::" + OLD, 9, FLAT + OLD, "Existing"), ("tia::" + ADD, 10, FLAT + ADD, name)])
