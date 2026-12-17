"""Anonymous wire fixtures for Pro compatibility. No project or editor is required."""
from dataclasses import replace
from pathlib import Path
from struct import pack
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from engine.adapters.hmi import native_aliases as aliases
from engine.adapters.hmi.mcgs_pro_comments import online_actions
from engine.core.errors import user_message
from engine.core.naming import native_name, pro_paths

SCRIPTS = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import test_offline_pro_s7plus_sync as wire
    from pro_s7plus_payload import ProDriverPayload, align_tree, table_manifest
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


def managed_fixture(folder):
    """Create input for ProS7ManagedChecks using only artificial identifiers."""
    folder = Path(folder)
    folder.mkdir()
    (folder / "payload.bin").write_bytes(payload())
    (folder / "channels.tsv").write_text("".join(
        f"{ALIAS}.Blocks.DB.温度[{i}]\t2\t9\tshared\n" for i in (-1, 0)), encoding="utf8")
    (folder / "identity.txt").write_text(f"{CPU}\n{ALIAS}\nTrue\n", encoding="utf8")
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


class ProPayloadTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS / "native"), *sys.path]))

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
        projected = align_tree(owner, grouped())
        self.assertEqual(wire.codec._tree_paths(projected)[0].keys(),
                         wire.codec._tree_paths(owner.tree)[0].keys())
        for bad in (grouped(True), SymbolTree.parse(wire.symbol_tree(cpu="Other"))):
            with self.assertRaises(ValueError):
                align_tree(owner, bad)
        for target, field, value in (("arr", "dimensions", ((0, 1),)),
                                     ("Real", "type_code", 10), ("Real", "byte_size", 8)):
            tree = grouped()
            setattr(tree.by_name()[target], field, value)
            with self.assertRaises(ValueError):
                align_tree(owner, tree)

    def test_grouped_dtos_plan_by_symbol_not_ordinal(self):
        old = ALIAS + ".Blocks.DB.温度[-1]"
        saved = wire.wnd(private=payload(indices=(3,)), channels=(wire.channel(old, "Existing", 9, 2),))
        data = wire.database(wire.record("Existing", 9, 2))
        sample = wire.selection()
        channels = tuple(replace(ch, path=ch.path.replace(".Blocks.DB.", ".Blocks.Folder.DB."))
                         for ch in reversed(sample.channels))
        incoming = replace(sample, tree=grouped(), channels=channels)
        plan = wire.plan(wd=saved, od=data, native=incoming,
                         explicit_tags=["PLC.Blocks.Folder.DB.温度[0]"])
        self.assertEqual(plan["allocated_objects"][0]["path"], ALIAS + ".Blocks.DB.温度[0]")
        result = wire.decode(plan["new_wd_raw"]).require_selection_source()
        self.assertEqual(result.outer.get(10).payload, wire.words(1, 0, 1))
        self.assertEqual(result.indices, (3, 4))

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
