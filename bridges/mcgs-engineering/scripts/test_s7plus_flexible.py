"""Synthetic S7Plus archive, identity, selection and staging tests. No driver loaded."""
from dataclasses import replace
from pathlib import Path
import struct
import tempfile
import unittest
import zipfile
from unittest.mock import patch

import test_offline_s7plus_sync as stu
import test_offline_pro_s7plus_sync as pro
import mcs_device_s7plus as codec
import s7plus_aglink as ag
import s7plus_native_source as source


def two_plcs(tree):
    root = tree.by_name()[tree.root]
    root.members = (stu.member("PLC.Line", "Cell-2"), *root.members)
    tree.types += (stu.structure("Cell-2", stu.member("Values", "panel")),
                   stu.structure("panel", stu.member("Value", "Bool")))
    return tree


class FlexibleArchives(unittest.TestCase):
    def test_pro_target_does_not_renumber_peer_or_reduce_global_dfs(self):
        original = pro.decode(pro.wnd()).require_selection_source()
        two_plcs(original.tree)
        original.project_list = (codec.SymbolProject("Cell-2", 5), *original.project_list)
        original.indices = (0,)
        peer = "PLC.Line.Values.Value"
        row = pro.channel(peer, "Peer", 9)
        wd = pro.wnd(channels=(row,), private=original.encode())
        saved = pro.decode(wd).require_selection_source()
        with self.assertRaises(ValueError):
            _ = saved.cpu
        self.assertIs(saved.select_cpu("cell-2"), saved)
        self.assertEqual(saved.alias, "PLC.Line")
        self.assertEqual(saved.encode(), original.encode())
        native = pro.selection()
        two_plcs(native.tree)
        report = pro.plan(wd, pro.database(pro.record("Peer", 9)), native,
                          cpu=pro.CPU.swapcase(), explicit_tags=[pro.INPUT])
        archive = pro.decode(report["new_wd_raw"])
        result = archive.require_selection_source()
        self.assertEqual(result.project_list, saved.project_list)
        self.assertEqual(result.indices, (0, 2))
        self.assertEqual(result.select_cpu("Station/" + pro.CPU).alias, "PLC")
        self.assertEqual(archive.target().channels[0].encode(), row)
        self.assertTrue(report["proofs"]["inverse_exact"])
        with self.assertRaisesRegex(ValueError, "missing an existing PLC"):
            pro.plan(wd, pro.database(pro.record("Peer", 9)), cpu=pro.CPU)

    def test_renamed_cpu_updates_project_record_and_preserves_alias_and_opaque_tlvs(self):
        owner = pro.decode(pro.wnd()).require_selection_source()
        owner.outer.entries.append(stu.TlvEntry(770, b"outer-extra"))
        owner.inner.entries.append(stu.TlvEntry(777, b"inner-extra"))
        owner.project_list = (codec.SymbolProject(pro.CPU, 7),)
        name = "线-A_3"
        tree = codec.SymbolTree.parse(pro.symbol_tree(cpu=name))
        tree.by_name()[tree.root].members[0].name = "Other.Root"
        new = replace(pro.selection(), tree=tree, channels=tuple(
            replace(row, path=row.path.replace("PLC.", "Other.Root.", 1)) for row in pro.selection().channels))
        source_path = pro.INPUT.replace("PLC.", "Other.Root.", 1)
        from hashlib import sha256
        approval = dict(old_cpu=pro.CPU, new_cpu=name, old_identity=codec.cpu_identity(owner.cache, owner.tree, pro.CPU),
                        new_identity=codec.cpu_identity(new.cache, new.tree, name),
                        old_cache_sha256=sha256(owner.cache).hexdigest(), new_cache_sha256=sha256(new.cache).hexdigest())
        def migrate(grant):
            return pro.plan(pro.wnd(private=owner.encode()), native=new, cpu=name,
                            approved_cpu_rename=grant, explicit_tags=[source_path])
        for invalid in (None, dict(approval, new_identity="other"), dict(approval, old_identity="x", new_identity="x"), dict(approval, old_cache_sha256="a"*64)):
            with self.assertRaisesRegex(codec.CodecError, "rename"):
                migrate(invalid)
        plan = migrate(approval)
        self.assertEqual([row["path"] for row in plan["allocated_objects"]], [pro.INPUT])
        result = pro.decode(plan["new_wd_raw"]).require_selection_source().select_cpu(name)
        self.assertEqual(result.alias, "PLC")
        self.assertEqual(result.project_list, (codec.SymbolProject(name, 7),))
        self.assertEqual(result.outer.get(770).payload, b"outer-extra")
        self.assertEqual(result.inner.get(777).payload, b"inner-extra")

    def test_stu_legacy_uninitialized_payload_preserved_and_populated(self):
        wd, od = stu.fixture()
        original = codec.checked_archive(wd)
        driver = original.device.driver
        driver.private_map, driver.tree, driver.cache = (), codec.SymbolTree("", ()), b""
        driver.project_list = (codec.SymbolProject("", 1),)
        driver.inner.entries.append(stu.TlvEntry(123, b"vendor"))
        blank = original.encode()
        self.assertEqual(codec.checked_archive(blank).encode(), blank)
        report = stu.plan(blank, od, explicit_tags=[stu.INPUT])
        new = codec.checked_archive(report["new_wd_raw"]).device.driver
        self.assertEqual(new.project_list[0].name, stu.DEVICE)
        self.assertEqual(new.inner.get(123).payload, b"vendor")
        self.assertEqual(report["added_channel_count"], 1)
        self.assertTrue(report["proofs"]["inverse_exact"])

    def test_stu_multiple_devices_opaque_peer_and_different_window_version(self):
        wd, od = stu.fixture(compressed=False)
        device = codec.checked_archive(wd).device
        original = device.encode()
        device.name = stu.MfcString.new("-备选")
        device.ui_path = stu.MfcString.new("Vendor_S7Plus.Tag.9.ui")
        second = struct.pack("<H", 0x8001) + device.encode()[6+len(b"CDeviceDllTag"):]
        raw = codec.envelope.pack(struct.pack("<I", 7) + wd[4:-len(original)-2] +
                                  struct.pack("<H", 2) + original + second)
        doc = codec.checked_archive(raw)
        with self.assertRaises(ValueError):
            doc.select()
        target = doc.select("-备选")._identity()[1]
        report = stu.plan(raw, od, selector=target, explicit_tags=[stu.SPECIAL])
        new = codec.checked_archive(report["new_wd_raw"])
        self.assertEqual(new.version, 7)
        self.assertEqual(new.select("设备测试").device.encode(), original)
        self.assertEqual(new.select("-备选").device.channels[0].plc_tag.value, stu.SPECIAL)

    def test_pro_alternate_parent_and_processing_layout_roundtrip(self):
        props = (pro.words(1, 2, 3) + struct.pack("<H", 1) + pro.wide("Port")
                 + struct.pack("<HIHI", 1, 7, 1, 9))
        parent = pro.token(b"CDevHalNetworkV2") + pro.wide("Gateway") + pro.wide("Network") + props
        tail = bytes(6) + pro.wide("A") + pro.wide("B") + bytes(16)
        processing = (struct.pack("<H", 1) + pro.token(b"CDevDealMethodScale")
                      + pro.words(*range(8)) + pro.words(3, 5) + pro.wide("Scale"))
        first = pro.channel(pro.INPUT, "Original", 1, processing=processing)
        child = pro.token(b"CDevDll") + pro.leaf(channels=(first,), private=pro.payload((1,)), name="-Line")
        raw = pro.document(parent + struct.pack("<H", 1) + child + tail)
        wd = pro.decode(raw).select(name="Gateway/-Line")
        report = pro.plan(raw, pro.database(pro.record("Original", 1)),
                          selector=wd.selector(wd.target()), explicit_tags=[pro.TEXT])
        after = pro.decode(report["new_wd_raw"])
        self.assertEqual(after.roots[0].parent_prefix, props)
        self.assertEqual(after.target().channels[0].encode(), first)
        self.assertTrue(after.encode_plain().endswith(tail))
        self.assertTrue(report["proofs"]["inverse_exact"])

    def test_pro_extended_mfc_count_roundtrip_and_truncation(self):
        import pro_host_leaf
        count = 0xffff
        blob = struct.pack("<HI", 0xffff, count) + b"X" * count
        self.assertEqual(pro_host_leaf._count16(stu.codec.BinaryCursor(blob)), count)
        self.assertEqual(pro_host_leaf.encode_count(count), blob[:6])
        with self.assertRaises(ValueError):
            pro_host_leaf._count16(stu.codec.BinaryCursor(blob[:-1]))

    def test_variable_reuse_keeps_objdata_and_checks_status_and_kind(self):
        od = pro.database(pro.record("Plant_输入", 1), version=14.0)
        report = pro.plan(od=od, reuse_existing_obj=True, var_prefix="Plant_", explicit_tags=[pro.INPUT])
        self.assertEqual(report["new_od_raw"], od)
        self.assertEqual(report["allocated_objects"][0]["objdata_id"], 1)
        self.assertEqual(report["reused_object_count"], 1)
        with self.assertRaisesRegex(ValueError, "incompatible"):
            pro.plan(od=pro.database(pro.record("输入", 1, 2)), reuse_existing_obj=True, explicit_tags=[pro.INPUT])
        native = pro.selection()
        native = replace(native, channels=tuple(replace(r, hmi_name=pro.STATUS) for r in native.channels))
        with self.assertRaisesRegex(ValueError, "status"):
            pro.plan(native=native, reuse_existing_obj=True, explicit_tags=[pro.INPUT])
        wd, od = stu.fixture(objects=[stu.make_device_objdata_record(name="开关标签", kind=1, obj_id=1)])
        report = stu.plan(wd, od, reuse_existing_obj=True, explicit_tags=[stu.SPECIAL])
        self.assertEqual(report["new_od_raw"], od)
        self.assertEqual(report["reused_object_count"], 1)

    def test_explicit_shared_object_has_one_id_and_two_channel_slots(self):
        before = pro.selection()
        chosen = (pro.INPUT, pro.HIDDEN)
        native = replace(before, channels=tuple(replace(r, hmi_name="Shared") for r in before.channels))
        plan = pro.plan(native=native, explicit_tags=list(chosen), reuse_existing_obj=True)
        self.assertEqual((plan["allocated_object_count"], plan["reused_object_count"]), (1, 1))
        after = pro.decode(plan["new_wd_raw"])
        self.assertEqual(after.require_selection_source().indices, (1, 2))
        self.assertEqual([c.obj_id for c in after.target().channels], [1, 1])
        self.assertEqual(pro.audit(plan["new_wd_raw"], plan["new_od_raw"])["bound_objects_checked"], 2)
        before = stu.selection()
        native = replace(before, channels=tuple(replace(r, hmi_name="Shared") for r in before.channels))
        plan = stu.plan(native=native, explicit_tags=[stu.INPUT, stu.SPECIAL], reuse_existing_obj=True)
        self.assertEqual((plan["allocated_object_count"], plan["reused_object_count"]), (1, 1))
        self.assertEqual([c.hmi_name.value for c in codec.checked_archive(plan["new_wd_raw"]).device.channels],
                         ["Shared", "Shared"])

    def test_deleted_member_retires_only_its_channel_preserving_object(self):
        prior = pro.plan(explicit_tags=[pro.TEXT, pro.INPUT])
        incoming = pro.selection()
        data = incoming.tree.by_name()["data"]
        data.members = tuple(m for m in data.members if m.name != "文本")
        incoming = replace(incoming, channels=tuple(r for r in incoming.channels if r.path != pro.TEXT))
        plan = pro.plan(prior["new_wd_raw"], prior["new_od_raw"], incoming, explicit_tags=[pro.INPUT])
        self.assertEqual(plan["retired_channels"], [pro.TEXT])
        self.assertEqual(plan["new_od_raw"], prior["new_od_raw"])
        self.assertEqual(pro.decode(plan["new_wd_raw"]).require_selection_source().indices, (1,))
        self.assertTrue(plan["proofs"]["inverse_exact"])

    def test_names_write_only_and_non_english_address(self):
        valid = "Ωä국カ" * 64
        for family in ("Pro", "Stu"):
            self.assertEqual(codec.allocate_hmi_name(valid, "key", set(), project_family=family), valid)
        self.assertEqual(codec.allocate_hmi_name("Werk-A", "key", set()), "Werk_A")
        self.assertFalse(codec.allocate_hmi_name("2区", "key", set())[0].isdigit())
        native = stu.selection()
        rows = tuple(replace(row, access=1) for row in native.channels)
        write_only = replace(native, channels=rows)
        with self.assertRaisesRegex(ValueError, "manifest_access_denied"):
            stu.plan(native=write_only, explicit_tags=[stu.INPUT], direction_policy="tia")
        plan = stu.plan(native=write_only, explicit_tags=[stu.INPUT], direction_policy="native")
        self.assertEqual(codec.checked_archive(plan["new_wd_raw"]).device.channels[0].rw_dir, 1)
        manifest = pro.manifest()
        manifest["tags"][0]["logical_address"] = "%EX1.5"
        report = pro.plan(manifest=manifest, explicit_tags=[pro.INPUT])
        self.assertEqual(report["physical_io"], {pro.INPUT: "%EX1.5"})
        self.assertEqual(report["allocated_objects"][0]["planned_access"], 0)


class DetachedStaging(unittest.TestCase):
    def test_dynamic_dependencies_and_both_shared_probe_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            driver = root / "driver"
            driver.mkdir()
            for name in ("S7Plus.Tag.9.ui", "Something-Dynamic.DLL", "Another.dll", "unused.txt"):
                (driver / name).write_bytes(name.encode())
            cache = root / "data.aglink"
            cache.write_bytes(pro.CACHE)
            calls = []

            def capture(args, cwd, log, timeout):
                if len(calls) == 2:
                    raise RuntimeError("before probe")
                self.assertIn("/reference:System.Core.dll", args)
                sources = [Path(item) for item in args if item.endswith(".cs")]
                self.assertTrue(all(p.is_absolute() and p.is_file() for p in sources))
                self.assertEqual({p.name for p in sources[1:]}, {"StuS7PlusRoleBinding.cs", "StuS7PlusCompanion.cs"})
                self.assertTrue((cwd / "Something-Dynamic.DLL").is_file())
                self.assertTrue((cwd / "Another.dll").is_file())
                self.assertFalse((cwd / "unused.txt").exists())
                calls.append(sources[0].name)

            with patch.object(source, "_execute", side_effect=capture), self.assertRaisesRegex(RuntimeError, "before probe"):
                source.prepare_selection(wd_raw=stu.fixture()[0], aglink_cache=cache, driver_dir=driver, work_dir=root)
            self.assertEqual(calls, ["NativeTreeProbe.cs", "NativeChannelProbe.cs"])

    def test_multiple_project_suffixes_and_archive_paths(self):
        for suffix, number in ((".AP15_1",15),(".als17",17),(".ams22_2",22),(".zap23",23)):
            self.assertEqual(ag.tia_major("Project" + suffix), number)
        for name in ("../x.ap23", "C:/x.ap23", "nested/.. /x.ap23", "nested/x:stream"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                archive = Path(tmp) / "data.zap23"
                with zipfile.ZipFile(archive, "w") as z:
                    z.writestr(name, b"fake")
                with self.assertRaises(ValueError):
                    ag.copy_archive(archive, Path(tmp) / "unpacked")


if __name__ == "__main__":
    unittest.main()
