"""Anonymous Stu archive regressions. No live bridge, ACE, or vendor files."""
from contextlib import chdir
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from engine.adapters.hmi import mcgs_stu_bridge as bridge
from engine.adapters.hmi import mcgs_stu_cleanup as cleanup
from engine.ir.models import CanonicalTagIR


SCRIPTS = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts"


def setUpModule():
    unittest.addModuleCleanup(sys.path.__setitem__, slice(None), sys.path[:])
    sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "native")]
    global w, codec, ft, native, source, offline
    import test_offline_s7plus_sync as w
    import mcs_device_s7plus as codec
    import mcs_device_freetag as ft
    import native_tool as native
    import s7plus_native_source as source
    import sync_plc_to_hmi_offline as offline


def digest(data):
    return sha256(data).hexdigest()


def manifest(*rows, cpu=None):
    return dict(schema="mcgs-plc-tags/v1", driver_family=cleanup.S7, plc={"name": cpu or w.DEVICE},
                tags=list(rows))


def fixture(*paths, shared=False):
    channels, objects = [], []
    for n, path in enumerate(paths):
        ident = 19 if shared else 19 + n
        name = f"Signal{ident}"
        ch = w.native_import_record(plc_tag=path, hmi_name=name, kind=1, index=7 + n * 3,
                                    access=2, is_array_element=False, comment=f"note{n}")
        ch.obj_id, ch.bound_flag = ident, -1
        channels.append(ch)
        if not shared or not n:
            objects.append(w.make_device_objdata_record(name, 1, ident))
    return w.fixture(channels, objects)


def two_leaves():
    wd, od = fixture(w.INPUT)
    target = codec.checked_archive(wd).device
    peer = codec.checked_archive(w.fixture()[0]).device

    def wide(text):
        return w.MfcString.new(text).encode()

    def bus(name, dev):
        token = b"CDevHalComm"
        return (struct.pack("<HHH", 0xffff, 0, len(token)) + token + wide(name) + wide("Serial")
                + bytes(18) + struct.pack("<H", 1) + dev.encode() + bytes(74) + wide("End") + bytes(4))

    doc = (struct.pack("<IBd", 9, 0, 12345.6) + wide(w.DOC) + struct.pack("<H", 2)
           + bus("Bus-A", peer) + bus("Bus-B", target))
    return doc, od, ["Bus-B", target.name.value]


def archive(wd, od, path=None, *, cpu=None):
    return cleanup._Archive(wd, od, dict(driver=cleanup.S7, device=path[-1] if path else "",
                                        full_path=path, cpu=cpu), native, codec, ft)


class StuAddTests(unittest.TestCase):
    def test_missing_old_paths_rejected_even_if_filtered(self):
        wd, od = fixture(w.INPUT, w.SPECIAL, shared=True)
        hashes = digest(wd), digest(od)
        selection = w.selection()
        selection.tree.by_name()["tag-table"].members = ()
        selection = replace(selection, channels=selection.channels[2:])
        for options in (dict(explicit_tags=[w.BLOCK]), dict(prefixes=["PLC.Blocks"]), dict(explicit_tags=[])):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "retired_channels") as caught:
                w.plan(wd, od, selection, **options)
            for path in (w.INPUT, w.SPECIAL):
                self.assertIn(path, str(caught.exception))
        self.assertEqual((digest(wd), digest(od)), hashes)
        self.assertEqual(list(archive(wd, od).by_path), [w.INPUT, w.SPECIAL])

    def test_old_scalar_type_array_or_access_cannot_drift_behind_filters(self):
        wd, od = fixture(w.INPUT)
        bad = w.selection()
        bad.tree.by_name()["Bool"].type_code += 1
        with self.assertRaises(ValueError):
            w.plan(wd, od, bad, explicit_tags=[w.SPECIAL])
        for change in (dict(is_array_element=True), dict(access=0), dict(kind=2)):
            native = w.selection()
            changed = replace(native, channels=(replace(native.channels[0], **change), *native.channels[1:]))
            with self.subTest(change=change), self.assertRaises(ValueError):
                w.plan(wd, od, changed, explicit_tags=[w.SPECIAL])
        denied = w.tag("plc_tag_table", ["急停"], table="表一", visible=False)
        with self.assertRaisesRegex(ValueError, "denies existing"):
            w.plan(wd, od, explicit_tags=[w.SPECIAL], manifest=manifest(denied))

    def test_array_bounds_and_literal_elements_cannot_replace_a_bound_array(self):
        saved = w.plan(explicit_tags=[w.BLOCK])
        for literal in (False, True):
            sample = w.selection()
            if literal:
                sample.tree.by_name()["db"].members = (w.member("温度[-2]", "Real"),)
            else:
                sample.tree.by_name()["array"].dimensions = ((-2, -1),)
                extra = replace(sample.channels[2], path=w.BLOCK.replace("[-2]", "[-1]"))
                sample = replace(sample, channels=(*sample.channels, extra))
            with self.subTest(literal=literal), self.assertRaisesRegex(ValueError, "invalidate"):
                w.plan(saved["new_wd_raw"], saved["new_od_raw"], sample, explicit_tags=[w.INPUT])

    def test_append_preserves_exact_prefix_and_replay_and_rejects_tampering(self):
        wd, od = fixture(w.INPUT, w.SPECIAL, shared=True)
        plan = w.plan(wd, od, explicit_tags=[w.BLOCK])
        offline.verify_stu_plan(plan)
        post, data = plan["new_wd_raw"], plan["new_od_raw"]
        after = archive(post, data)
        proof = after.verify_s7_addition(wd, od, plan, plan["allocated_objects"])
        self.assertEqual((proof["original_channel_count"], proof["original_variable_count"]), (2, 1))
        self.assertEqual(after.bound[19], [w.INPUT, w.SPECIAL])
        self.assertFalse(w.plan(post, data, explicit_tags=[w.BLOCK])["changed"])
        for change in (dict(rw_dir=0), dict(ch_index=30), dict(pad_u8=4),
                       dict(obj_id=0, bound_flag=0), dict(reserved_s4=w.MfcString.new("drift"))):
            doc = codec.checked_archive(post)
            old = doc.device.channels[0]
            doc.device.channels = (replace(old, **change), *doc.device.channels[1:])
            with self.subTest(change=change), self.assertRaises(ValueError):
                archive(doc.encode(), data).verify_s7_addition(wd, od, plan, plan["allocated_objects"])
        doc = codec.checked_archive(post)
        doc.device.channels = tuple(reversed(doc.device.channels[:2])) + doc.device.channels[2:]
        with self.assertRaises(ValueError):
            archive(doc.encode(), data).verify_s7_addition(wd, od, plan, plan["allocated_objects"])
        version, rows = codec.checked_objdata(data)
        rows[0].comment = w.MfcString.new("changed")
        with self.assertRaisesRegex(ValueError, "ObjData"):
            archive(post, codec.serialize_objdata_blob(data, version, rows)).verify_s7_addition(
                wd, od, plan, plan["allocated_objects"])

    def test_nonempty_retirement_stops_all_add_entry_points(self):
        plan = w.plan(explicit_tags=[w.INPUT])
        plan["retired_channels"] = [w.SPECIAL]
        with self.assertRaisesRegex(RuntimeError, "retired_channels"):
            offline.verify_stu_plan(plan)
        with patch.object(bridge, "exact_s7_plan", return_value=plan), self.assertRaisesRegex(ValueError, "退役"):
            bridge._shared_s7_plan(codec, selection=w.selection(), explicit_tags=[w.INPUT])
        with patch.object(bridge, "_offline", return_value=([], plan)), patch.object(bridge, "_publish") as publish:
            with self.assertRaisesRegex(ValueError, "退役"):
                bridge._execute_offline(None, None, None, None, [], False, None)
            publish.assert_not_called()

    def test_authorized_rename_then_add_is_relative_to_renamed_image(self):
        wd, od = fixture(w.INPUT)
        pre = archive(wd, od, cpu=w.DEVICE)
        old = pre.channel(pre.channels[0])
        target = CanonicalTagIR(canonical_key="tia::New", symbolic_path="New", symbol_parts=["钟.5Hz"],
                                container_kind="plc_tag_table", container_name="表一", mcgs_kind=1,
                                canonical_type=old.canonical_type, access="RW",
                                external_accessible=True, external_visible=True, external_writable=True)
        renamed, same, proof = pre.project([dict(mode=cleanup.REBIND, channel=old,
            variable=pre.variable(pre.ids[19]), target=target)], None)
        self.assertEqual(proof["changed_paths"], {w.INPUT: w.SPECIAL})
        self.assertEqual(od, same)
        result = w.plan(renamed, same, explicit_tags=[w.BLOCK])
        final = archive(result["new_wd_raw"], result["new_od_raw"])
        final.verify_s7_addition(renamed, same, result, result["allocated_objects"])
        self.assertEqual(final.bound[19], [w.SPECIAL])
        self.assertEqual(final.channels[0].ch_index, 7)
        with self.assertRaises(ValueError):
            final.verify_s7_addition(wd, od, result, result["allocated_objects"])


class GroupAuthorizationTests(unittest.TestCase):
    def test_manual_or_orphan_mode_cannot_expand_scope_at_execution(self):
        wd, od = fixture(w.INPUT, w.SPECIAL, shared=True)
        for mode in (cleanup.DELETE, cleanup.ORPHAN):
            for grant in (None, (), (w.INPUT,), (w.INPUT, w.SPECIAL.lower()), (w.INPUT, w.INPUT),
                          (w.INPUT, w.SPECIAL, w.BLOCK), (w.SPECIAL, w.INPUT)):
                doc = archive(wd, od, cpu=w.DEVICE)
                indexed = [doc.channel(ch, codec._index_manifest(manifest())) for ch in doc.channels]
                op = dict(mode=mode, variable=doc.variable(doc.ids[19]), manual=True,
                          missing_channel_paths=[ch.hmi_channel_path for ch in indexed],
                          channel=None if mode == cleanup.ORPHAN else indexed[0])
                if grant is not None:
                    op["approved_channel_paths"] = grant
                with self.subTest(mode=mode, grant=grant):
                    if grant != (w.SPECIAL, w.INPUT):
                        with self.assertRaisesRegex(ValueError, "逐通道授权"):
                            doc.project([op], None)
                        self.assertEqual(doc.encode(), wd)
                    else:
                        post, data, proof = doc.project([op], None)
                        self.assertEqual(set(proof["removed_paths"]), {w.INPUT, w.SPECIAL})
                        self.assertFalse(archive(post, data).channels)
                        self.assertFalse(archive(post, data).ids)

    def test_transport_and_child_recheck_original_grant(self):
        doc = archive(*fixture(w.INPUT, w.SPECIAL, shared=True), cpu=w.DEVICE)
        var = doc.variable(doc.ids[19])
        channel = doc.channel(doc.channels[0], codec._index_manifest(manifest()))
        item = cleanup.ReconcileItem(cleanup.ReconcileAction.PLC_DELETED_CHANNEL,
                                     variable=var, channel=channel, cleanup_mode=cleanup.DELETE,
                                     missing_channel_paths=var.bound_channels)
        sha = "a" * 64
        refs = {var.var_name.casefold(): dict(project_sha256=sha, var_id=19, var_name=var.var_name,
                                              is_system=False, device_channels=list(var.bound_channels))}
        prepare = cleanup.McgsStuCleanupBridge._prepare
        options = dict(manual_item_ids={item.item_id})
        with self.assertRaisesRegex(ValueError, "逐通道授权"):
            prepare([item], refs, sha, {}, **options)
        commands = prepare([item], refs, sha, {}, approved_by_item={item.item_id: var.bound_channels}, **options)
        request = dict(operations=commands, sha=sha, cpu=w.DEVICE)
        with patch.object(doc, "references", return_value=refs):
            ops = cleanup._inspect_operations(doc, None, None, request)
            self.assertEqual(tuple(ops[0]["approved_channel_paths"]), var.bound_channels)
            commands[0]["approved_channel_paths"] = [w.INPUT]
            with self.assertRaisesRegex(ValueError, "逐通道授权"):
                cleanup._inspect_operations(doc, None, None, request)

    def test_legacy_single_and_orphan_keep_original_behavior(self):
        cleanup._check_delete_scope([], ())
        cleanup._check_delete_scope([w.INPUT], ())
        with self.assertRaises(ValueError):
            cleanup._check_delete_scope([w.INPUT], [w.SPECIAL])
        doc = archive(*fixture(w.INPUT), cpu=w.DEVICE)
        _, _, proof = doc.project([dict(mode=cleanup.DELETE, variable=doc.variable(doc.ids[19]),
                                        missing_channel_paths=(w.INPUT,),
                                        channel=doc.channel(doc.channels[0], codec._index_manifest(manifest())))], None)
        self.assertEqual(proof["removed_paths"], [w.INPUT])


class IdentityTests(unittest.TestCase):
    @staticmethod
    def tree(names):
        tree = w.make_tree()
        base = tree.by_name()[w.DEVICE]
        tree.by_name()[tree.root].members = tuple(w.member("PLC" if key == "A" else key, key) for key in names)
        tree.types = (*tree.types, *(replace(base, name=key) for key in names))
        return tree

    def multi(self, key):
        wd, od = fixture(w.INPUT)
        doc = codec.checked_archive(wd)
        owner = doc.device.driver
        owner.tree = self.tree("AB")
        owner.project_list = (codec.SymbolProject("A", 7), codec.SymbolProject("B", 9))
        selection = w.selection()
        incoming = replace(selection, tree=self.tree("BCD"), provenance={"native_plc": key},
                           channels=tuple(replace(ch, path=key + ch.path[3:]) for ch in selection.channels))
        # Only the selected incoming CPU retains A's rooted declaration structure.
        extra = incoming.tree.by_name()["D" if key == "C" else "C"]
        extra.members = (*extra.members, w.member("Extra", ""))
        grant = dict(old_cpu="A", new_cpu=key, old_identity=codec.cpu_identity(owner.cache, owner.tree, "A"),
                     new_identity=codec.cpu_identity(incoming.cache, incoming.tree, key),
                     old_cache_sha256=digest(owner.cache), new_cache_sha256=digest(selection.cache))
        return doc.encode(), od, incoming, grant

    def test_rename_refuses_self_asserted_identity_and_structurally_ambiguous_root(self):
        wd, od, incoming, grant = self.multi("C")
        for forged in (dict(grant, old_identity="slot-42", new_identity="slot-42"),
                       dict(grant, new_identity=grant["old_identity"])):
            with self.assertRaisesRegex(ValueError, "rename"):
                w.plan(wd, od, incoming, cpu="C", approved_cpu_rename=forged)
        duplicate = replace(incoming, tree=self.tree("BCD"))
        with self.assertRaisesRegex(ValueError, "unique"):
            w.plan(wd, od, duplicate, cpu="C", approved_cpu_rename=grant)
        altered = incoming.tree.by_name()["C"]
        altered.members = (*altered.members, w.member("Foreign", ""))
        grant["new_identity"] = codec.cpu_identity(incoming.cache, incoming.tree, "C")
        with self.assertRaisesRegex(ValueError, "unique"):
            w.plan(wd, od, incoming, cpu="C", approved_cpu_rename=grant)

    def test_selection_manifest_and_provenance_are_never_multi_root_authorization(self):
        for key in "CD":
            wd, od, incoming, grant = self.multi(key)
            owner = codec.checked_archive(wd).device.driver
            with self.assertRaises(ValueError):
                codec.apply_saved_aliases(owner, incoming.tree, key, allow_rename=True)
            for options in ({}, {"cpu": key}, {"manifest": manifest(cpu=key)}):
                with self.subTest(cpu=key, options=options), self.assertRaisesRegex(ValueError, "root"):
                    w.plan(wd, od, incoming, **options)
            self.assertEqual(codec.select_root(incoming.tree, key).name, key)
            for change in ({"new_cpu": "B"}, {"old_cpu": "B"}, {"new_identity": "slot-41"},
                           {"new_cache_sha256": "0" * 64}, {"old_cache_sha256": "1" * 64}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    w.plan(wd, od, incoming, cpu=key, approved_cpu_rename=dict(grant, **change))
            plan = w.plan(wd, od, incoming, cpu=key, explicit_tags=[key + w.SPECIAL[3:]],
                          approved_cpu_rename=grant)
            current = codec.checked_archive(plan["new_wd_raw"]).device
            self.assertEqual([(p.name, p.flags) for p in current.driver.project_list],
                             [(key, 7), ("B", 9), ("D" if key == "C" else "C", 1)])
            self.assertEqual(codec.select_root(current.driver.tree, key).name, "PLC")
            self.assertEqual(current.channels[0].encode(), codec.checked_archive(wd).device.channels[0].encode())
            self.assertEqual(current.channels[1].plc_tag.value, w.SPECIAL)
            request = dict(driver=cleanup.S7, device="", cpu=key, approved_cpu_rename=grant, row="7")
            final = cleanup._Archive(plan["new_wd_raw"], plan["new_od_raw"], request, native, codec, ft)
            final.verify_s7_addition(wd, od, plan, plan["allocated_objects"])
            with self.assertRaises(ValueError):
                archive(final.wd, final.od).verify_s7_addition(wd, od, plan, plan["allocated_objects"])
            with patch.object(bridge, "_verify_archive_driver"):
                before = bridge._read_export(DetachedExport(wd, od, "a"), codec, request, None, original=True)
                after = bridge._read_export(DetachedExport(final.wd, final.od, "b"), codec, request, None)
            self.assertEqual((before[0]["receipt"]["cpu"], after[0]["receipt"]["cpu"]), ("A", key))

    def test_probe_refuses_unknown_cpu_before_querying_channels(self):
        wd, _, selection, _ = self.multi("C")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "test.aglink"
            cache.write_bytes(selection.cache)
            def fake(args, directory, log, timeout, **options):
                if args[0].endswith("NativeTreeProbe.exe"):
                    Path(args[3]).write_bytes(w.tlv([(3, selection.tree.encode())]).encode())
                elif args[0].endswith("NativeChannelProbe.exe"):
                    self.fail("unsafe channel probe")
            with patch.object(source, "stage_driver", return_value={}), patch.object(source, "_execute", side_effect=fake):
                for key in "CD":
                    with self.assertRaisesRegex(ValueError, "root"):
                        source.prepare_selection(wd_raw=wd, work_dir=root, aglink_cache=cache, driver_dir=root,
                                                 tia_plc=key, manifest=manifest(cpu=key))

    def test_explicit_cpu_grant_survives_probe_but_must_be_rechecked_by_planner(self):
        wd, od, incoming, grant = self.multi("C")
        root = Path(self.enterContext(TemporaryDirectory()))
        cache = root / "detached.aglink"
        cache.write_bytes(incoming.cache)
        rows = {r.path: r for r in w.selection().channels}

        def probe(args, directory, log, timeout, **options):
            if args[0].endswith("NativeTreeProbe.exe"):
                tree = self.tree("AB") if Path(args[2]).name == "rename-before.aglink" else incoming.tree
                Path(args[3]).write_bytes(w.tlv([(3, tree.encode())]).encode())
            elif args[0].endswith("NativeChannelProbe.exe"):
                paths = Path(args[2][1:]).read_text(encoding="utf-8").splitlines()
                self.assertCountEqual(paths, rows)
                lines = [f"selected_channel_count={len(paths)}"]
                for i, path in enumerate(paths):
                    r = rows[path]
                    lines += [
                        f"meta\t{path}\t00\t0\t{int(r.is_array_element)}\t\t{path}\t{path}\t{path}\tType",
                        f"record\t{i}\t{path}\t{path}\t{r.hmi_name}\t\t0\t-1\t-1\t1\t{r.access}\t{r.kind}",
                    ]
                log.write_text("\n".join(lines), encoding="utf-8")

        with patch.object(source, "stage_driver", return_value={"fake.ui": "0"*64}), \
                patch.object(source, "_execute", side_effect=probe):
            selected = source.prepare_selection(wd_raw=wd, work_dir=root, aglink_cache=cache,
                                                driver_dir=root, tia_plc="C", approved_cpu_rename=grant)
        self.assertEqual(selected.provenance["approved_cpu_rename"], grant)
        self.assertEqual(selected.provenance["native_plc_alias"], "PLC")
        with self.assertRaisesRegex(ValueError, "root"):
            w.plan(wd, od, selected, explicit_tags=[w.SPECIAL])
        plan = w.plan(wd, od, selected, explicit_tags=[w.SPECIAL], approved_cpu_rename=grant)
        self.assertEqual(plan["after_stats"]["symbol_projects"], ["C", "B", "D"])
        self.assertEqual([a["path"] for a in plan["allocated_objects"]], [w.SPECIAL])

    def test_cpu_rename_requires_an_independent_decode_of_the_saved_cache(self):
        wd, _, incoming, grant = self.multi("C")
        incoming = replace(incoming, cache=incoming.cache + b"-next")
        grant.update(new_cache_sha256=digest(incoming.cache),
                     new_identity=codec.cpu_identity(incoming.cache, incoming.tree, "C"))
        root = Path(self.enterContext(TemporaryDirectory()))
        cache = root / "new.aglink"
        cache.write_bytes(incoming.cache)
        probed = []

        def wrong_tree(args, directory, log, timeout, **options):
            if args[0].endswith("csc.exe"):
                self.assertIn("/platform:x86", args)
                return
            self.assertTrue(args[0].endswith("NativeTreeProbe.exe"))
            probed.append(Path(args[2]).read_bytes())
            Path(args[3]).write_bytes(w.tlv([(3, incoming.tree.encode())]).encode())

        with patch.object(source, "stage_driver", return_value={}), \
                patch.object(source, "_execute", side_effect=wrong_tree), \
                self.assertRaisesRegex(ValueError, "independently decoded cache"):
            source.prepare_selection(wd_raw=wd, work_dir=root, aglink_cache=cache, driver_dir=root,
                                     tia_plc="C", approved_cpu_rename=grant)
        self.assertEqual(len(probed), 2)
        self.assertEqual(probed[0], incoming.cache)
        self.assertNotEqual(probed[0], probed[1])

    def test_no_suffix_match_even_with_a_unique_negative_multidimensional_leaf(self):
        row = dict(w.tag("global_db", ["DB", "温度", [-1, 2]], kind=2),
                   gvl="DB", db_number=7, plc_tag="DB.温度[-1,2]")
        indexes = codec._index_manifest(manifest(row))
        for outer in ("OtherDB", "Folder", "db", "Outer[2]"):
            parts = ("PLC", "Blocks", outer, "DB", "温度[-1][2]")
            self.assertFalse(codec._match_manifest(parts, *indexes))
            self.assertFalse(bridge._match_catalog(codec, [".".join(parts)], manifest(row)))
            with self.assertRaises(ValueError):
                codec.manifest_selection([row], {".".join(parts): parts})
        folder = dict(row, folder_path=["Folder.1"])
        parts = ("PLC", "Blocks", '"Folder.1"', "DB", "温度[-1,2]")
        self.assertEqual(codec._match_manifest(parts, *codec._index_manifest(manifest(folder))), [folder])
        unit = dict(folder, unit_name="Unit")
        self.assertFalse(codec._match_manifest(parts, *codec._index_manifest(manifest(unit))))
        self.assertEqual(codec._match_manifest((*parts[:2], "Unit", *parts[2:]),
                                               *codec._index_manifest(manifest(unit))), [unit])
        with self.assertRaises(ValueError):
            codec._index_manifest(manifest(row, dict(row, symbol_parts=["db", "温度", [-1, 2]])))
        with self.assertRaises(ValueError):
            codec._index_manifest(manifest(row, dict(row, folder_path=["DB"])))
        with self.assertRaises(ValueError):
            codec._index_manifest(manifest(row, dict(row, db_number=8)))
        tree = w.make_tree()
        tree.by_name()["db"].members += (w.member("Value", "Bool"), w.member("VALUE", "Real"))
        with self.assertRaises(ValueError):
            codec._tree_paths(tree)

    def test_tag_permissions_require_explicit_writes_and_exclude_inputs(self):
        proof = {"aglink_cache_sha256": digest(w.selection().cache)}
        for writable, accessible, address, expected in (
                (False, True, "%MW8", 0), (None, True, "%MW8", 0), (True, None, "%MW8", 0),
                (True, True, "%MW8", 2), (True, True, "IW24", 0), (True, True, "%ex8.0", 0)):
            tag = CanonicalTagIR(access="RW", external_writable=writable, external_accessible=accessible,
                                 logical_address=address)
            row = w.tag("plc_tag_table", ["急停"], table="表一", address=address,
                        writable=writable, accessible=accessible)
            with self.subTest(writable=writable, address=address):
                self.assertEqual(bridge._tia_direction(tag), expected)
                plan = w.plan(manifest=dict(manifest(row), provenance=proof), explicit_tags=[w.INPUT])
                self.assertEqual(codec.checked_archive(plan["new_wd_raw"]).device.channels[0].rw_dir, expected)
        row = w.tag("plc_tag_table", ["急停"], table="表一")
        for parent in (False, None):
            row["external_flag_evidence"] = {"ExternalWritable": [["DB", parent], ["X", True]]}
            plan = w.plan(manifest=dict(manifest(row), provenance=proof), explicit_tags=[w.INPUT])
            self.assertEqual(plan["added_channels_by_rw_dir"], {0: 1})
        row["external_flag_evidence"] = {"ExternalAccessible": [["DB", False], ["X", True]]}
        with self.assertRaisesRegex(ValueError, "manifest_access_denied"):
            w.plan(manifest=manifest(row), explicit_tags=[w.INPUT])

    def test_write_only_cannot_be_downgraded_to_read_or_granted_without_evidence(self):
        sample = w.selection()
        sample = replace(sample, channels=(replace(sample.channels[0], access=1), *sample.channels[1:]))
        row = w.tag("plc_tag_table", ["急停"], table="表一")
        proof = {"aglink_cache_sha256": digest(sample.cache)}
        for evidence in (None, manifest(), manifest(row),
                         dict(manifest(dict(row, external_flags={"ExternalAccessible": True})), provenance=proof)):
            with self.assertRaisesRegex(ValueError, "manifest_access_denied"):
                w.plan(native=sample, explicit_tags=[w.INPUT], manifest=evidence)
        with self.assertRaises(ValueError):
            bridge._tia_direction(CanonicalTagIR(access="WO"))
        self.assertEqual(w.plan(native=sample, explicit_tags=[w.INPUT],
                                manifest=dict(manifest(row), provenance=proof))["added_channels_by_rw_dir"], {1: 1})
        self.assertEqual(w.plan(native=sample, explicit_tags=[w.INPUT],
                                direction_policy="native")["added_channels_by_rw_dir"], {1: 1})


class DetachedExport:
    """An in-memory table export for the worker's two independent reads."""
    def __init__(self, wd, od, sha):
        self.wd, self.od = wd, od
        self.index = dict(project_family="Stu", project_version="synthetic", sha256=sha)
        self.rows = {("WndDevice", "7"): {}, ("System", "ObjData"): {}}
        self.fp = {"fingerprints": {
            "WndDevice": {"7": {"lbObjects": f"binary:{len(wd)}:{digest(wd)}"}},
            "System": {"ObjData": {"lbContext": f"binary:{len(od)}:{digest(od)}"}}}}

    def blob(self, table, key, field):
        return {("WndDevice", "7", "lbObjects"): self.wd, ("System", "ObjData", "lbContext"): self.od}[table, key, field]

    def audit(self):
        reports = []
        for i in (0, 1):
            hit = codec.audit_s7plus_archive(self.wd, self.od, selector=(i,))
            reports.append(dict(hit, row_key="7", project_family="Stu", wnddevice_sha256=digest(self.wd),
                                objdata_sha256=digest(self.od)))
        return dict(**self.index, input_sha256=self.index["sha256"], object_count=len(codec.checked_objdata(self.od)[1]),
                    supported_archives_roundtrip=True, s7plus_devices_checked=reports)


class WindowRoutingTests(unittest.TestCase):
    def setUp(self):
        from engine.adapters.hmi import driver_registry
        from engine.ir.models import BindingConfig

        self.root = Path(self.enterContext(TemporaryDirectory()))
        target = self.root / "synthetic.MCS"
        target.write_bytes(b"detached")
        self.sha = digest(target.read_bytes())
        wd, od, self.path = two_leaves()
        self.export = DetachedExport(wd, od, self.sha)
        self.binding = BindingConfig(hmi_mode="offline_mcs", plc_cpu=w.DEVICE,
            hmi_device=self.path[-1], hmi_options={"device_row": 2}, hmi_project_path=str(target))
        rows = [dict(window="7", name=self.path[-1], full_path=[bus, self.path[-1]],
                     ui_path="Siemens_S7plus_1200_1500_Tag.ui", count=n)
                for n, bus in enumerate(("Bus-A", "Bus-B"))]
        self.enterContext(patch.object(driver_registry, "_worker", return_value=dict(family="Stu", rows=rows)))

    def test_f3_t_fast_online_delete_switches_to_physical_key_and_parent(self):
        import json
        from engine.adapters.hmi import driver_registry, stu_delete
        from engine.core.sync_trace import scan_trace

        with scan_trace(None) as trace:
            trace.fast = True
            live = driver_registry.verify_project_driver(replace(self.binding, hmi_mode="online_stu"),
                                                         expected_sha256=self.sha)
        self.assertEqual(live.hmi_options["device_row"], "2")
        reader = cleanup.McgsStuCleanupBridge(work_root=self.root)
        before = archive(self.export.wd, self.export.od, self.path)
        image = (stu_delete._identities([before.channel(c) for c in before.channels]),
                 {o.id: (o.name.value, o.kind, o.comment.value) for o in before.objects})

        def run(command, *, cwd, payload):
            req = json.loads(payload)
            self.assertEqual((req["row"], req["full_path"]), ("7", self.path))
            with chdir(cwd), patch("engine.adapters.hmi.jet_inventory.JetInventory", return_value=self.export):
                return cleanup._run_archive(req, SCRIPTS.parent, native, codec, ft)

        with patch.object(cleanup, "_run", side_effect=run), patch.object(
                reader, "read_offline", wraps=reader.read_offline) as read:
            saved = stu_delete._verify_disk(reader, live, self.sha, image, None, set())
            pinned = read.call_args.args[0]
            self.assertEqual((pinned.hmi_mode, pinned.hmi_options["device_row"]), ("offline_mcs", "7"))
            self.assertEqual(pinned.hmi_options["full_path"], self.path)
            self.assertEqual([c.hmi_channel_path for c in saved], [w.INPUT])
            # Other saved-inventory readers also switch mode directly.
            reader.read_offline(replace(live, hmi_mode="offline_mcs"))
        self.assertEqual(live.hmi_options["device_row"], "2")

    def test_f3_t_snapshot_forwards_resolved_parent_without_prefilled_path(self):
        import json
        from engine.adapters.hmi.mcgs_stu import McgsStuAdapter

        def read(command, *, cwd, payload):
            req = json.loads(payload)
            self.assertEqual((req["row"], req["device"], req["full_path"], req["device_path"]),
                             ("7", self.path[-1], self.path, "/".join(self.path)))
            result, *_ = bridge._read_export(self.export, codec, req, None)
            self.assertEqual(req["selector"], (1,))
            return result

        with patch.object(bridge, "_run", side_effect=read):
            channels = McgsStuAdapter().snapshot(self.binding)
        self.assertEqual([c.hmi_channel_path for c in channels], [w.INPUT])
        self.assertEqual(self.binding.hmi_options, {"device_row": 2})


class MultiLeafTests(unittest.TestCase):
    def test_same_name_requires_correct_parent_index_and_unchanged_peer(self):
        wd, od, path = two_leaves()
        with self.assertRaises(ValueError):
            codec.checked_archive(wd).select(path[-1])
        with self.assertRaises(ValueError):
            codec.checked_archive(wd).select(selector=(True,))
        self.assertEqual(codec.checked_archive(wd).select(selector=["bus-b", path[-1]])._identity()[1], (1,))
        plan = w.plan(wd, od, selector=(1,), explicit_tags=[w.SPECIAL])
        self.assertEqual(plan["device_path"], path)
        self.assertEqual(plan["device_indices"], [1])
        post, data = plan["new_wd_raw"], plan["new_od_raw"]
        archive(post, data, path).verify_s7_addition(wd, od, plan, plan["allocated_objects"])
        damaged = codec.checked_archive(post).select(selector=(0,))
        damaged.device.driver.cache += b"other"
        with self.assertRaisesRegex(ValueError, "非目标设备"):
            archive(damaged.encode(), data, path).verify_s7_addition(wd, od, plan, plan["allocated_objects"])
        with self.assertRaises(ValueError):
            archive(post, data, path).verify_s7_addition(wd, od, dict(plan, device_indices=[0]), plan["allocated_objects"])

    def test_worker_add_proves_annotated_objdata_and_rejects_wrong_leaf_receipts(self):
        if not sys.flags.isolated:
            case = "tests.test_stu_archive_v013.MultiLeafTests." + self._testMethodName
            result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-I", "-c",
                                     "import sys,unittest; sys.path.insert(0, '.'); unittest.main(module=None)", case],
                                    cwd=SCRIPTS.parents[2], capture_output=True, encoding="utf8", timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(sys, "path", sys.path[:]))
        wd, od, path = two_leaves()
        project, cache = root / "before.MCS", root / "input.aglink"
        project.write_bytes(b"synthetic-before")
        selection = w.selection()
        cache.write_bytes(selection.cache)
        selection.provenance.update(cache_sha256=digest(selection.cache))
        row = dict(w.tag("plc_tag_table", ["钟.5Hz"], table="表一"), plc_tag="Clock")
        native.save(root / "source.json", dict(manifest(row), provenance={"aglink_cache_sha256": digest(selection.cache)}))
        sha = digest(project.read_bytes())
        post = digest(b"synthetic-after")
        request = dict(project=str(project), sha=sha, row="7", device=path[-1], full_path=path,
                       device_path="/".join(path), cpu=w.DEVICE, policy="tia", dry_run=False,
                       options=dict(aglink_cache=str(cache)),
                       selected=[dict(symbol="Clock", locked=True, reviewed_path=w.SPECIAL, alias="Clock",
                                      kind=1, access="RW", comment="post-plan comment")])

        def fake_export(name):
            if name == "before":
                return DetachedExport(wd, od, sha)
            return DetachedExport((root / "patch/WndDevice_7_lbObjects.bin").read_bytes(),
                                  (root / "patch/System_ObjData_lbContext.bin").read_bytes(), post)

        def local_ps(work, action, *args):
            if action == "apply":
                (root / "candidate.MCS").write_bytes(b"synthetic-after")
                return dict(committed=True, preflight_passed=True, all_unlisted_fields_unchanged=True,
                            all_original_rows_preserved=True, all_written_values_reread_equal=True,
                            input_sha256=sha, output_sha256=post)
            self.assertEqual(action, "compare")
            left, right = (fake_export(n).fp["fingerprints"] for n in ("before", "independent"))
            changes = [dict(table=t, key=k, field=f, action="field_changed", before=left[t][k][f], after=right[t][k][f])
                       for t, k, f in (("WndDevice", "7", "lbObjects"), ("System", "ObjData", "lbContext"))]
            return dict(count=2, changes=changes, left_sha256=sha, right_sha256=post)

        self.enterContext(patch.object(bridge, "_skill_root", return_value=SCRIPTS.parent))
        self.enterContext(patch.object(bridge, "_verify_archive_driver"))
        self.enterContext(patch.object(bridge, "_baseline", side_effect=lambda p, d, name, h:
                                     dict(snapshot=p, fingerprints=name, export_directory=name)))
        self.enterContext(patch.object(bridge, "_ps", side_effect=local_ps))
        self.enterContext(patch.object(native, "Export", side_effect=fake_export))
        self.enterContext(patch.object(native, "audit", side_effect=DetachedExport.audit))
        self.enterContext(patch("engine.adapters.hmi.s7_cache._vendor", return_value=root))
        self.enterContext(patch.object(source, "prepare_selection", return_value=selection))
        with patch.object(offline, "verify_siemens_commit", wraps=offline.verify_siemens_commit) as verify:
            receipt = bridge._offline_worker(request)["receipt"]
        self.assertTrue(receipt["independent_readback"] and receipt["sibling_bytes_exact"])
        self.assertEqual(receipt["retired_channels"], [])
        self.assertEqual(receipt["original_channel_count"], 1)
        self.assertEqual(receipt["channel_count"], 2)
        self.assertEqual(receipt["device_path"], path)
        self.assertEqual(receipt["device_indices"], [1])
        self.assertEqual(digest(project.read_bytes()), sha)
        actual = verify.call_args.kwargs
        a, b = actual["audit"]["s7plus_devices_checked"]
        for hits in ([a], [b, b], [dict(b, device_indices=[True])], [dict(b, device_path=a["device_path"])],
                     [dict(b, ui_path="Other.ui")], [dict(b, channel_count=1)], [dict(b, objdata_sha256=digest(od))]):
            with self.subTest(hits=hits), self.assertRaises(RuntimeError):
                offline.verify_siemens_commit(**dict(actual, audit=dict(actual["audit"], s7plus_devices_checked=hits)))
