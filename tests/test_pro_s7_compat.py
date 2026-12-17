"""Anonymous wire fixtures for Pro compatibility. No project or editor is required."""
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from struct import pack
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from engine.adapters.hmi import native_aliases as aliases
from engine.adapters.hmi.mcgs_pro_comments import online_actions
from engine.core.errors import user_message
from engine.core.naming import native_name, pro_paths

SCRIPTS = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts"
# A previous suite may have cached the wire fixture and restored sys.path.
# Import its codec dependencies explicitly, independent of discovery order.
with patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]):
    import test_offline_pro_s7plus_sync as wire
    from pro_s7plus_payload import ProDriverPayload, align_tree, project_path, table_manifest
    from mcs_device_s7plus import SymbolTree, TypeMember

CPU = "CPU-02_车间"
ALIAS = "Line-A"


def payload(*, alias=ALIAS, cpu=CPU, declared="", flags=1, cache=wire.CACHE, indices=(3, 4)):
    tree = wire.symbol_tree(cpu=cpu).replace(wire.utf8("PLC"), wire.utf8(alias), 1)
    raw = wire.payload(indices, tree=tree, cache=cache)
    outer = wire.codec.TlvContainer.parse(raw[16:-4])
    outer.set_payload(10, wire.words(1) + wire.utf8(declared) + wire.words(flags))
    body = outer.encode()
    return wire.words(len(body), 2, len(body), 0) + body + wire.words(0)


def grouped(ambiguous=False):
    tree = SymbolTree.parse(wire.symbol_tree(cpu=CPU))
    blocks = tree.by_name()["blocks"]
    folder = replace(blocks, name="folder")
    tree.types = (*tree.types, folder)
    blocks.members = (TypeMember("Folder", "folder", "", 0),)
    if ambiguous:
        blocks.members += (TypeMember("Other", "folder", "", 0),)
    return tree


def folder_inventory(*, axes=((-1,), (0,)), **overrides):
    from engine.adapters.plc.simaticml import _skill

    # Run the actual XML author and digest checks. A hand-written tag list
    # must not suffice to turn a structure into a top-level DB.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        xml = root / "opaque.xml"
        bounds = "-1..0" if len(axes[0]) == 1 else "-1..0,2..3"
        extra = '<Member Name="另一个" Datatype="Array[-5..-4] of Real"/>' if (-5,) in axes else ""
        xml.write_text(f"""<SW.Blocks.GlobalDB Name="DB" Number="17"><AttributeList><Interface>
            <Sections><Section Name="Static">
              <Member Name="温度" Datatype="Array[{bounds}] of Real"
                      ExternalAccessible="true" ExternalWritable="true"/>
              {extra}
            </Section></Sections></Interface></AttributeList></SW.Blocks.GlobalDB>""", encoding="utf8")
        receipt = dict(schema="tia-openness-collector/v1", ok=True, command="export", access_mode="attach",
                       cpu_name=CPU, project=dict(path=str(root / "demo.ap21"), is_modified=False),
                       capture=dict(complete=True, preview_only=False, saved_revision_stable=True,
                                    save_state_known=True, db_inventory=["DB"]),
                       cache_index={xml.name: dict(collection="db", name="DB", source_name="DB",
                                      folder_path=["Folder"], sha256=sha256(xml.read_bytes()).hexdigest())})
        (root / "collector_receipt.json").write_text(json.dumps(receipt), encoding="utf8")
        manifest = _skill()[1].build_native_manifest(root)
        manifest.pop("manifest_sha256")
        manifest["provenance"]["aglink_cache_sha256"] = sha256(wire.CACHE).hexdigest()
        manifest = _skill()[1].normalize_manifest(manifest)
    if len(axes) == 1:
        manifest["tags"] = [row for row in manifest["tags"] if tuple(row["symbol_parts"][-1]) in axes]
    for row in manifest["tags"]:
        row.update(overrides)
    return manifest


def multi_cpu_inputs():
    """Two physically distinct table groups, including an overlapping dotted alias."""
    owner = ProDriverPayload.parse(payload(indices=()))
    tree = owner.tree
    types = tree.by_name()
    types[tree.root].members += (TypeMember("Line-A.Blocks", "Peer", "", 0),)
    groups = tuple(replace(m, type_name="peer_tables" if m.name == "Tags" else m.type_name)
                   for m in types[CPU].members)
    tree.types += (replace(types[CPU], name="Peer", members=groups),
                   replace(types["tables"], name="peer_tables",
                           members=(TypeMember("旧表", "table", "", 0),)))
    owner.project_list = (wire.codec.SymbolProject(CPU, 1), wire.codec.SymbolProject("Peer", 1))
    incoming = SymbolTree.parse(tree.encode())
    current = incoming.by_name()
    for root in current[tree.root].members:
        root.name = "raw-" + root.type_name
        for group in current[root.type_name].members:
            group.name = group.name.swapcase()
    current["peer_tables"].members[0].name = "新表"
    return owner, incoming


def grouped_tag_units():
    owner = ProDriverPayload.parse(payload(indices=(1,)))
    types = owner.tree.by_name()
    owner.tree.types += (replace(types["tables"], name="unit_tables"),)
    types["tables"].members = (TypeMember("Unit-A", "unit_tables", "", 0),)
    incoming = SymbolTree.parse(owner.tree.encode())
    incoming.by_name()["tables"].members[0].name = "Unit-B"
    return owner, incoming


def managed_fixture(folder):
    """Create input for ProS7ManagedChecks using only artificial identifiers."""
    folder = Path(folder)
    folder.mkdir()
    (folder / "payload.bin").write_bytes(payload())
    (folder / "channels.tsv").write_text("".join(
        f"{ALIAS}.Blocks.DB.温度[{i}]\t2\t9\tshared\n" for i in (-1, 0)), encoding="utf8")
    (folder / "identity.txt").write_text(f"{CPU}\n{ALIAS}\nTrue\n", encoding="utf8")
    owner, incoming = multi_cpu_inputs()
    expanded = SymbolTree.parse(incoming.encode())
    expanded.by_name()["data"].members += (TypeMember("New", "Bool", "", 0),)
    expanded.by_name()["table"].members += (TypeMember("Y", "Bool", "", 0),)
    for label, tree in (("prior", owner.tree), ("incoming", incoming), ("expanded", expanded),
                        ("flat", ProDriverPayload.parse(payload()).tree), ("nested", grouped()),
                        ("missing", SymbolTree.parse(wire.symbol_tree(cpu=CPU)))):
        (folder / f"multi-{label}.bin").write_bytes(wire.directory(((3, tree.encode()),)))
    incoming.by_name()["arr"].dimensions = ((-1, 0), (2, 3))
    (folder / "multi-rank.bin").write_bytes(wire.directory(((3, incoming.encode()),)))
    owner, incoming = grouped_tag_units()
    for label, tree in (("unit", owner.tree), ("other-unit", incoming)):
        (folder / f"multi-{label}.bin").write_bytes(wire.directory(((3, tree.encode()),)))
    peer = wire.token(b"CDevDll") + wire.leaf(name="Dev1")
    second = pack("<H", 0x8001) + wire.leaf(name="Dev2")
    raw = wire.document(peer, second)
    with patch.object(sys, "path", [str(SCRIPTS / "native"), *sys.path]):
        doc = wire.decode(raw).select("Dev2")
        post = wire.plan(wd=raw, selector=doc.selector(doc.target()), explicit_tags=[wire.TEXT])
        (folder / "peer.bin").write_bytes(doc.leaves()[0].encode())
        (folder / "peer-after.bin").write_bytes(doc.reparse(post["new_wd_raw"]).leaves()[0].encode())
    for name, bad in (("flags", payload(flags=0)), ("cpu", payload(declared="Other")),
                      ("cache", payload(cache=b"x")), ("duplicate", payload(indices=(3, 3)))):
        (folder / ("reject-" + name + ".bin")).write_bytes(bad)


def grouped_catalog(*, compact=False, nested=False, move_types=None):
    """A device type declaration, an instance and a bounded array of it."""
    from mcs_device_s7plus import SymbolType

    nodes = []

    def struct(name, *pairs):
        nodes.append(SymbolType(2, 20, name, "", 0, 2, members=tuple(
            TypeMember(k, v, "", 0) for k, v in pairs)))
        return name

    blocks, udts = CPU + ".Blocks", CPU + ".UDTs"
    db = blocks + (".Hall.Rack" if nested else "") + ".Drive"
    if move_types is None:
        move_types = nested
    declared = udts + (".Library.Motion" if move_types else "") + ".Motor"
    nodes.append(SymbolType(0, 0, "Bool", "", 1, 2))
    if compact:
        actual = struct(db + ".MotorA", ("Enable", "Bool"))
        element = struct(db + ".Axes[-1]", ("Enable", "Bool"))
        struct(udts)
    else:
        actual = element = struct(declared, ("Enable", "Bool"))
        if move_types:
            struct(udts, ("Library", struct(udts + ".Library", ("Motion", struct(
                udts + ".Library.Motion", ("Motor", declared))))))
        else:
            struct(udts, ("Motor", declared))
    array = "ARRAY [-1..0] of " + element
    nodes.append(SymbolType(1, 19, array, "", 0, 2, element, ((-1, 0),)))
    struct(db, ("MotorA", actual), ("Axes", array))
    if nested:
        struct(blocks, ("Hall", struct(blocks + ".Hall", ("Rack", struct(
            blocks + ".Hall.Rack", ("Drive", db))))))
    else:
        struct(blocks, ("Drive", db))
    struct(CPU, ("Blocks", blocks), ("UDTs", udts))
    struct("Root", (ALIAS, CPU))
    return SymbolTree("Root", tuple(nodes))


class ProNamespaceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]))
        self.owner = ProDriverPayload.parse(payload(indices=(0, 1, 2)))
        self.owner.tree = grouped_catalog()
        self.owner = ProDriverPayload.parse(self.owner.encode())
        self.raw = grouped_catalog(nested=True)
        self.cache = wire.CACHE + b"-current"

    def align(self, tree, **kwargs):
        from pro_s7plus_payload import decoded_tree_proof
        evidence = decoded_tree_proof(self.cache, tree)
        return align_tree(self.owner, tree, cache=self.cache, provenance=evidence, **kwargs)

    def test_compact_cache_expands_udt_and_array_only_for_exact_saved_instance(self):
        from pro_s7plus_payload import verify_saved_tree
        tree = grouped_catalog(compact=True)
        self.assertEqual(verify_saved_tree(self.owner, tree).encode(), tree.encode())
        with self.assertRaisesRegex(ValueError, "invalidate"):
            self.align(tree)
        for change in ("axis", "access", "field", "different-instance", "alias-collision"):
            bad = grouped_catalog(compact=True)
            types = bad.by_name()
            if change == "axis":
                next(t for t in bad.types if t.kind == 1).dimensions = ((0, 1),)
            elif change == "access":
                types["Bool"].access = 0
            elif change == "field":
                types[CPU + ".Blocks.Drive.MotorA"].members[0].name = "Start"
            elif change == "different-instance":
                types[CPU + ".Blocks.Drive"].members[0].type_name = CPU + ".Blocks.Drive.Axes[-1]"
            else:
                types["Root"].members += (TypeMember(ALIAS.lower(), CPU, "", 0),)
            with self.subTest(change=change), self.assertRaises(ValueError):
                verify_saved_tree(self.owner, bad)

    def test_g2_namespace_relocation_bound_indices_and_second_read(self):
        from pro_s7plus_payload import verify_saved_tree
        moves = {}
        tree = self.align(self.raw, moves=moves)
        original = self.owner.scalar_paths()[:3]
        self.assertEqual([moves[p] for p in moves if ".Hall.Rack." in p], list(original))
        self.assertEqual(moves[f"{ALIAS}.Blocks.Hall.Rack.Drive.Axes[-1].Enable"],
                         f"{ALIAS}.Blocks.Drive.Axes[-1].Enable")
        post = replace(self.owner, tree=tree, cache=self.cache)
        self.assertEqual(verify_saved_tree(post, self.raw).encode(), tree.encode())
        self.assertEqual(post.scalar_paths()[:3], original)
        self.assertNotEqual(post.tree.encode(), self.raw.encode())

    def test_projected_saved_path_is_not_authority_for_another_cache_or_parent(self):
        from pro_s7plus_payload import decoded_tree_proof, verify_saved_tree
        post = replace(self.owner, tree=self.align(self.raw), cache=self.cache)
        swapped = self.cache + b"-unrelated"
        with self.assertRaisesRegex(ValueError, "Ambiguous Pro DB"):
            align_tree(post, self.raw, cache=swapped, provenance=decoded_tree_proof(swapped, self.raw))
        flat = grouped_catalog(nested=True)
        top = flat.by_name()[CPU + ".Blocks"]
        top.members = (TypeMember("Hall.Rack", CPU + ".Blocks.Hall.Rack", "", 0),)
        with self.assertRaises(ValueError):
            verify_saved_tree(post, flat)

    def test_data_bearing_or_restricted_parents_do_not_prove_an_organization_folder(self):
        for field, value in (("access", 0), ("byte_size", 64), ("auxiliary", 1)):
            bad = grouped_catalog(nested=True)
            parent = bad.by_name()[CPU + ".Blocks.Hall"]
            setattr(parent.members[0] if field == "auxiliary" else parent, field, value)
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.align(bad)
        altered = grouped_catalog()
        altered.by_name()[CPU + ".Blocks.Drive"].access = 0
        with self.assertRaisesRegex(ValueError, "invalidate"):
            self.align(altered)

    def test_full_group_rename_cannot_grant_from_detached_or_changed_cache(self):
        from pro_s7plus_payload import decoded_tree_proof
        good = decoded_tree_proof(self.cache, self.raw)
        for evidence in ({}, dict(good, cache_sha256="a"*64), dict(good, decoded_tree_sha256="b"*64)):
            with self.subTest(evidence=evidence), self.assertRaisesRegex(ValueError, "Ambiguous Pro DB"):
                align_tree(self.owner, self.raw, cache=self.cache, provenance=evidence)
        with self.assertRaises(ValueError):
            self.align(self.raw, manifest=dict(folder_inventory(), provenance={}))

    def test_nested_folders_attested_xml_keeps_the_original_cache_requirement(self):
        from engine.adapters.plc.simaticml import _skill
        from engine.adapters.hmi import mcgs_pro_bridge as pro

        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        xml = folder / "drive.xml"
        xml.write_text("""<SW.Blocks.GlobalDB Name="Drive" Number="17"><AttributeList><Interface>
          <Sections><Section Name="Static">
          <Member Name="MotorA" Datatype="Struct"><Member Name="Enable" Datatype="Bool"/></Member>
          <Member Name="Axes" Datatype="Array[-1..0] of Struct"><Member Name="Enable" Datatype="Bool"/></Member>
          </Section></Sections></Interface></AttributeList></SW.Blocks.GlobalDB>""", encoding="utf8")
        receipt = dict(schema="tia-openness-collector/v1", ok=True, command="export", access_mode="attach",
                       cpu_name=CPU, project=dict(path=str(folder / "demo.ap21"), is_modified=False),
                       capture=dict(complete=True, preview_only=False, saved_revision_stable=True,
                                    save_state_known=True, db_inventory=["Drive"]),
                       cache_index={xml.name: dict(collection="db", name="Drive", source_name="Drive",
                                    folder_path=["Hall", "Rack"], sha256=sha256(xml.read_bytes()).hexdigest())})
        (folder / "collector_receipt.json").write_text(json.dumps(receipt), encoding="utf8")
        manifest = _skill()[1].build_native_manifest(folder)
        manifest.pop("manifest_sha256")
        self.assertEqual(len(manifest["tags"]), 3)
        with self.assertRaisesRegex(ValueError, "cache"):
            self.align(self.raw, manifest=manifest)
        manifest["provenance"]["aglink_cache_sha256"] = sha256(self.cache).hexdigest()
        manifest = _skill()[1].normalize_manifest(manifest)
        moves = {}
        aligned = self.align(self.raw, manifest=manifest, moves=moves)
        paths = wire.codec._tree_paths(aligned)[0]
        projected = table_manifest(manifest, paths, moves, cache=self.cache)
        self.assertTrue(all(row["folder_path"] == [] for row in projected["tags"]))
        symbols = [t["plc_tag"] for t in manifest["tags"]]
        owners = pro._project_selected_paths(self.owner, self.raw, manifest, symbols, cache=self.cache)
        self.assertEqual(set(owners), set(symbols))
        unchanged_udts = grouped_catalog(nested=True, move_types=False)
        with self.assertRaisesRegex(ValueError, "Ambiguous Pro DB"):
            self.align(unchanged_udts)
        self.assertEqual(self.align(unchanged_udts, manifest=manifest).by_name()[CPU + ".Blocks"]
                         .members[-1].name, "Drive")
        self.assertEqual({m["path"] for m in owners.values()}, set(self.owner.scalar_paths()[:3]))
        self.assertTrue(all(".Hall.Rack." in m["raw"] for m in owners.values()))
        with self.assertRaisesRegex(ValueError, "cache"):
            pro._project_selected_paths(self.owner, self.raw, manifest, symbols, cache=b"AGLINK\0\0other")

    def test_group_rejects_nested_aggregate_or_unrelated_udt_or_partial_catalog(self):
        for change in ("udt", "axis", "member", "scalar-parent", "extra-db", "spelling", "type", "peer"):
            bad = grouped_catalog(nested=True)
            by = bad.by_name()
            folder = by[CPU + ".Blocks.Hall.Rack"]
            if change == "udt":
                moved = by[CPU + ".Blocks.Hall.Rack.Drive"]
                moved.name = CPU + ".UDTs.Inline"
                folder.members[0].type_name = moved.name
            elif change == "axis":
                next(t for t in bad.types if t.kind == 1).dimensions = ((-1, 1),)
            elif change == "member":
                by[CPU + ".UDTs.Library.Motion.Motor"].members[0].auxiliary = 1
            elif change == "scalar-parent":
                by[CPU + ".Blocks.Hall"].members += (TypeMember("Value", "Bool", "", 0),)
            elif change == "extra-db":
                extra = replace(folder, name=folder.name + ".Other", members=(TypeMember("Value", "Bool", "", 0),))
                bad.types += (extra,)
                folder.members += (TypeMember("Other", extra.name, "", 0),)
            elif change == "spelling":
                folder.members += (TypeMember("drive", folder.members[0].type_name, "", 0),)
            elif change == "type":
                by["Bool"].type_code = 3
            else:
                by[CPU + ".Blocks"].members += (TypeMember("Peer", folder.name, "", 0),)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.align(bad, retired=set())


class ProPayloadTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]))

    def test_empty_directory_preserves_all_twelve_bytes(self):
        for cpu in (CPU, "1234", "组装_02", "A-B"):
            for alias in (cpu, ALIAS, "PLC"):
                raw = payload(alias=alias, cpu=cpu)
                owner = ProDriverPayload.parse(raw)
                self.assertEqual((owner.cpu, owner.alias), (cpu, alias))
                self.assertEqual(owner.outer.get(10).payload, wire.words(1, 0, 1))
                self.assertEqual(owner.encode(), raw)
                self.assertEqual(ProDriverPayload.parse(payload(cpu=cpu, declared=cpu)).cpu, cpu)

    def test_reject_unattested_or_inconsistent_roots(self):
        for raw in (payload(flags=0), payload(declared="Other"), payload(alias=""),
                    payload(cache=b"\0", indices=()), payload(indices=(3, 3))):
            with self.assertRaises(ValueError):
                ProDriverPayload.parse(raw)
        owner = ProDriverPayload.parse(payload())
        owner.tree.by_name()[owner.tree.root].members *= 2
        with self.assertRaises(ValueError):
            owner.encode()

    def test_group_alignment_checks_each_index_type_and_identity(self):
        owner = ProDriverPayload.parse(payload())
        projected = align_tree(owner, grouped(), manifest=folder_inventory(), cache=wire.CACHE)
        self.assertEqual(wire.codec._tree_paths(projected)[0].keys(),
                         wire.codec._tree_paths(owner.tree)[0].keys())
        for bad in (grouped(True), SymbolTree.parse(wire.symbol_tree(cpu="Other"))):
            with self.assertRaises(ValueError):
                align_tree(owner, bad, manifest=folder_inventory(), cache=wire.CACHE)
        for target, field, value in (("arr", "dimensions", ((0, 1),)),
                                     ("Real", "type_code", 10), ("Real", "byte_size", 8)):
            tree = grouped()
            setattr(tree.by_name()[target], field, value)
            with self.assertRaises(ValueError):
                align_tree(owner, tree, cache=wire.CACHE, manifest=folder_inventory())

    def test_grouped_dtos_plan_by_symbol_not_ordinal(self):
        old = ALIAS + ".Blocks.DB.温度[-1]"
        saved = wire.wnd(private=payload(indices=(3,)), channels=(wire.channel(old, "Existing", 9, 2),))
        data = wire.database(wire.record("Existing", 9, 2))
        sample = wire.selection()
        channels = tuple(replace(ch, path=ch.path.replace(".Blocks.DB.", ".Blocks.Folder.DB."))
                         for ch in reversed(sample.channels))
        incoming = replace(sample, tree=grouped(), channels=channels)
        moves = {}
        inventory = folder_inventory()
        tree = align_tree(ProDriverPayload.parse(payload(indices=(3,))), incoming.tree, moves,
                          manifest=inventory, cache=wire.CACHE)
        adjusted, (paths, _) = wire.codec.selected_catalog(incoming, tree, CPU, moves)
        selected = project_path("PLC.Blocks.Folder.DB.温度[0]", moves)
        manifest = table_manifest(inventory, paths, moves, cache=wire.CACHE)
        self.assertEqual(inventory["tags"][0]["folder_path"], ["Folder"])
        self.assertEqual(manifest["tags"][0]["folder_path"], [])
        raw_tag = "PLC.Blocks.Folder.DB.温度[0]"
        plan = wire.plan(wd=saved, od=data, native=incoming, manifest=inventory, explicit_tags=[raw_tag])
        staged = replace(adjusted, provenance={"projected_prefixes": moves})
        via_probe = wire.plan(wd=saved, od=data, native=staged, manifest=inventory, explicit_tags=[selected])
        self.assertEqual(via_probe["new_wd_raw"], plan["new_wd_raw"])
        self.assertEqual(via_probe["allocated_objects"], plan["allocated_objects"])
        self.assertEqual(plan["allocated_objects"][0]["path"], ALIAS + ".Blocks.DB.温度[0]")
        self.assertEqual(plan["allocated_objects"][0]["planned_access"], 2)
        result = wire.decode(plan["new_wd_raw"]).require_selection_source()
        self.assertEqual(result.outer.get(10).payload, wire.words(1, 0, 1))
        self.assertEqual(result.indices, (3, 4))
        # Supplying already-projected DTOs for the raw tree used to look valid
        # after the rewrite, even without evidence for the actual source path.
        forged = replace(incoming, channels=adjusted.channels)
        with self.assertRaisesRegex(ValueError, "before projection"):
            wire.plan(wd=saved, od=data, native=forged, manifest=inventory, explicit_tags=[raw_tag])
        inventory["tags"][0]["external_flags"] = {"ExternalAccessible": False}
        for native, tag in ((incoming, raw_tag), (staged, selected)):
            with self.assertRaisesRegex(ValueError, "existing channel"):
                wire.plan(wd=saved, od=data, native=native, manifest=inventory, explicit_tags=[tag])

    def test_dotted_root_group_totals_and_udt_exclusion_match_plain_root(self):
        for alias in ("PLC", "Area.1", "区域.一-2.Blocks"):
            tree = SymbolTree.parse(wire.symbol_tree())
            tree.by_name()[tree.root].members[0].name = alias
            saved = wire.wnd(private=wire.payload(tree=tree.encode()))
            plan = wire.plan(wd=saved)
            self.assertEqual(plan["added_channels_by_group"], {"Tags": 2, "Blocks": 3})
            self.assertEqual(plan["skipped_udts"], 1)
            tags = [c.plc_tag.value for c in wire.decode(plan["new_wd_raw"]).target().channels]
            self.assertEqual(tags, [alias + p[3:] for p in wire.PATHS[1:]])
            with self.assertRaisesRegex(ValueError, "udt_definition"):
                wire.plan(wd=saved, explicit_tags=[wire.TEMPLATE])
            include = wire.plan(wd=saved, explicit_tags=[wire.TEMPLATE], include_udts=True)
            self.assertEqual(include["added_channels_by_group"], {"UDTs": 1})
            self.assertEqual(include["allocated_objects"][0]["path"], alias + wire.TEMPLATE[3:])

    def test_write_only_native_direction_requires_an_explicit_policy_or_tia_permission(self):
        sample = wire.selection()
        incoming = replace(sample, channels=tuple(
            replace(row, access=1) if row.path == wire.TEXT else row for row in sample.channels))
        with self.assertRaisesRegex(ValueError, "manifest_access_denied"):
            wire.plan(native=incoming, explicit_tags=[wire.TEXT])
        plan = wire.plan(native=incoming, explicit_tags=[wire.TEXT], direction_policy="native")
        self.assertEqual(plan["allocated_objects"][0]["planned_access"], 1)

    def test_renaming_shared_folder_would_corrupt_unselected_root(self):
        owner = ProDriverPayload.parse(payload())
        tree = grouped()
        types = tree.by_name()
        types[tree.root].members += (TypeMember("PLC.Blocks", "Peer", "", 0),)
        tree.types += (replace(types[CPU], name="Peer"),)
        before = tree.encode()
        with self.assertRaisesRegex(ValueError, "original scalar identities"):
            align_tree(owner, tree, cache=wire.CACHE, manifest=folder_inventory())
        self.assertEqual(tree.encode(), before)

    def test_root_alias_swap_uses_exact_raw_membership_even_with_dots(self):
        owner = ProDriverPayload.parse(payload(alias="Line-A", indices=(3,)))
        original = owner.tree.by_name()
        original[owner.tree.root].members += (TypeMember("Line-A.Blocks", "Peer", "", 0),)
        owner.tree.types += (replace(original[CPU], name="Peer"),)
        owner.project_list = (wire.codec.SymbolProject(CPU, 1), wire.codec.SymbolProject("Peer", 1))
        tree = SymbolTree.parse(owner.tree.encode())
        first, peer = tree.by_name()[tree.root].members
        first.name, peer.name = peer.name, first.name
        moves = {}
        result = align_tree(owner, tree, moves, cpu=CPU)
        self.assertEqual(result.encode(), owner.tree.encode())
        for suffix in (".Tags.表一.输入", ".Blocks.DB.温度[-1]", ".UDTs.模板.定义"):
            self.assertEqual(project_path("Line-A" + suffix, moves), "Line-A.Blocks" + suffix)
            self.assertEqual(project_path("Line-A.Blocks" + suffix, moves), "Line-A" + suffix)

    def test_no_implicit_db_lift_even_for_an_unrelated_selected_tag(self):
        old = ALIAS + ".Blocks.DB.温度[-1]"
        saved = wire.wnd(private=payload(indices=(3,)), channels=(wire.channel(old, "Existing", 9, 2),))
        tree = grouped()
        tree.by_name()["blocks"].members[0].name = "OtherDB"
        sample = wire.selection()
        channels = tuple(replace(ch, path=ch.path.replace(".Blocks.DB.", ".Blocks.OtherDB.DB."))
                         for ch in sample.channels)
        with self.assertRaisesRegex(ValueError, "Ambiguous Pro DB"):
            wire.plan(wd=saved, od=wire.database(wire.record("Existing", 9, 2)),
                      native=replace(sample, tree=tree, channels=channels), explicit_tags=[wire.INPUT])
        owner = ProDriverPayload.parse(payload())
        for evidence in (None, folder_inventory(unit_name="Unit"), folder_inventory(folder_path=[]),
                         folder_inventory(folder_path=["NotFolder"]), folder_inventory(db_number=None),
                         folder_inventory(gvl="db"), folder_inventory(axes=((-1,),)),
                         folder_inventory(container_kind="udt"),
                         dict(folder_inventory(), plc={"name": "OtherCPU"})):
            with self.subTest(evidence=evidence), self.assertRaises(ValueError):
                align_tree(owner, grouped(), manifest=evidence, retired=set(), cache=wire.CACHE)
        incorrect = folder_inventory()
        incorrect["tags"].append(dict(incorrect["tags"][0], db_number=18))
        with self.assertRaises(ValueError):
            align_tree(owner, grouped(), manifest=incorrect, cache=wire.CACHE)

    def test_prepare_selection_binds_db_lift_to_actual_staged_cache(self):
        import s7plus_native_source as source

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cache = root / "anonymous.aglink"
        manifest = folder_inventory()
        wd = wire.wnd(private=payload(indices=(3,), declared=CPU),
                      channels=[wire.channel(ALIAS + ".Blocks.DB.温度[-1]", "温度", 9, 2)])
        queried = []

        def anonymous_probe(command, cwd, log, timeout, *, metadata=False):
            if log.name == "native_tree.log":
                Path(command[3]).write_bytes(wire.directory(((3, grouped().encode()),)))
            elif metadata:
                paths = Path(command[2][1:]).read_text(encoding="utf8").splitlines()
                queried.append(paths)
                lines = [f"selected_channel_count={len(paths)}"]
                for i, (path, row) in enumerate(zip(paths, wire.selection().channels, strict=True)):
                    lines += [f"record\t{i}\t{path}\t{path}\t{row.hmi_name}\t\t0\t-1\t-1\t1\t2\t{row.kind}",
                              f"meta\t{path}\t0\t0\t{int('[' in path)}\t\t{path}\t{path}\t{path}\t"]
                log.write_text("\n".join(lines), encoding="utf8")

        kwargs = dict(wd_raw=wd, work_dir=root, project_family="Pro", driver_dir=root, aglink_cache=cache)
        with patch.object(source, "stage_driver", return_value={"anonymous.ui": "f"*64}), \
                patch.object(source, "_execute", side_effect=anonymous_probe):
            cache.write_bytes(wire.CACHE)
            with self.assertRaisesRegex(ValueError, "cache"):
                source.prepare_selection(**kwargs, manifest=dict(manifest, provenance={}))
            self.assertFalse(queried)
            for data in (wire.CACHE+b"-other", wire.CACHE):
                cache.write_bytes(data)
                try:
                    result = source.prepare_selection(**kwargs, manifest=manifest)
                except ValueError as exc:
                    if data == wire.CACHE:
                        raise
                    self.assertIn("cache", str(exc))
                    continue
                self.assertEqual(queried[-1], [r.path for r in result.channels])
                tag = result.channels[4].path
                options = dict(wd=wd, od=wire.database(wire.record("温度", 9, 2)), native=result,
                               manifest=manifest, explicit_tags=[tag], direction_policy="native")
                if data != wire.CACHE:
                    self.assertIn(".Folder.DB.", tag)
                    with self.assertRaisesRegex(ValueError, "cache"):
                        wire.plan(**options)
                else:
                    plan = wire.plan(**options)
                    self.assertEqual(plan["allocated_objects"][0]["path"], ALIAS + ".Blocks.DB.温度[0]")
                    self.assertEqual(wire.decode(plan["new_wd_raw"]).require_selection_source().indices, (3, 4))

    def test_db_lift_requires_current_cache_even_for_same_cpu_and_identical_arrays(self):
        import native_tool

        owner = ProDriverPayload.parse(payload())
        source, moves = folder_inventory(), {}
        raw = grouped()
        after = align_tree(owner, raw, moves, manifest=source, cache=wire.CACHE)
        paths = wire.codec.root_catalog(after, CPU)[0]
        detached = dict(source, provenance={})
        self.assertEqual(native_tool.check_s7plus_manifest_source(detached, None, None, None),
                         "detached_manifest_no_fingerprint")
        other = wire.CACHE + b"-same-shape-other-version"
        for inventory, cache, proof in (
                (detached, wire.CACHE, {}), (source, None, {}),
                (source, other, dict(cache_sha256=sha256(other).hexdigest())),
                (source, wire.CACHE, dict(cache_sha256=sha256(other).hexdigest())),
                (detached, other, dict(cache_snapshot_matched=True, cache_sha256=sha256(other).hexdigest()))):
            with self.subTest(cache=cache, proof=proof):
                with self.assertRaisesRegex(ValueError, "cache"):
                    align_tree(owner, raw, manifest=inventory, cache=cache, provenance=proof, retired=set())
                with self.assertRaisesRegex(ValueError, "cache"):
                    table_manifest(inventory, paths, moves, cache=cache, provenance=proof)
        self.assertEqual(align_tree(owner, owner.tree, manifest=detached).encode(), owner.tree.encode())

    def test_db_lift_accepts_only_matching_full_staged_receipt_snapshot(self):
        from s7plus_aglink import expected_staging

        owner = ProDriverPayload.parse(payload())
        snapshot = {"Demo.ap21": "a"*64, "System/PEData.plf": "b"*64}
        data = dict(folder_inventory(), provenance=dict(snapshot_files_sha256=snapshot))
        proof = dict(cache_sha256=sha256(wire.CACHE).hexdigest(), cache_receipt_sha256="f"*64,
                     cache_source_sha256="a"*64, staged_project_pre_post_sha256=expected_staging(snapshot, False))
        after = align_tree(owner, grouped(), manifest=data, cache=wire.CACHE, provenance=proof)
        self.assertEqual(wire.codec._tree_paths(after), wire.codec._tree_paths(owner.tree))
        proof["staged_project_pre_post_sha256"]["system/pedata.plf"] = "c"*64
        with self.assertRaisesRegex(ValueError, "snapshot"):
            align_tree(owner, grouped(), manifest=data, cache=wire.CACHE, provenance=proof)

    def peer_plan_inputs(self, *, target_slot=False):
        owner, _ = multi_cpu_inputs()
        keys = owner.scalar_paths()
        owner.indices = (9, 3) if target_slot else (9,)
        channels = [wire.channel(keys[9], "温度", 9, 2)]
        objects = [wire.record("温度", 9, 2)]
        if target_slot:
            channels.append(wire.channel(keys[3], "已有", 10, 2))
            objects.append(wire.record("已有", 10, 2))
        wd = wire.wnd(channels=channels, private=owner.encode())
        sample = wire.selection()
        rows = tuple(replace(r, path=p) for r, p in zip(sample.channels, keys[:6], strict=True))
        args = dict(wd=wd, od=wire.database(*objects), native=replace(sample, tree=owner.tree, channels=rows),
                    cpu=CPU, direction_policy="native", explicit_tags=[keys[4]])
        return args, keys

    def test_cross_cpu_rebind_rejected_before_staging_and_on_readback(self):
        from engine.adapters.hmi import mcgs_pro_bridge as pro
        import native_tool
        import sync_plc_to_hmi_offline as offline

        args, keys = self.peer_plan_inputs()
        moves = {keys[4]: keys[9]}
        doc = wire.decode(args["wd"])
        with self.assertRaisesRegex(ValueError, "CPU"):
            wire.plan(**args, rebindings=moves, reuse_existing_obj=True)
        with self.assertRaisesRegex(ValueError, "CPU"):
            pro._stage_rebindings(native_tool, wire.codec, doc, args["od"],
                                  [dict(old_path=keys[9])], target_alias=ALIAS)
        # A correctly typed object and scalar index in the alleged postimage
        # cannot authorize using the original Peer slot.
        forged = wire.plan(**args)
        saved = wire.decode(forged["new_wd_raw"])
        leaf, owner = saved.target(), saved.require_selection_source()
        owner.indices = (4,)
        leaf.payload = owner.encode()
        leaf.channels = (replace(leaf.channels[0], plc_tag=leaf.channels[1].plc_tag),)
        forged.update(new_wd_raw=saved.encode(), rebound_channel_count=1, retained_siblings=[])
        forged["allocated_objects"][0].update(ch_index=0, objdata_id=9, reused=True, hmi_name="温度")
        with self.assertRaisesRegex(ValueError, "CPU"):
            pro._verify_allocations(offline, forged, doc.target(), moves, cpu=CPU)

    def test_pro_multi_cpu_patch_receipt_partitions_retained_slots_after_serialization(self):
        import native_tool
        import sync_plc_to_hmi_offline as offline

        args, keys = self.peer_plan_inputs(target_slot=True)
        blobs = {("System", "MCGSVER"): "McgsPro 3.5.2.12210\0".encode("utf-16le"),
                 ("System", "ObjData"): args["od"], ("WndDevice", "1"): args["wd"]}
        export = SimpleNamespace(index=dict(project_family="Pro", project_version="McgsPro 3.5.2.12210",
                                            sha256="f"*64), rows=blobs, blob=lambda t, k, field: blobs[t, k],
                                 fp={"fingerprints": {"System": {"ObjData": {"lbContext": "before"}},
                                                     "WndDevice": {"1": {"lbObjects": "before"}}}})
        with tempfile.TemporaryDirectory() as folder, patch(
                "s7plus_native_source.prepare_selection", return_value=args["native"]):
            cache, out = Path(folder) / "input.aglink", Path(folder) / "patch"
            cache.write_bytes(wire.CACHE)
            native_tool.sync_s7plus_offline(export, out, aglink_cache=cache, tia_plc=CPU,
                                           direction_policy="native", explicit_tags=[keys[4]])
            proof = json.loads((out / "preparation.json").read_bytes())
            offline.verify_pro_plan(proof)
            new = wire.decode((out / "WndDevice_1_lbObjects.bin").read_bytes())
            old = wire.decode(args["wd"])
            self.assertEqual([r["ch_index"] for r in proof["retained_siblings"]], [0])
            self.assertEqual([r["ch_index"] for r in proof["retained_directions"]], [1])
            self.assertEqual([r["ch_index"] for r in proof["allocated_objects"]], [2])
            for before, after in zip(old.target().channels, new.target().channels):
                self.assertEqual(old.original_plain[before.start:before.end], new.original_plain[after.start:after.end])
            del proof["retained_siblings"]
            with self.assertRaisesRegex(RuntimeError, "方向"):
                offline.verify_pro_plan(proof)

    def test_same_cpu_rebind_preserves_sibling_slot_even_with_overlapping_alias(self):
        from engine.adapters.hmi import mcgs_pro_bridge as pro
        import sync_plc_to_hmi_offline as offline

        args, keys = self.peer_plan_inputs(target_slot=True)
        source = args["native"]
        args["native"] = replace(source, channels=tuple(
            replace(ch, hmi_name="已有") if ch.path == keys[4] else ch for ch in source.channels))
        moves = {keys[4]: keys[3]}
        plan = wire.plan(**args, rebindings=moves, reuse_existing_obj=True)
        old = wire.decode(args["wd"]).target()
        pro._verify_allocations(offline, plan, old, moves, cpu=CPU)
        slots = wire.decode(plan["new_wd_raw"]).target().channels
        self.assertEqual(slots[0].encode(), old.channels[0].encode())
        self.assertEqual((slots[1].obj_id, slots[1].plc_tag.value), (10, keys[4]))
        with self.assertRaisesRegex(ValueError, "CPU"):
            pro._verify_allocations(offline, plan, old, moves, cpu="Peer")

    def test_pro_add_retains_exact_sibling_bytes_and_all_target_directions(self):
        from engine.adapters.hmi import mcgs_pro_bridge as pro
        import native_tool
        import sync_plc_to_hmi_offline as offline

        for mixed in (False, True):
            args, keys = self.peer_plan_inputs(target_slot=mixed)
            old = wire.decode(args["wd"]).target()
            plan = wire.plan(**args)
            pro._verify_allocations(offline, plan, old, {}, cpu=CPU)
            after = wire.decode(plan["new_wd_raw"])
            slots = after.target().channels
            self.assertEqual([ch.plc_tag.value for ch in slots], [keys[9], *([keys[3]] if mixed else []), keys[4]])
            self.assertEqual(slots[0].encode(), old.channels[0].encode())
            self.assertEqual([r["ch_index"] for r in plan["retained_directions"]], [1] if mixed else [])
            peer, = plan["retained_siblings"]
            self.assertEqual((peer["project_key"], peer["ch_index"], peer["before_sha256"]),
                             ("Peer", 0, sha256(old.channels[0].encode()).hexdigest()))
            for bad in ([], [peer, peer], [dict(peer, ch_index=1)], [dict(peer, project_key=CPU)],
                        [dict(peer, path=keys[3])], [dict(peer, parts=[ALIAS, *peer["parts"][1:]])],
                        [dict(peer, after_sha256="0"*64)]):
                with self.assertRaises(ValueError):
                    native_tool.check_pro_patch_directions(dict(plan, retained_siblings=bad))
            if mixed:
                with self.assertRaises(ValueError):
                    native_tool.check_pro_patch_directions(dict(plan, retained_directions=[]))
                with self.assertRaises(ValueError):
                    native_tool.check_pro_patch_directions(dict(plan, retained_directions=[
                        dict(plan["retained_directions"][0], planned_access=0)]))
            slots[0].enable_field = 0
            with self.assertRaisesRegex(ValueError, "CPU"):
                pro._verify_allocations(offline, dict(plan, new_wd_raw=after.encode()), old, {}, cpu=CPU)

    def _run_isolated(self):
        if sys.flags.isolated:
            return False
        import subprocess

        code = ("import sys, unittest\nsys.path.insert(0, sys.argv[1])\n"
                "unittest.main('tests.test_pro_s7_compat', argv=['anonymous',sys.argv[2]])")
        with tempfile.TemporaryDirectory() as temp:
            child = subprocess.run([sys.executable, "-B", "-X", "utf8", "-I", "-c", code,
                                    str(SCRIPTS.parents[2]), "ProPayloadTests." + self._testMethodName],
                                   cwd=temp, capture_output=True, timeout=30, text=True, encoding="utf8",
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(child.returncode, 0, child.stderr)
        return True

    def _grouped_add(self, reviewed, *, alias="NewChannel", reuse=False, digest=None):
        from engine.adapters.hmi import mcgs_pro_bridge as pro
        import native_tool
        import sync_plc_to_hmi_offline as offline

        old = ALIAS + ".Blocks.DB.温度[-1]"
        wd = wire.wnd(private=payload(indices=(3,)), channels=(wire.channel(old, "Existing", 9, 2),))
        doc = wire.decode(wd)
        rows = [wire.record("Existing", 9, 2)]
        if reuse:
            rows.append(wire.record(alias, 10, 2))
        od = wire.database(*rows)
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cache = temp / "new.aglink"
        cache.write_bytes(wire.CACHE)
        sample = wire.selection()
        raw = grouped()
        raw.by_name()[raw.root].members[0].name = ALIAS
        channels = tuple(replace(ch, path=ch.path.replace("PLC.", ALIAS + ".").replace(
            ".Blocks.DB.", ".Blocks.Folder.DB.")) for ch in reversed(sample.channels))
        selection = replace(sample, tree=raw, channels=channels,
                            provenance=dict(cache_sha256=sha256(wire.CACHE).hexdigest()))
        manifest = folder_inventory()
        if digest:
            manifest["provenance"]["aglink_cache_sha256"] = digest
        item = dict(symbol="DB.温度[0]", alias=alias, locked=True, writable=True, kind=2, reviewed_path=reviewed)
        request = dict(options=dict(aglink_cache=str(cache)), cpu=CPU, policy="native", selected=[item])
        with patch("engine.adapters.hmi.s7_cache._vendor", return_value=temp), \
                patch("s7plus_native_source.prepare_selection", return_value=selection):
            plan, proof = pro._prepare_adds(native_tool, wire.codec, offline, None, doc, od, request, manifest)
        self.assertEqual(plan["allocated_object_count"], int(not reuse))
        self.assertEqual(plan["new_od_raw"] == od, reuse)
        entry, = proof["allocations"]
        self.assertEqual((entry["path"], entry["hmi_name"], entry["objdata_id"], entry["reused"]),
                         (ALIAS + ".Blocks.DB.温度[0]", alias, 10, reuse))
        after = wire.decode(plan["new_wd_raw"])
        self.assertEqual(after.require_selection_source().indices, (3, 4))
        self.assertEqual(after.target().channels[0].encode(), doc.target().channels[0].encode())
        self.assertEqual(after.s7plus_audit(plan["new_od_raw"])["bound_objects_checked"], 2)
        blobs = {("WndDevice", "1", "lbObjects"): plan["new_wd_raw"],
                 ("System", "ObjData", "lbContext"): plan["new_od_raw"]}
        export = SimpleNamespace(index=dict(project_version="McgsPro 3.5", sha256="1" * 64),
                                 fp=dict(fingerprints=blobs), blob=lambda *k: blobs[k])
        request.update(row="1", device="设备0", driver_context=dict(hmi_platform="mcgs_pro",
                       plc_platform="tia_portal", hmi_mode="offline_mcp", hmi_driver="siemens_s7plus"))
        with patch("engine.adapters.hmi.s7_cache._vendor", return_value=temp), \
                patch("engine.adapters.hmi.s7_cache.native_tree", return_value=(wire.CACHE, raw)):
            read, _, _ = pro._read_export(export, wire.codec, request, manifest)
        channels = pro._channels(read["channels"], read["receipt"]["root_alias"])
        self.assertEqual([ch.canonical_key for ch in channels], ["tia::DB.温度[-1]", "tia::DB.温度[0]"])
        self.assertEqual([ch.hmi_var_id for ch in channels], [9, 10])

    def test_grouped_add_allocates_exact_reviewed_alias_on_raw_and_projected_paths(self):
        if self._run_isolated():
            return
        for group in ("Folder.", ""):
            for reuse in (False, True):
                with self.subTest(group=group, reuse=reuse):
                    self._grouped_add(ALIAS + ".Blocks." + group + "DB.温度[0]", reuse=reuse)

    def test_grouped_add_rejects_wrong_owner_folder_index_digest_and_alias(self):
        if self._run_isolated():
            return
        path = ALIAS + ".Blocks.Folder.DB.温度[0]"
        for wrong in (path.replace(ALIAS, "Peer"), path.replace("Folder", "Other"), path.replace("[0]", "[-1]")):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "原厂通道路径已变化"):
                self._grouped_add(wrong)
        with self.assertRaisesRegex(ValueError, "cache hash"):
            self._grouped_add(path, digest="0" * 64)
        with self.assertRaisesRegex(ValueError, "别名|重名|不一致"):
            self._grouped_add(path, alias="existing")

    def test_opaque_db_readback_requires_pinned_cache_and_byte_exact_projection(self):
        from engine.adapters.hmi import mcgs_pro_bridge as pro, s7_cache

        owner = ProDriverPayload.parse(payload(declared=CPU, indices=(3,)))
        manifest = folder_inventory()
        raw = grouped()
        owner.tree = align_tree(owner, raw, manifest=manifest, cache=wire.CACHE)
        path = ALIAS + ".Blocks.DB.温度[-1]"
        missing = [wire.codec.root_catalog(owner.tree, CPU)[0][path]]
        with patch.object(s7_cache, "_vendor", return_value=Path.cwd()), \
                patch.object(s7_cache, "native_tree", return_value=(wire.CACHE, raw)) as probe:
            members = pro._saved_members(owner, manifest, missing)
            self.assertEqual(tuple(members[path]), ("PLC", "Blocks", "Folder", "DB", "温度[-1]"))
            for proof in ({}, {"aglink_cache_sha256": "0" * 64}):
                with self.subTest(proof=proof), self.assertRaisesRegex(ValueError, "Ambiguous Pro DB"):
                    pro._saved_members(owner, dict(manifest, provenance=proof), missing)
            probe.return_value = (wire.CACHE + b"-other", raw)
            with self.assertRaisesRegex(ValueError, "缓存不一致"):
                pro._saved_members(owner, manifest, missing)
            probe.return_value = (wire.CACHE, raw)
            raw.by_name()["String"].comment = "different unselected definition"
            with self.assertRaisesRegex(ValueError, "保存树与清单投影不一致"):
                pro._saved_members(owner, manifest, missing)

    def test_prepare_adds_checks_localized_table_inside_selected_root_only(self):
        from engine.adapters.hmi import mcgs_pro_bridge as pro
        import native_tool
        import sync_plc_to_hmi_offline as offline

        if self._run_isolated():
            return

        owner, incoming = multi_cpu_inputs()
        owner.indices = (3, 7)
        keys = owner.scalar_paths()
        raw = wire.wnd(private=owner.encode(), channels=[wire.channel(keys[3], "已有", 9, 2),
                                                        wire.channel(keys[7], "输入", 10)])
        doc = wire.decode(raw)
        od = wire.database(wire.record("已有", 9, 2), wire.record("输入", 10))
        incoming.by_name()["table"].members += (TypeMember("Y", "Bool", "", 0),)
        moves = {}
        projected = align_tree(owner, incoming, moves, cpu="Peer")
        sample = wire.selection()
        paths = wire.codec.root_catalog(projected, "Peer")[0]
        channels = tuple(replace(sample.channels[i], path=path, hmi_name="新增" if path.endswith(".Y") else
                                 sample.channels[i].hmi_name)
                         for i, path in zip((0, 1, 2, 1, 3, 4, 5), paths, strict=True))
        digest = sha256(sample.cache).hexdigest()
        selection = replace(sample, tree=projected, channels=channels,
                            provenance=dict(cache_sha256=digest, projected_prefixes=moves))
        manifest = dict(wire.manifest(), plc=dict(name="Peer"), provenance=dict(aglink_cache_sha256=digest),
                        tags=[dict(plc_tag=name, gvl="新表", container_kind="plc_tag_table", mcgs_kind=1,
                                   symbol_parts=[name], external_flags=dict(ExternalAccessible=True, ExternalWritable=True))
                              for name in ("输入", "Y")])
        target = "Line-A.Blocks.Tags.旧表.Y"
        self.assertIn(target, paths)
        self.assertEqual(table_manifest(manifest, paths)["tags"][0]["gvl"], "旧表")
        self.assertEqual(table_manifest(manifest, wire.codec._tree_paths(projected)[0])["tags"][0]["gvl"], "新表")
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cache = work / "synthetic.aglink"
        cache.write_bytes(sample.cache)
        item = dict(symbol="Y", alias="新增", locked=True, writable=True, kind=1, reviewed_path=target)
        request = dict(options=dict(aglink_cache=str(cache)), cpu="Peer", policy="native", selected=[item])
        with patch("engine.adapters.hmi.s7_cache._vendor", return_value=work), \
                patch("s7plus_native_source.prepare_selection", return_value=selection):
            plan, evidence = pro._prepare_adds(native_tool, wire.codec, offline, None, doc, od, request, manifest)
        self.assertEqual(evidence["allocations"][0]["path"], target)
        self.assertEqual(plan["retained_siblings"][0]["project_key"], CPU)
        self.assertEqual(plan["retained_directions"][0]["path"], keys[7])
        self.assertEqual([c.plc_tag.value for c in doc.reparse(plan["new_wd_raw"]).target().channels],
                         [keys[3], keys[7], target])


        # The standalone --tags-file matcher must use the very same CPU-local table projection.
        blobs = {("System", "MCGSVER"): "McgsPro 3.5.2.12210\0".encode("utf-16le"),
                 ("System", "ObjData"): od, ("WndDevice", "1"): raw}
        export = SimpleNamespace(index=dict(project_family="Pro", project_version="McgsPro 3.5.2.12210",
                                            sha256="f"*64), rows=blobs, blob=lambda t, k, field: blobs[t, k],
                                 fp={"fingerprints": {"System": {"ObjData": {"lbContext": "before"}},
                                                      "WndDevice": {"1": {"lbObjects": "before"}}}})
        tags = work / "selected.json"
        tags.write_text(json.dumps(manifest), encoding="utf-8")
        out = work / "patch"
        with patch("s7plus_native_source.prepare_selection", return_value=selection):
            native_tool.sync_s7plus_offline(export, out, aglink_cache=cache, tia_plc="Peer",
                                           direction_policy="native", tags_file=tags)
        proof = json.loads((out / "preparation.json").read_bytes())
        offline.verify_pro_plan(proof)
        self.assertEqual([a["path"] for a in proof["allocated_objects"]], [target])
        self.assertEqual([a["project_key"] for a in proof["retained_siblings"]], [CPU])
        patched = wire.decode((out / "WndDevice_1_lbObjects.bin").read_bytes())
        self.assertEqual([c.plc_tag.value for c in patched.target().channels], [keys[3], keys[7], target])

    def test_native_new_tree_owns_overlapping_root_leaf_and_localized_table(self):
        from engine.adapters.hmi import mcgs_pro_bridge as pro

        owner, incoming = multi_cpu_inputs()
        owner.select_cpu("Peer")
        owner.indices = (7,)
        incoming.by_name()["data"].members += (TypeMember("New", "Bool", "", 0),)
        incoming.by_name()["table"].members += (TypeMember("Y", "Bool", "", 0),)
        manifest = dict(wire.manifest(), plc=dict(name="Peer"), tags=[
            dict(plc_tag="DB.New", gvl="DB", symbol_parts=["DB", "New"], container_kind="global_db"),
            *(dict(plc_tag=name, gvl="新表", symbol_parts=[name], container_kind="plc_tag_table")
              for name in ("输入", "Y"))])
        proof = pro._project_selected_paths(owner, incoming, manifest, ["DB.New", "Y"])
        expected = {"DB.New": "Line-A.Blocks.Blocks.DB.New", "Y": "Line-A.Blocks.Tags.旧表.Y"}
        self.assertEqual({k: v["path"] for k, v in proof.items()}, expected)
        self.assertEqual(proof["Y"]["raw"], "raw-Peer.tAGS.新表.Y")
        self.assertTrue(all(v["project_key"] == "Peer" for v in proof.values()))
        roots = {m.name: m.type_name for m in wire.codec.plc_roots(owner.tree)}
        prior = {p: roots[parts[0]] for p, parts in wire.codec._tree_paths(owner.tree)[0].items()}
        bridge = SimpleNamespace(cpu="Peer", root_aliases={v: k for k, v in roots.items()},
                                 available_project_keys=prior, available_paths=list(prior),
                                 _empty_root_aliases=None, catalog=lambda: ([], {}, {}), incoming_paths=proof)
        choices = [dict(symbol="DB.New", tag="Peer.Blocks.DB.New"), dict(symbol="Y", tag=proof["Y"]["raw"])]
        pro._catalog(bridge, manifest, choices, {"Y": proof["Y"]["raw"]})
        for row in choices:
            self.assertEqual(row["tag"], expected[row["symbol"]])
            self.assertEqual(bridge.available_project_keys[row["tag"]], "Peer")
        with self.assertRaisesRegex(ValueError, "CPU"):
            pro._catalog(bridge, manifest, [dict(symbol="DB.New", tag="Line-A.Blocks.DB.New")])
        for wrong in ({}, {"DB.New": dict(proof["DB.New"], project_key=CPU)}):
            bridge.incoming_paths = wrong
            with self.assertRaisesRegex(ValueError, "CPU"):
                pro._catalog(bridge, manifest, [dict(symbol="DB.New", tag=expected["DB.New"])])
        owner.indices = ()
        unbound = pro._project_selected_paths(owner, incoming, manifest, ["Y"])
        self.assertEqual(unbound["Y"]["path"], "Line-A.Blocks.Tags.新表.Y")

    def test_group_lift_requires_matching_collector_declaration_and_stable_inventory(self):
        owner = ProDriverPayload.parse(payload())
        data = folder_inventory()
        self.assertEqual(data["containers"][0]["folder_path"], ["Folder"])
        self.assertEqual(len(data["containers"][0]["source_xml_sha256"]), 64)
        moves = {}
        post = align_tree(owner, grouped(), moves, manifest=data, cache=wire.CACHE)
        self.assertEqual(wire.codec._tree_paths(post), wire.codec._tree_paths(owner.tree))
        with self.assertRaisesRegex(ValueError, "independent top-level DB"):
            table_manifest(dict(data, containers=[]), wire.codec._tree_paths(post)[0], moves, cache=wire.CACHE)
        decl, = data["containers"]
        for invalid in (dict(data, containers=[]), dict(data, containers=[decl, decl]),
                        dict(data, source="detached_manifest"), dict(data, capture={}),
                        dict(data, capture=dict(data["capture"], preview_only=True)),
                        dict(data, capture=dict(data["capture"], complete=False)),
                        dict(data, project=dict(data["project"], is_modified=True)),
                        dict(data, coverage=dict(data["coverage"], inventory_comparison={
                            "db_inventory": {"missing_names": ["OtherDB"]}})),
                        dict(data, containers=[dict(decl, number=18)]),
                        dict(data, containers=[dict(decl, folder_path=["OtherDB"])]),
                        dict(data, containers=[dict(decl, unit_name="Unit")]),
                        dict(data, containers=[dict(decl, source_xml_sha256="")])):
            with self.assertRaisesRegex(ValueError, "independent top-level DB"):
                align_tree(owner, grouped(), manifest=invalid, retired=set(), cache=wire.CACHE)

    def test_multiple_arrays_preserve_rank_indices_and_unprojected_identity(self):
        owner = ProDriverPayload.parse(payload(indices=()))
        tree = grouped()
        for current in (owner.tree, tree):
            types = current.by_name()
            types["arr"].dimensions = ((-1, 0), (2, 3))
            current.types += (replace(types["arr"], name="second", dimensions=((-5, -4),)),)
            types["data"].members += (TypeMember("另一个", "second", "", 0),)
        manifest = folder_inventory(axes=((-1, 2), (0, 3), (-5,)))
        owner.indices = (3, 6, 8)
        raw = tree.encode()
        moves = {}
        post = align_tree(owner, tree, moves, manifest=manifest, cache=wire.CACHE)
        self.assertEqual(raw, tree.encode())
        self.assertEqual(project_path("PLC.Blocks.Folder.DB.温度[-1][2]", moves),
                         ALIAS + ".Blocks.DB.温度[-1][2]")
        self.assertEqual(project_path("PLC.Blocks.Folder.DB.另一个[-5]", moves),
                         ALIAS + ".Blocks.DB.另一个[-5]")
        self.assertEqual(wire.codec._tree_paths(SymbolTree.parse(post.encode())),
                         wire.codec._tree_paths(owner.tree))
        for node, axes in (("arr", ((-1, 1), (2, 3))), ("second", ((-5, -3),))):
            bad = SymbolTree.parse(raw)
            bad.by_name()[node].dimensions = axes
            with self.assertRaisesRegex(ValueError, "invalidate"):
                align_tree(owner, bad, cache=wire.CACHE, manifest=manifest)
        # Same text and scalar type, but the apparent index is now a literal name.
        bad = SymbolTree.parse(raw)
        fields = bad.by_name()["data"]
        fields.members = (*fields.members[:-1], TypeMember("另一个[-5]", "Real", "", 0))
        with self.assertRaisesRegex(ValueError, "invalidate"):
            align_tree(owner, bad, cache=wire.CACHE, manifest=manifest)

    def test_unbound_multi_cpu_preserves_group_spelling_and_new_table_names(self):
        owner, incoming = multi_cpu_inputs()
        for cpu in (CPU, "Peer"):
            moves = {}
            post = align_tree(owner, incoming, moves, cpu=cpu)
            self.assertEqual(post.by_name()["peer_tables"].members[0].name, "新表")
            self.assertEqual(project_path("raw-Peer.tAGS.新表.输入", moves), "Line-A.Blocks.Tags.新表.输入")
            self.assertEqual(project_path("raw-" + CPU + ".bLOCKS.DB.温度[0]", moves),
                             ALIAS + ".Blocks.DB.温度[0]")
        with self.assertRaisesRegex(ValueError, "missing"):
            align_tree(owner, SymbolTree.parse(wire.symbol_tree(cpu=CPU)), cpu=CPU)

    def test_bound_peer_table_is_preserved_when_selecting_other_cpu(self):
        owner, incoming = multi_cpu_inputs()
        owner.indices = (3, 7)
        for cpu in (CPU, "Peer"):
            post = align_tree(owner, incoming, cpu=cpu)
            self.assertEqual(post.encode(), owner.tree.encode())
        incoming.by_name()["arr"].dimensions = ((-1, 0), (2, 3))
        with self.assertRaisesRegex(ValueError, "invalidate"):
            align_tree(owner, incoming, cpu="Peer")

    def test_localization_never_renames_a_software_unit_or_folder(self):
        owner, incoming = grouped_tag_units()
        with self.assertRaises(ValueError):
            align_tree(owner, incoming, retired=set())

    def test_table_manifest_localizes_only_inside_the_exact_unit_and_folder(self):
        source = wire.manifest()
        for row in source["tags"]:
            row.update(unit_name="Unit-A", folder_path=["产线.1"])
        target = 'Area.1.Tags.Unit-A."产线.1".默认表.输入'
        for wrong in (target.replace("Unit-A", "Unit-B"), target.replace("产线.1", "产线.2"),
                      target.replace("Unit-A.", "")):
            self.assertEqual(table_manifest(source, [wrong]), source)
        aligned = table_manifest(source, [target, target.replace('Unit-A."产线.1".默认表', "Unit-B.其他表")])
        self.assertEqual({r["gvl"] for r in aligned["tags"]}, {"默认表"})
        self.assertEqual({r["unit_name"] for r in aligned["tags"]}, {"Unit-A"})
        self.assertEqual({r["gvl"] for r in source["tags"]}, {"表一"})

    def test_localized_single_table_and_casefolded_group_collisions(self):
        owner = ProDriverPayload.parse(payload(indices=(1, 2, 3)))
        for table in ("Table", "中文表", "表一"):
            tree = SymbolTree.parse(wire.symbol_tree(cpu=CPU))
            types = tree.by_name()
            types[CPU].members[1].name = "tAGS"
            types[CPU].members[2].name = "bLOCKS"
            types["tables"].members[0].name = table
            moves = {}
            post = align_tree(owner, tree, moves)
            self.assertEqual(wire.codec._tree_paths(post), wire.codec._tree_paths(owner.tree))
            self.assertEqual(project_path(f"PLC.tAGS.{table}.输入", moves), ALIAS + ".Tags.表一.输入")
        for section, first, second in (("tables", "Table", "table"), ("tables", "A", "B"),
                                       ("tables", "A", "A"), ("table", "Straße", "STRASSE"),
                                       (CPU, "blocks", "BLOCKS"), ("blocks", "DB", "db")):
            tree = SymbolTree.parse(wire.symbol_tree(cpu=CPU))
            group = tree.by_name()[section]
            group.members = tuple(replace(group.members[0], name=n) for n in (first, second))
            with self.subTest(section=section, first=first), self.assertRaises(ValueError):
                align_tree(owner, tree)
        source = wire.manifest()
        for paths in (["Area.1.Tags.A.输入", "Area.1.Tags.B.输入"],
                      ["Area.1.Tags.A.输入", "Area.1.Tags.B.其它"], ["Area.1.Tags.外层.嵌套.输入"]):
            self.assertEqual(table_manifest(source, paths), source)

    def test_same_window_service_selection_and_peer_bytes(self):
        peer = wire.token(b"CDevDll") + wire.leaf(name="Dev1")
        second = pack("<H", 0x8001) + wire.leaf(name="Dev2")
        raw = wire.document(peer, second)
        doc = wire.decode(raw)
        with self.assertRaises(ValueError):
            doc.target()
        with self.assertRaises(ValueError):
            doc.select("Dev2", dict(path=["Dev1"], uid=wire.UI))
        leaf = doc.select("Dev2").target()
        prior = doc.leaves()[0].encode()
        result = wire.plan(wd=raw, selector=doc.selector(leaf), explicit_tags=[wire.TEXT])
        self.assertTrue(result["proofs"]["inverse_exact"])
        post = doc.reparse(result["new_wd_raw"])
        self.assertEqual(post.leaves()[0].encode(), prior)
        self.assertEqual(post.target().channels[0].plc_tag.value, wire.TEXT)
        self.assertEqual(post.s7plus_audit(result["new_od_raw"])["device_indices"], [1])
        duplicate = wire.document(peer, pack("<H", 0x8001) + wire.leaf(name="Dev1"))
        with self.assertRaises(ValueError):
            wire.decode(duplicate).select("Dev1")

    def test_reverse_vector_of_seven_cstrings_on_scalar(self):
        names = ["组" + "A" * i for i in range(1, 8)]
        row = wire.record("Value", 9, 2)
        row = row[:-8] + wire.words(7) + b"".join(map(wire.wide, names)) + wire.wide("")
        raw = wire.database(row, *(wire.record(name, i, wire.UNBOUND) for i, name in enumerate(names, 1)))
        version, records = wire.objdata.checked_objdata(raw)
        self.assertEqual(wire.objdata.serialize_objdata_blob(raw, version, records), raw)
        self.assertIn(row, wire.plan(od=raw, explicit_tags=[wire.TEXT])["new_od_raw"])

    def test_objdata_append_layout_matrix_and_byte_exact_inverse(self):
        fmt = wire.objdata._format
        long_name = "组" + "长" * 350
        for version in (12.0, 13.0):
            for tail in (b"", wire.words(9, 8, 7)):
                for mode in ("empty", "ids", "cstrings"):
                    with self.subTest(version=version, width=len(tail), mode=mode):
                        rows = [wire.record(wire.STATUS, 0)]
                        if mode != "empty":
                            member, reverse = ((wire.words(1), wire.words(2)) if mode == "ids" else
                                               (wire.wide("现有"), fmt.text(long_name)))
                            scalar = wire.record("现有", 1, 2)
                            rows.append(scalar[:-8] + wire.words(1) + reverse + wire.wide(""))
                            group = wire.record("G", 2, wire.UNBOUND, members=(member,), flag=0)
                            rows.append(fmt.text(long_name) + group[len(wire.wide("G")):])
                        body = wire.words(len(rows)) + b"".join(row + tail for row in rows)
                        raw = pack("<fI", version, len(body)) + body
                        self.assertEqual(fmt.variables(raw).record_tail, len(tail))
                        plan = wire.plan(od=raw, explicit_tags=[wire.INPUT, wire.TEXT, wire.TEMP1])
                        post = plan["new_od_raw"]
                        header, parsed = wire.objdata.checked_objdata(post)
                        self.assertEqual(header, pack("<f", version))
                        self.assertEqual(fmt.variables(post).record_tail, len(tail))
                        self.assertEqual([r.encode() for r in parsed[:len(rows)]], [r + tail for r in rows])
                        self.assertEqual({r.kind for r in parsed[len(rows):]}, {1, 2, 3})
                        for obj in parsed[len(rows):]:
                            self.assertEqual(obj.encode(), wire.record(obj.name.value, obj.id, obj.kind)
                                             + (wire.words(0, 2, 0) if tail else b""))
                        self.assertEqual(wire.objdata.serialize_objdata_blob(post, header, parsed[:len(rows)]), raw)
                        self.assertTrue(plan["proofs"]["inverse_exact"])
                        with self.assertRaises(ValueError):
                            wire.objdata.checked_objdata(post[:4] + wire.words(len(post)-9) + post[8:-1])

    def test_empty_ambiguous_tail_allows_read_but_rejects_append(self):
        raw = pack("<fII", 13.0, 4, 0)
        header, rows = wire.objdata.checked_objdata(raw)
        self.assertIsNone(wire.objdata._format.variables(raw).record_tail)
        self.assertEqual(wire.objdata.serialize_objdata_blob(raw, header, rows), raw)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            wire.objdata.serialize_objdata_blob(raw, header, [wire.objdata.make_device_objdata_record("A", 1, 0)])

    def test_pro_dispatch_rechecks_cache_with_valid_status_and_both_record_tails(self):
        import native_tool
        import pro_s7plus_sync

        actual_plan = wire.codec.plan_s7plus_sync
        for version in (12., 13.):
            for tail in (b"", wire.words(0, 2, 0)):
                with self.subTest(version=version, tail=tail), tempfile.TemporaryDirectory() as temp:
                    cache, output = Path(temp) / "source.aglink", Path(temp) / "patch"
                    cache.write_bytes(wire.CACHE)
                    body = wire.words(1) + wire.record(wire.STATUS, 0) + tail
                    blobs = {("System", "MCGSVER"): "McgsPro 3.5.2.12210\0".encode("utf-16le"),
                             ("System", "ObjData"): pack("<fI", version, len(body)) + body,
                             ("WndDevice", "1"): wire.wnd()}
                    export = SimpleNamespace(index={"project_family": "Pro", "project_version": "McgsPro 3.5.2.12210"},
                                             rows=blobs, blob=lambda t, k, field: blobs[t, k])

                    def substitute(**kwargs):
                        plan = actual_plan(**kwargs)
                        self.assertTrue(plan["proofs"]["inverse_exact"])
                        cache.write_bytes(b"AGLINK\0\0different")
                        return plan

                    # This detached input has no write grants. Its native direction
                    # must already be read-only for a Pro channel to be encodable.
                    sample = wire.selection()
                    readonly = replace(sample, channels=tuple(replace(ch, access=0) for ch in sample.channels))
                    with (patch("s7plus_native_source.prepare_selection", return_value=readonly),
                          patch.object(wire.codec, "plan_s7plus_sync", side_effect=substitute) as planner,
                          patch.object(pro_s7plus_sync, "window_status", wraps=pro_s7plus_sync.window_status) as status,
                          patch.object(native_tool, "write_device_patch") as write):
                        # A cache substitution after planning must abort even with valid status proofs.
                        with self.assertRaisesRegex(ValueError, "changed during patch"):
                            native_tool.sync_s7plus_offline(export, output, aglink_cache=cache)
                        planner.assert_called_once()
                        self.assertEqual(status.call_count, 2)
                        self.assertEqual(status.call_args_list[0].args[1], blobs["System", "ObjData"])
                        candidate_od = status.call_args_list[1].args[1]
                        status.reset_mock()
                        write.assert_not_called()
                        self.assertFalse(output.exists())

                        # A stable source must still validate the before and after
                        # records on both layouts before handing off to the writer.
                        cache.write_bytes(wire.CACHE)
                        planner.side_effect = actual_plan
                        native_tool.sync_s7plus_offline(export, output, aglink_cache=cache)
                        write.assert_called_once()
                        plan = write.call_args.args[5]
                        self.assertEqual(candidate_od, plan["new_od_raw"])
                        self.assertTrue(plan["proofs"]["inverse_exact"])
                        self.assertEqual([c.args[1] for c in status.call_args_list],
                                         [blobs["System", "ObjData"], plan["new_od_raw"]])
                        self.assertFalse(output.exists())

    def test_only_whole_bound_db_prefix_is_projected(self):
        raw = {k: "CPU-02.Blocks.Folder." + k for k in ("DB.A[2]", "DB.A[3]", "DB2.A[2]")}
        current = SimpleNamespace(hmi_channel_path="Line-A.Blocks.DB.A[2]", symbolic_path="DB.A[2]")
        mapped = pro_paths(raw, [current])
        self.assertEqual(mapped["DB.A[3]"], "CPU-02.Blocks.DB.A[3]")
        self.assertEqual(mapped["DB2.A[2]"], raw["DB2.A[2]"])
        self.assertEqual(pro_paths(raw, []), raw)
        manifest = table_manifest(wire.manifest(), ["Line-A.Tags.Table.输入"])
        self.assertEqual(len(wire.codec._match_manifest(
            ("Line-A", "Tags", "Table", "输入"), *wire.codec._index_manifest(manifest))), 1)

    def test_shared_variable_comment_updates_preserve_identity_and_peer(self):
        peer = dict(records=[dict(scalar_uint32_bytes=wire.words(3, 2, 0, 1).hex(), strings=[])])
        from tests.test_pro_comments import _Catalog
        row = dict(native_id=3, native_type=2, name="Value", comment="Old")
        catalog = _Catalog({"A": dict(var_id=3, var_type=2, var_name="Value")}, {"value": row}, {}, (([], peer, []),))
        actions, expected = online_actions(catalog, [dict(alias="Value", path="A", id=3, kind=2,
                                                         before="Old", comment="Note")], False)
        self.assertEqual(expected.variables["value"], dict(row, comment="Note"))
        self.assertEqual(expected.peers, catalog.peers)
        self.assertEqual(len(actions), 1)

    def test_rebind_swap_preserves_ids_peer_bytes_and_unselected_status(self):
        from engine.adapters.hmi import mcgs_pro_bridge as bridge
        with patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]):
            import native_tool
            od = wire.database(wire.record("A", 1, 2), wire.record("B", 2, 2))
            peer = wire.token(b"CDevDll") + wire.leaf(name="Left")
            second = pack("<H", 0x8001) + wire.leaf(name="Right", private=wire.payload((3, 4)),
                channels=(wire.channel(wire.TEMP1, "A", 1, 2), wire.channel(wire.TEMP2, "B", 2, 2)))
            wd = wire.document(peer, second)
            doc = wire.decode(wd).select("Right")
            changes = [dict(old_path=wire.TEMP1, old_alias="A", alias="B", before="", kind=2, id=1),
                       dict(old_path=wire.TEMP2, old_alias="B", alias="A", before="", kind=2, id=2)]
            with self.assertRaises(ValueError):
                bridge._stage_rebindings(native_tool, wire.codec, doc, od, changes[:1])
            staged, raw = bridge._stage_rebindings(native_tool, wire.codec, doc, od, changes)
            selected = wire.selection()
            names = {r["old_path"]: r["alias"] for r in changes}
            selected = replace(selected, channels=tuple(replace(c, hmi_name=names.get(c.path, c.hmi_name))
                                                        for c in selected.channels))
            result = wire.plan(wd=staged.original_blob, od=raw, native=selected, explicit_tags=list(names),
                               reuse_existing_obj=True, selector=staged.selector(staged.target()))
            after = doc.reparse(result["new_wd_raw"])
            self.assertEqual([(c.hmi_name.value, c.obj_id) for c in after.target().channels], [("B", 1), ("A", 2)])
            self.assertEqual(doc.leaves()[0].encode(), after.leaves()[0].encode())
            self.assertEqual(after.target().status.encode(), doc.target().status.encode())
            self.assertEqual(result["new_od_raw"], raw)
            self.assertEqual(result["allocated_object_count"], 0)

    def test_two_new_channels_reuse_one_explicit_variable(self):
        with patch.object(sys, "path", [str(SCRIPTS / "native"), *sys.path]):
            selection = wire.selection()
            shared = replace(selection, channels=tuple(replace(c, hmi_name="Shared") for c in selection.channels))
            result = wire.plan(native=shared, explicit_tags=[wire.TEMP1, wire.TEMP2], reuse_existing_obj=True)
            channels = wire.decode(result["new_wd_raw"]).target().channels
            self.assertEqual(len(channels), 2)
            self.assertEqual(len({c.obj_id for c in channels}), 1)
            self.assertEqual(result["allocated_object_count"], 1)

    def test_hyphens_and_punctuation_in_both_families(self):
        for family in ("mcgs_pro", "mcgs_stu"):
            self.assertEqual(native_name(family, "siemens_s7plus", "Dev2", "Line-A.Blocks.DB-1.X:Y"),
                             "Dev2_Line_A_Blocks_DB_1_X_Y")

    def test_translation_for_bad_cpu_empty_device_and_many_devices(self):
        for message, expected in (("Expected exactly one Pro PLC.", "唯一 CPU"),
                                  ("Uninitialized Pro S7Plus device", "导入"),
                                  ("Expected exactly one Pro CDevDll S7Plus device; found 2", "查找设备"),
                                  ("Ambiguous Pro DB or table", "数组下标")):
            self.assertIn(expected, user_message(ValueError(message)))

    def test_legacy_and_current_hashes_must_not_mix(self):
        from tests.external_samples import fake_pro_delivery
        pointer = fake_pro_delivery(self)
        digest = pointer["packaged_engine_sha256"]
        self.assertTrue(aliases._installed_pro_bridge(digest))
        self.assertFalse(aliases._installed_pro_bridge("0" * 64))
        self.assertTrue(aliases.check_online_budget("mcgs_pro", [dict(var_name="A"*40)], engine_sha256=digest))
        with self.assertRaises(ValueError):
            aliases.check_online_budget("mcgs_pro", [dict(var_name="A"*40)], capabilities={"features": {}})


class OnlineRootTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]))
        import sync_plc_to_hmi_online as online
        self.online = online
        self.aliases = {"CPU-A": "Line-A", "CPU-B": "Line-A.Blocks", "站-C": "区域.二-3"}
        self.rows = [dict(tag=tag, project_key=cpu, var_name=f"Value{i}", native_type=1,
                          data_type=1, rw_dir=2, existing_channel=False, create_variable=True)
                     for i, (cpu, tag) in enumerate((
                         ("CPU-A", "Line-A.Blocks.DB.Run"),
                         ("CPU-A", "Line-A.Blocks.Tags.Run"),
                         ("CPU-B", "Line-A.Blocks.Blocks.DB.Run"),
                         ("CPU-B", "Line-A.Blocks.Tags.Table.输入"),
                         ("站-C", "区域.二-3.Tags.变量表.Run")))]

    def receipt(self, rows, keys):
        return dict(channels=rows, selected_project_keys=keys, root_aliases=dict(self.aliases),
                    live_project_key=keys[0] if len(keys) == 1 else None, status="planned",
                    cache_sha256="a"*64, operation_phase="complete", read_only=True,
                    write_attempted=False, native_result_may_be_partial=False, apply_available=True,
                    aglink_loaded=True, naming_conflicts=[], unsupported_types=[], selected_count=len(rows),
                    planned_channels_added=len(rows), planned_variables_created=len(rows),
                    channels_before_count=0, existing_channels_preserved=0, selected_existing_bindings_preserved=0)

    def narrow(self, cpu, rows, **extra):
        source, importing = {}, {}
        options = dict(import_all=not extra, bind_variables=True, skip_existing_channels=True,
                       auto_create_variables=True, **extra)
        args = SimpleNamespace(tia_plc=cpu, var_prefix="", reuse_existing_obj=False)
        self.assertTrue(self.online.narrow_plan(self.receipt(rows, list(self.aliases)), args, source,
                                                options, importing, {}))
        self.assertEqual(importing["tags"], options["tags"])
        return source, options

    def test_all_and_single_point_select_only_native_owner(self):
        for key in self.aliases:
            own = [row for row in self.rows if row["project_key"] == key]
            for single in (False, True):
                with self.subTest(cpu=key, single=single):
                    subset = own[:1] if single else self.rows
                    source, options = self.narrow(key, subset, **(
                        {"tags": [{"tag": own[0]["tag"]}]} if single else {}))
                    selected = own[:1] if single else own
                    self.assertEqual([row["tag"] for row in options["tags"]], [r["tag"] for r in selected])
                    checked = self.online.s7plus_plan_rows(self.receipt(selected, [key]), options, {}, {},
                                                           source=source)
                    self.assertEqual(list(checked.values()), selected)
        with self.assertRaises(ValueError):
            self.narrow("CPU-B", self.rows, tags=[{"tag": self.rows[0]["tag"]}])

    def test_first_plan_cannot_expand_a_single_point_within_its_cpu(self):
        tag = self.rows[2]["tag"]
        for rows, selection, reason in (
                (self.rows, dict(tags=[{"tag": tag}]), "unselected tag"),
                (self.rows, dict(path_prefixes=[tag]), "unselected tag"),
                (self.rows[2:3], dict(tags=[{"tag": tag, "rw_dir": 0}]), "read/write direction"),
                (self.rows[2:3], dict(tags=[{"tag": tag, "var_name": "Wrong"}]), "binding")):
            with self.subTest(selection=selection), self.assertRaisesRegex(RuntimeError, reason):
                self.narrow("CPU-B", rows, **selection)

    def test_same_cpu_partial_recovery_retains_the_selected_plan(self):
        from test_sync_plc_to_hmi_online_s7plus import S7PlusOnlineTests

        scenario = S7PlusOnlineTests()
        self.addCleanup(scenario.doCleanups)
        scenario.setUp()
        invoke = scenario.invoke
        with patch.object(scenario, "invoke", side_effect=lambda *flags: invoke("--tia-plc", "G2_PLC_1", *flags)):
            tags, previous = scenario.recovery_setup()
        flags = ("--tags-file", str(tags), "--resume-report", str(previous))
        receipt = previous.parent / "04b_selected_plan.json"
        original = self.online.read_json(receipt)
        self.online.write_json(receipt, dict(original, live_project_key="OtherPLC"))
        code, report = invoke("--tia-plc", "G2_PLC_1", *flags)
        self.assertEqual(code, 1)
        self.assertIn("Recovery selection differs", report["errors"][0])
        self.assertNotIn(self.online.DEVICE_S7PLUS_IMPORT_COMMAND, scenario.operations)
        self.online.write_json(receipt, original)
        code, report = invoke("--tia-plc", "G2_PLC_1", *flags)
        self.assertEqual(code, 0, report["errors"])
        self.assertTrue(report["stages"]["readback_verify"]["readback_ok"])

    def test_legacy_overlap_never_uses_longest_prefix(self):
        self.assertEqual(self.online.root_for_tag("Line-A.Blocks.DB.Run", self.aliases), "CPU-A")
        for row in self.rows[1:4]:
            with self.assertRaisesRegex(ValueError, "Ambiguous"):
                self.online.root_for_tag(row["tag"], self.aliases)
        with self.assertRaises(ValueError):
            self.online.root_for_tag(self.rows[0]["tag"], self.aliases, "CPU-B")
        with self.assertRaises(ValueError):
            self.online.root_for_tag(self.rows[0]["tag"], dict(self.aliases, other="line-a"))
        with self.assertRaises(ValueError):
            self.narrow("CPU-B", self.rows + [dict(self.rows[1], project_key="CPU-B")])
        prefixes = {"Line-A.": "A.", "Line-A.Blocks.": "B."}
        self.assertEqual(project_path(self.rows[0]["tag"], prefixes), "A.Blocks.DB.Run")
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            project_path(self.rows[1]["tag"], prefixes)

    def test_online_manifest_requires_declared_folder_and_exact_cpu(self):
        record = dict(container_kind="array_db", symbol_parts=["Tank", "Level", [-1]],
                      mcgs_kind=2, hmi_name="温度")
        tag = "Line-A.Blocks.blocks.Folder.Tank.Level[-1]"
        true_row = dict(self.rows[2], tag=tag, native_type=2)
        rows = [true_row, dict(true_row, tag=tag.replace("Folder", "OtherDB")),
                dict(true_row, tag=tag.replace(".Blocks.", "."), project_key="CPU-A")]
        args = SimpleNamespace(tia_plc="CPU-B", var_prefix="", reuse_existing_obj=False,
                               s7plus_direction_policy=None, _symbol_selection=[record])
        source = {"manifest_cpu": "cpu-b", "manifest_cache_sha256": "a" * 64}
        plan = self.receipt(rows, ["CPU-A", "CPU-B"])
        options = dict(import_all=True, bind_variables=True)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.online.narrow_plan(plan, args, source, options, {}, {})
        record["folder_path"] = ["Folder"]
        self.assertTrue(self.online.narrow_plan(plan, args, source, options, {}, {}))
        self.assertEqual(options["tags"], [dict(tag=tag, var_name="温度", rw_dir=0)])
        record["external_flags"] = dict(ExternalAccessible=True, ExternalWritable=True)
        options = dict(import_all=True, bind_variables=True)
        self.assertTrue(self.online.narrow_plan(plan, args, source, options, {}, {}))
        self.assertEqual(options["tags"], [dict(tag=tag, var_name="温度", rw_dir=2)])
        with self.assertRaisesRegex(ValueError, "Manifest"):
            self.online.narrow_plan(plan, args, dict(manifest_cpu="CPU-A"), options, {}, {})
        with self.assertRaisesRegex(ValueError, "outside the selected PLC"):
            self.online.narrow_plan(plan, SimpleNamespace(**dict(vars(args), tia_plc="CPU-A")),
                                    dict(manifest_cpu="CPU-A"), options, {}, {})

    def test_manifest_cpu_conflict_precedes_first_import_all_selection(self):
        args = SimpleNamespace(tia_plc="CPU-B", var_prefix="", reuse_existing_obj=False)
        with self.assertRaisesRegex(ValueError, "Manifest"):
            self.online.narrow_plan(self.receipt(self.rows, list(self.aliases)), args, dict(manifest_cpu="CPU-A"),
                                    dict(import_all=True, bind_variables=True), {}, {})

    def test_second_plan_digest_cannot_mask_wrong_or_missing_owner(self):
        source, options = self.narrow("CPU-B", self.rows)
        chosen = self.rows[2:4]
        valid = self.receipt(chosen, ["CPU-B"])
        for changes in (dict(selected_project_keys=["CPU-A", "CPU-B"]), dict(selected_project_keys=[]),
                        dict(selected_project_keys=["CPU-B", "CPU-B"]), dict(live_project_key="CPU-A"),
                        dict(root_aliases={**self.aliases, "CPU-B": "Line-A"}),
                        dict(channels=[dict(chosen[0], project_key="CPU-A"), chosen[1]]),
                        dict(channels=[dict(chosen[0], project_key=None), chosen[1]])):
            with self.subTest(changes=changes), self.assertRaises((RuntimeError, ValueError)):
                self.online.s7plus_plan_rows(dict(valid, **changes), options, {}, {}, source=source)
        del valid["selected_project_keys"]
        with self.assertRaises(RuntimeError):
            self.online.s7plus_plan_rows(valid, options, {}, {}, source=source)
