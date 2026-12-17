"""V14-P1-04: switch CPUs on the actual two-root Pro patch, then scan A again."""
from contextlib import chdir
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

from engine.adapters.hmi import mcgs_pro_bridge as pro, s7_cache
from engine.ir.models import BindingConfig
from tests import test_pro_grouped_readback as grouped
from tests.test_pro_grouped_readback import ADD, ALIAS, CPU, DEVICE, FLAT, OLD, PEER, SCRIPTS, wire


def peer_source(binding, raw, nested):
    raw.mkdir()
    original = Path(binding.plc_project_path).parent
    receipt = json.loads((original / "collector_receipt.json").read_bytes())
    receipt.update(cpu_name="Peer", raw_root=str(raw))
    xml = ElementTree.parse(original / "drive.xml")
    section = xml.find(".//Section")
    section.remove(section.find("Member[@Name='Axes']"))
    xml.write(raw / "drive.xml", encoding="utf8")
    receipt["cache_index"]["drive.xml"].update(folder_path=["Hall", "Rack"] if nested else [],
                                              sha256=pro._sha(raw / "drive.xml"))
    (raw / "collector_receipt.json").write_text(json.dumps(receipt), encoding="utf8")

    # Only B's current source changes. TLV 5 still contains grouped A and flat B.
    tree = grouped.catalog(True, nested=True)
    if nested:
        blocks = tree.by_name()["Peer.Blocks"]
        for folder, name in (("Rack", "Peer.Blocks.Hall.Rack"), ("Hall", "Peer.Blocks.Hall")):
            tree.types += (replace(blocks, name=name),)
            blocks.members = (replace(blocks.members[0], name=folder, type_name=name),)
    cache = raw / "symbols.aglink"
    cache.write_bytes(wire.CACHE + (b"-peer" if nested else b""))
    manifest = s7_cache._attest(s7_cache.scan_manifest(raw, receipt),
                                s7_cache._fingerprints(Path(receipt["project"]["path"])), cache,
                                "synthetic", {"AGLink40.dll": sha256(b"anonymous driver").hexdigest()})
    pro._skill()[1].write_manifest(raw / "source.json", manifest)
    inner = wire.directory(((3, tree.encode()),))
    if s7_cache.interpreters is not None:
        paths, path_file = s7_cache._cached_paths("mcgs_pro", manifest, cache, tree=inner)
    else:
        paths = json.loads(s7_cache._decode_mapping(json.dumps(manifest).encode(), inner, None))
        path_file = raw / "native_paths.json"
        path_file.write_text(json.dumps(paths), encoding="utf8")
    return replace(binding, plc_cpu="Peer", hmi_options=dict(
        aglink_cache=str(cache), tia_tags_manifest=str(raw / "source.json"),
        native_paths=paths, native_paths_file=str(path_file)))


def worker(work, request):
    with chdir(work):
        return pro._offline_worker(request)


class PeerRescanTests(unittest.TestCase):
    def test_saved_roots_replay_independent_folder_chains(self):
        with patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]):
            from pro_s7plus_payload import verify_saved_tree

            raw = grouped.catalog(True, nested=True)
            types = raw.by_name()
            blocks = types["Peer.Blocks"]
            db = types["Peer.Blocks.Drive"]
            db.name = "Peer.Blocks.Cell.Drive"
            raw.types += (replace(blocks, name="Peer.Blocks.Cell",
                                  members=(replace(blocks.members[0], type_name=db.name),)),)
            blocks.members = (replace(blocks.members[0], name="Cell", type_name="Peer.Blocks.Cell"),)

            # Same DB name, different namespaces. Reproduce both saved placements
            # by hand so that the expected archive does not use align_tree.
            owner = grouped.ProDriverPayload.parse(grouped.payload(declared=CPU, indices=()))
            owner.project_list = (wire.codec.SymbolProject("Peer", 1), *owner.project_list)
            owner.tree = wire.codec.SymbolTree.parse(raw.encode())
            saved = owner.tree.by_name()
            for name, folder in (("Peer", ".Cell"), (CPU, ".Hall.Rack")):
                parent = saved[name + ".Blocks"]
                leaf = saved[parent.name + folder]
                parent.members += leaf.members
                leaf.members = ()
            owner.indices = (0, 1, 3)
            original = owner.encode()
            for cpu in (CPU, "Peer"):
                with self.subTest(cpu=cpu):
                    moves = {}
                    decoded = verify_saved_tree(owner.select_cpu(cpu), raw, moves)
                    self.assertEqual(decoded.encode(), owner.tree.encode())
                    self.assertEqual(moves["Line-B.Blocks.Cell." + OLD], PEER)
                    self.assertEqual(moves[grouped.GROUPED + OLD], FLAT + OLD)
                    self.assertEqual(moves[grouped.GROUPED + ADD], FLAT + ADD)
                    self.assertEqual(owner.encode(), original)

    def test_switch_after_grouped_add(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        if not sys.flags.isolated:
            code = ("import sys, unittest; sys.path.insert(0, sys.argv.pop()); "
                    "unittest.main('tests.test_pro_peer_rescan')")
            child = subprocess.run([sys.executable, "-B", "-X", "utf8", "-I", "-c", code, str(SCRIPTS.parents[2])],
                                   cwd=root, capture_output=True, timeout=45, text=True, encoding="utf8",
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.assertEqual(child.returncode, 0, child.stderr)
            return

        self.enterContext(patch.dict(os.environ, MCGS_ENGINEERING_ROOT=str(SCRIPTS.parent)))
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]))
        a = root / "A"
        a.mkdir()
        with chdir(a):
            # Real plan, both serialized deltas, _read_export and non-dry _upserts.
            grouped.GroupedReadbackTests().roundtrip("dual", "flat", cached=True, reuse=False)
        wd = (a / "patch/WndDevice_1_lbObjects.bin").read_bytes()
        od = (a / "patch/System_ObjData_lbContext.bin").read_bytes()
        doc = wire.decode(wd)
        saved = doc.require_selection_source()
        bindings = doc.s7plus_audit(od)["bindings_sha256"]
        self.assertEqual(saved.indices, (0, 1, 3))
        self.assertEqual(doc.target().channels[0].encode(), wire.channel(PEER, "Sibling", 8))
        target = root / "after.MCP"
        target.write_bytes(wd + od)
        binding = BindingConfig(plc_project_path=str(a / "anonymous.ap21"), plc_cpu=CPU, hmi_device=DEVICE,
                                hmi_platform="mcgs_pro", hmi_mode="offline_mcp", hmi_driver="siemens_s7plus",
                                hmi_options=dict(aglink_cache=str(a / "symbols.aglink"),
                                                 tia_tags_manifest=str(a / "source.json")))
        flat = peer_source(binding, root / "flat", False)
        peer = peer_source(binding, root / "grouped", True)
        self.assertEqual(flat.hmi_options["native_paths"], {OLD: PEER})
        self.assertEqual(peer.hmi_options["native_paths"], {OLD: "Line-B.Blocks.Hall.Rack." + OLD})

        def decode(cache, digest, *args):
            data = cache.read_bytes()
            self.assertEqual((data, sha256(data).hexdigest()), (wire.CACHE, digest))
            return data, wire.directory(((3, grouped.catalog(True, nested=True).encode()),))

        def jet(source, digest, family):
            data = source.read_bytes()
            self.assertEqual((sha256(data).hexdigest(), family), (digest, "Pro"))
            return grouped.export(data[:-len(od)], data[-len(od):])

        self.enterContext(patch("engine.adapters.hmi.jet_inventory.JetInventory", jet))
        self.enterContext(patch.object(s7_cache, "_vendor", return_value=root))
        self.enterContext(patch.object(s7_cache, "_tree_payload", decode))
        self.enterContext(patch.object(pro, "_worker", worker))

        def scan(config, project=target):
            raw = Path(config.hmi_options["tia_tags_manifest"]).parent
            with tempfile.TemporaryDirectory() as work:
                return pro._offline(config, Path(work), project, pro._sha(project), raw,
                                    items=(), inventory=True)

        paths = (PEER, FLAT + OLD, FLAT + ADD)
        names = ("Sibling", "Existing", doc.target().channels[2].hmi_name.value)
        for config, alias, symbols in (
                (flat, "Line-B", (OLD, *paths[1:])),
                # No saved B projection proves the new folders. Keep the full native key.
                (peer, "Line-B", paths),
                (binding, ALIAS, (PEER, OLD, ADD))):
            with self.subTest(root=alias, keys=symbols):
                rows, info = scan(config)
                self.assertEqual((info["reader"], info["cpu"], info["root_alias"], rows.root_alias),
                                 ("jet4", config.plc_cpu, alias, alias))
                self.assertEqual(info["bindings_sha256"], bindings)
                self.assertEqual([v["native_id"] for v in info["variables"]], [0, 8, 9, 10])
                self.assertEqual([(c.hmi_var_id, c.hmi_var_name, c.hmi_channel_path, c.canonical_key) for c in rows],
                                 list(zip((8, 9, 10), names, paths, ("tia::" + s for s in symbols), strict=True)))

        # Swap the two identically named PLC leaves without changing the host channels.
        saved.indices = (1, 0, 3)
        doc.target().payload = saved.encode()
        forged = root / "cross-root.MCP"
        forged.write_bytes(doc.encode() + od)
        with self.subTest(tamper="slots"), self.assertRaisesRegex(ValueError, "scalar index .* differs from host"):
            scan(peer, forged)

        # Keep every path and slot valid but point A's MotorA at B's lookalike type.
        saved.indices = (0, 1, 3)
        drive = saved.tree.by_name()[CPU + ".Blocks.Hall.Rack.Drive"]
        drive.members[0].type_name = "Peer.Blocks.Drive.MotorA"
        doc.target().payload = saved.encode()
        changed = doc.encode()
        self.assertEqual(wire.decode(changed).s7plus_audit(od)["bindings_sha256"], bindings)
        forged.write_bytes(changed + od)
        with self.subTest(tamper="type"), self.assertRaisesRegex(ValueError, "saved projection|invalidate an existing"):
            scan(peer, forged)
