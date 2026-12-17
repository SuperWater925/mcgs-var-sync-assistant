"""Synthetic regressions for Siemens S7Plus archive, selection and proof.

The native descriptor fixtures use the observed layouts with generated data.
These tests do not need a vendor executable, driver or user project.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

SCRIPTS = Path(__file__).resolve().parent
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "native")]

import mcs_device_s7plus as codec
from mcs_device_freetag import MfcString, TlvContainer, TlvEntry, make_device_objdata_record
from s7plus_channels import TagMapEntry, encode_tag_map, native_import_record
from s7plus_aglink import create_cache
DRIVER_FILES = ("AGLink40.dll", "optional-build.dll")
PROBE_OK = ("load=0x00000000 root_nonnull=True\nchild_count=0x00000000 count=1\n"
            "save=0x00000000 output_exists=True output_bytes=12\nfree=0x00000000")
from s7plus_native_source import _read_receipt, _records
import 对象归档 as objdata

DOC = "MCGS-SET DOCUMENT;VERSION 01.00"
DEVICE = "G2_Test"
INPUT = "PLC.Tags.表一.急停"
SPECIAL = 'PLC.Tags.表一."钟.5Hz"'
BLOCK = 'PLC.Blocks."1.分组".数据.温度[-2]'
UDT = "PLC.UDTs.模板.定义"
PLACEHOLDER = 'PLC.Blocks."1.分组".数据.未定义'


def member(name, type_name):
    return codec.TypeMember(name, type_name, "", 0)


def structure(name, *members):
    return codec.SymbolType(2, 20, name, "", 0, 2, members=members)


def make_tree():
    return codec.SymbolTree("MCGS_ROOT", (
        structure("MCGS_ROOT", member("PLC", DEVICE)),
        structure(DEVICE, member("Tags", "tag-group"), member("Blocks", "block-group"),
                  member("UDTs", "udt-group")),
        structure("tag-group", member("表一", "tag-table")),
        structure("tag-table", member("急停", "Bool"), member('"钟.5Hz"', "Bool")),
        structure("block-group", member('"1.分组"', "folder")),
        structure("folder", member("数据", "db")),
        structure("db", member("温度", "array"), member("未定义", "")),
        structure("udt-group", member("模板", "definition")),
        structure("definition", member("定义", "Bool")),
        codec.SymbolType(0, 0, "Bool", "", 1, 2),
        codec.SymbolType(0, 9, "Real", "", 4, 2),
        codec.SymbolType(1, 19, "array", "", 4, 2, "Real", ((-2, -2),)),
    ))


def tlv(records, reserved=0):
    return TlvContainer(40000, reserved, [TlvEntry(identifier, value) for identifier, value in records])


def fixture(channels=(), objects=(), compressed=True):
    tree = make_tree()
    state = (TagMapEntry("opaque", "state"),)
    encoded_map = encode_tag_map(state)
    packed_map = zlib.compress(encoded_map, 3)
    configuration = codec.DriverSettings(
        (7, 8, 9, 10),
        (codec.DriverProperty(36, 3, 20000, "IP地址", b"192.0.2.10"),),
    )
    private = tlv([
        (1, struct.pack("<I", 20000)), (2, struct.pack("<I", 1)), (3, tree.encode()),
        (4, b"opaque"), (5, packed_map), (6, struct.pack("<Q", len(encoded_map))),
        (7, struct.pack("<Q", len(packed_map))),
    ], 43)
    names = (codec.SymbolProject(DEVICE, 1),)
    original_cache = codec.AGLINK_HEADER + b"source"
    external = tlv([
        (1, configuration.encode()), (5, original_cache), (10, codec.encode_projects(names)),
        (99, b"opaque-outer"), (65535, private.encode()),
    ], 44)
    values = [MfcString.new(text) for text in ("通讯状态", "", "", "")]
    status = codec.DeviceChannel(*values, 0, 1, 0, 1, 0, -2, 0x0044004f, 0)
    device = codec.S7PlusDevice(
        0, MfcString.new("设备测试"), MfcString.new("Siemens S7Plus"), bytes(range(20)),
        MfcString.new(r"C:\Vendor\Siemens_S7plus_1200_1500_Tag.ui"), 100, 1, 0, 30000,
        status, tuple(channels), codec.DriverPayload(external, private, configuration, names,
                                                    original_cache, tree, state), 0,
    )
    plain = codec.WndDeviceArchive(4, 5, struct.pack("<d", 12345.6), MfcString.new(DOC), device).encode_plain()
    wnd = codec.envelope.pack(plain) if compressed else plain
    return wnd, objdata.serialize(struct.pack("<f", 16.0), list(objects))


def selection(cache=None):
    rows = (
        codec.S7PlusChannel(INPUT, "1急-停", 1, 2, False, "输入"),
        codec.S7PlusChannel(SPECIAL, "开关标签", 1, 2, False, "中文和 Unicode"),
        codec.S7PlusChannel(BLOCK, "开关标签", 2, 2, True, "温度"),
        codec.S7PlusChannel(UDT, "USER.类型", 1, 2, False),
    )
    return codec.S7PlusSelection(cache or codec.AGLINK_HEADER + b"updated", make_tree(), rows)


def tag(scope, parts, *, address=None, table=None, accessible=True, visible=True, writable=True, kind=1):
    return {
        "container_kind": scope, "symbol_parts": parts, "gvl": table,
        "logical_address": address, "mcgs_kind": kind,
        "external_flags": {
            "ExternalAccessible": accessible, "ExternalVisible": visible, "ExternalWritable": writable,
        },
    }


def plan(wnd=None, od=None, native=None, **kwargs):
    if wnd is None:
        wnd, od = fixture()
    return codec.plan_s7plus_sync(wd_raw=wnd, od_raw=od, selection=native or selection(), **kwargs)


class TestOfflineS7PlusSync(unittest.TestCase):
    def test_empty_source_has_exact_archive_and_no_target(self):
        no_devices = codec.WndDeviceArchive(4, 0, struct.pack("<d", 12345.6), MfcString.new(DOC), None)
        raw = no_devices.encode_plain()
        self.assertEqual(codec.checked_archive(raw).encode(), raw)
        with self.assertRaisesRegex(ValueError, "no S7Plus device"):
            codec.audit_s7plus_archive(raw)

    def test_input_wrapped_and_plain_roundtrip(self):
        for mode in (False, True):
            with self.subTest(mode=mode):
                wnd, od = fixture(compressed=mode)
                self.assertEqual(codec.checked_archive(wnd).encode(), wnd)
                report = codec.audit_s7plus_archive(wnd, od)
                self.assertEqual(report["channel_count"], 0)
                self.assertTrue(report["roundtrip_exact"])
                self.assertIn("mcgszipe" if mode else "plain", report["archive_variant"])

    def test_wrong_driver_fails(self):
        wnd, _ = fixture(compressed=False)
        other = wnd.replace("Siemens".encode("utf-16-le"), "Private".encode("utf-16-le"))
        self.assertTrue(codec.is_s7plus_archive(other))
        self.assertEqual(codec.checked_archive(other).encode(), other)
        other = other.replace("S7plus".encode("utf-16-le"), "OtherX".encode("utf-16-le"))
        with self.assertRaisesRegex(ValueError, "unexpected driver path"):
            codec.checked_archive(other)

    def test_truncation_and_cross_boundary_fail(self):
        wnd, _ = fixture(compressed=False)
        for corrupt in (wnd[:-1], wnd + b"\0", b"MCGSZIPE" + wnd):
            with self.subTest(length=len(corrupt)), self.assertRaises(ValueError):
                codec.checked_archive(corrupt)

    def test_unknown_tlv_roundtrips_and_duplicate_required_entry_is_rejected(self):
        wnd, _ = fixture()
        device = codec.checked_archive(wnd)
        device.device.driver.outer.entries[3] = TlvEntry(100, b"fixture")
        changed = device.encode()
        self.assertEqual(codec.checked_archive(changed).encode(), changed)
        device.device.driver.outer.entries.append(TlvEntry(10, b"duplicate"))
        with self.assertRaisesRegex(ValueError, "directory entries|entry_id=10"):
            codec.checked_archive(device.encode())

    def test_multiple_top_level_devices_roundtrip_and_truncated_vector_rejected(self):
        wnd, _ = fixture(compressed=False)
        start = len(struct.pack("<IBd", 4, 5, 12345.6)) + len(MfcString.new(DOC).encode())
        invalid = wnd[:start] + b"\x02\0" + wnd[start + 2:]
        valid = invalid + wnd[start + 2:]
        archive = codec.checked_archive(valid)
        self.assertEqual(archive.encode(), valid)
        self.assertEqual(len(archive.spans), 2)
        with self.assertRaises(ValueError):
            codec.checked_archive(invalid)

    def test_default_groups_object_linkage_and_four_proofs(self):
        result = plan()
        self.assertEqual(result["added_channels_by_group"], {"Tags": 2, "Blocks": 1})
        self.assertEqual(result["skipped_udts"], 1)
        self.assertEqual(result["placeholder_count"], 1)
        self.assertTrue(all(result["proofs"].values()))
        _, objects = codec.checked_objdata(result["new_od_raw"])
        device = codec.checked_archive(result["new_wd_raw"]).device
        self.assertEqual([obj.name.value for obj in objects], [ch.hmi_name.value for ch in device.channels])
        self.assertEqual([obj.suffix[4] for obj in objects], [1, 1, 1])
        self.assertEqual([ch.rw_dir for ch in device.channels], [0, 0, 0])
        self.assertEqual([ch.is_array_elem for ch in device.channels], [0, 0, 1])
        self.assertTrue(all((ch.obj_id, ch.bound_flag) == (0, 0) for ch in device.channels))
        self.assertEqual(device.channels[1].reserved_s4.value, "中文和 Unicode")

    def test_include_udts_only_when_explicitly_enabled(self):
        result = plan(include_udts=True)
        self.assertEqual(result["added_channels_by_group"], {"Tags": 2, "Blocks": 1, "UDTs": 1})
        self.assertEqual(result["skipped_udts"], 0)
        self.assertEqual(result["placeholder_count"], 1)

    def test_default_hmi_legalization_and_deterministic_conflicts(self):
        existing = make_device_objdata_record("开关标签", 1, 50)
        wnd, od = fixture(objects=(existing,))
        first = plan(wnd, od)
        second = plan(wnd, od)
        self.assertEqual(first["new_wd_raw"], second["new_wd_raw"])
        self.assertEqual(first["new_od_raw"], second["new_od_raw"])
        names = [row["hmi_name"] for row in first["allocated_objects"]]
        self.assertEqual(names[0], "PLC_1急_停")
        self.assertEqual(len({name.casefold() for name in names} | {existing.name.value.casefold()}), 4)
        self.assertTrue(all(len(name.encode("utf-16-le")) <= codec.HMI_NAME_BYTES for name in names))

    def test_casefold_keyword_and_utf16_bounded_naming(self):
        used = {"hello"}
        self.assertNotEqual(codec.allocate_hmi_name("Hello", INPUT, used).casefold(), "hello")
        self.assertEqual(codec.allocate_hmi_name("IF", SPECIAL, used), "PLC_IF")
        self.assertEqual(codec.allocate_hmi_name("_Keep__this_", "underscores", used), "_Keep__this_")
        name = codec.allocate_hmi_name("中文𠀀" * 39 + ".[]+é", BLOCK, used)
        self.assertLessEqual(len(name.encode("utf-16-le")), codec.HMI_NAME_BYTES)
        self.assertNotIn(".", name)

    def test_existing_binding_and_system_routing_are_preserved(self):
        existing = native_import_record(plc_tag=INPUT, hmi_name="保留绑定", kind=1,
                                        index=27, access=2, is_array_element=False)
        existing.obj_id = 19
        existing.bound_flag = -1
        retained = make_device_objdata_record("保留绑定", 1, 19)
        wnd, od = fixture(channels=(existing,), objects=(retained,))
        result = plan(wnd, od)
        source = codec.checked_archive(wnd).device
        after = codec.checked_archive(result["new_wd_raw"]).device
        self.assertEqual(source.channels[0].encode(), after.channels[0].encode())
        self.assertEqual(source.status.encode(), after.status.encode())
        self.assertEqual(source.driver.configuration.encode(), after.driver.configuration.encode())
        self.assertEqual([row.ch_index for row in after.channels], [27, 28, 29])
        self.assertEqual(result["skipped_existing_count"], 1)
        self.assertEqual(codec.audit_s7plus_archive(result["new_wd_raw"], result["new_od_raw"])["bound_objects_checked"], 3)

    def test_stale_or_broken_existing_binding_fails(self):
        channel = native_import_record(plc_tag=INPUT, hmi_name="缺失对象", kind=1,
                                       index=1, access=2, is_array_element=False)
        wnd, od = fixture(channels=(channel,))
        with self.assertRaisesRegex(ValueError, "binding"):
            plan(wnd, od)

    def test_explicit_empty_no_add_and_invalid_paths_refused(self):
        self.assertEqual(plan(explicit_tags=[])["added_channel_count"], 0)
        for paths in ( [INPUT, INPUT], ["PLC.Tags.Unknown"], [PLACEHOLDER], [UDT]):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                plan(explicit_tags=paths)

    def test_explicit_native_literal_dots_and_filters_keep_identity(self):
        report = plan(explicit_tags=[SPECIAL], prefixes=["PLC.Tags."], globs=["*钟*"], regexes=[r"5Hz"])
        self.assertEqual([row["path"] for row in report["allocated_objects"]], [SPECIAL])
        self.assertEqual(report["excluded_by_reason"]["filter_not_selected"], 2)

    def test_manifest_rights_quoted_table_name_and_db_array(self):
        manifest = {
            "provenance": {"aglink_cache_sha256": hashlib.sha256(selection().cache).hexdigest()},
            "schema": "mcgs-plc-tags/v1", "driver_family": "siemens-s7plus", "plc": {"name": DEVICE},
            "tags": [
                tag("plc_tag_table", ["急停"], table="表一", address="%I8.0"),
                tag("plc_tag_table", ["钟.5Hz"], table="表一", visible=False),
                dict(tag("global_db", ["数据", "温度", [-2]], table="数据", kind=2),
                     folder_path=["1.分组"], db_number=17),
            ],
        }
        result = plan(manifest=manifest)
        self.assertEqual(result["physical_io"], {INPUT: "%I8.0"})
        self.assertEqual(result["excluded_paths"], {SPECIAL: "manifest_access_denied"})
        self.assertEqual(result["manifest_coverage"]["manifest_matches"], 2)
        self.assertEqual({r["path"]: r["access"] for r in result["allocated_objects"]},
                         {INPUT: 0, BLOCK: 2})
        with self.assertRaisesRegex(ValueError, "manifest_access_denied"):
            plan(manifest=manifest, explicit_tags=[SPECIAL])

    def test_manifest_direction_narrows_native_permissions_without_promoting_read_only(self):
        original = selection()
        native = codec.S7PlusSelection(
            original.cache, original.tree,
            (*original.channels[:2], codec.S7PlusChannel(BLOCK, "温度", 2, 0, True), original.channels[3]),
        )
        manifest = {
            "schema": "mcgs-plc-tags/v1", "driver_family": "siemens-s7plus", "plc": {"name": DEVICE},
            "provenance": {"aglink_cache_sha256": hashlib.sha256(native.cache).hexdigest()},
            "tags": [
                tag("plc_tag_table", ["急停"], table="表一", writable=True),
                tag("plc_tag_table", ["钟.5Hz"], table="表一", writable=False),
                tag("global_db", ["数据", "温度", [-2]], kind=2, writable=True),
            ],
        }
        result = plan(native=native, manifest=manifest)
        actual = codec.checked_archive(result["new_wd_raw"]).device.channels
        self.assertEqual({row.plc_tag.value: row.rw_dir for row in actual}, {INPUT: 2, SPECIAL: 0, BLOCK: 0})
        self.assertEqual(result["added_channels_by_rw_dir"], {2: 1, 0: 2})
        self.assertEqual(
            {row["path"]: (row["native_access"], row["access"]) for row in result["allocated_objects"]},
            {INPUT: (2, 2), SPECIAL: (2, 0), BLOCK: (0, 0)},
        )
        self.assertTrue(all(result["proofs"].values()))

    def test_native_direction_cannot_expand_read_only_tia_permissions(self):
        manifest = {
            "provenance": {"aglink_cache_sha256": hashlib.sha256(selection().cache).hexdigest()},
            "schema": "mcgs-plc-tags/v1", "driver_family": "siemens-s7plus", "plc": {"name": DEVICE},
            "tags": [
                tag("plc_tag_table", ["急停"], table="表一", address="%I8.0"),
                tag("plc_tag_table", ["钟.5Hz"], table="表一", visible=False),
                tag("global_db", ["数据", "温度", [-2]], kind=2, writable=False),
            ],
        }
        tia = plan(manifest=manifest)
        native = plan(manifest=manifest, direction_policy="native")
        actual = codec.checked_archive(native["new_wd_raw"]).device.channels
        self.assertEqual({row.plc_tag.value: row.rw_dir for row in actual}, {INPUT: 0, BLOCK: 0})
        self.assertEqual(tia["added_channels_by_rw_dir"], {0: 2})
        self.assertEqual(native["added_channels_by_rw_dir"], {0: 2})
        self.assertEqual(native["excluded_paths"], tia["excluded_paths"])
        self.assertEqual(native["excluded_paths"], {SPECIAL: "manifest_access_denied"})
        self.assertEqual(native["physical_io"], {INPUT: "%I8.0"})
        self.assertEqual(native["new_channel_policy"], "native_dto_direction")
        replay = plan(native["new_wd_raw"], native["new_od_raw"], manifest=manifest, direction_policy="native")
        self.assertFalse(replay["changed"])

    def test_manifest_permission_unknown_ambiguous_or_input_stays_read_only(self):
        for rows in (
            [],
            [tag("plc_tag_table", ["急停"], table="表一", writable=None)],
            [tag("plc_tag_table", ["急停"], table="表一", accessible=None)],
            [tag("plc_tag_table", ["急停"], table="表一", address="%I8.0")],
            [tag("plc_tag_table", ["急停"], table="表一", address="%e8.0")],
            [tag("plc_tag_table", ["急停"], table="表一")] * 2,
        ):
            with self.subTest(rows=rows):
                manifest = {
                    "schema": "mcgs-plc-tags/v1", "driver_family": "siemens-s7plus",
                    "plc": {"name": DEVICE}, "tags": rows,
                    "provenance": {"aglink_cache_sha256": hashlib.sha256(selection().cache).hexdigest()},
                }
                result = plan(manifest=manifest, explicit_tags=[INPUT])
                channel = codec.checked_archive(result["new_wd_raw"]).device.channels[0]
                self.assertEqual(channel.rw_dir, 0)
                self.assertEqual(result["allocated_objects"][0]["native_access"], 2)

    def test_manifest_symbol_parts_distinguish_literal_brackets_from_arrays(self):
        self.assertEqual(codec._symbol_parts(["a[2]"], native=False), ("a[2]",))
        self.assertEqual(codec._symbol_parts(['"a[2]"'], native=True), ("a[2]",))
        self.assertEqual(codec._symbol_parts(["a[-2][0]"], native=True), ("a", -2, 0))
        self.assertEqual(codec._symbol_parts(["a", [-2, 0]], native=False), ("a", -2, 0))

    def test_replay_same_selection_is_byte_noop(self):
        first = plan()
        second = plan(first["new_wd_raw"], first["new_od_raw"])
        self.assertFalse(second["changed"])
        self.assertEqual(second["added_channel_count"], 0)
        self.assertEqual(second["new_wd_raw"], first["new_wd_raw"])
        self.assertEqual(second["new_od_raw"], first["new_od_raw"])

    def test_native_readback_requires_record_coverage_and_metadata(self):
        good = "\n".join((
            f"meta\t{INPUT}\t00\t0\t0\t输入\t{INPUT}\t{INPUT}\t{INPUT}\tBool",
            "selected_channel_count=1",
            f"record\t0\t{INPUT}\t{INPUT}\t急停\t输入\t0\t-1\t-1\t1\t2\t1",
        )).encode()
        self.assertEqual(_records(good, {INPUT})[0].path, INPUT)
        for broken in (good.replace(b"record\t0", b"record\t1"), good.replace(b"meta\t", b"lost\t")):
            with self.subTest(length=len(broken)), self.assertRaises(ValueError):
                _records(broken, {INPUT})

    def test_receipt_checks_real_storage_bytes_and_cache_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tia = root / "Test.ap21"
            cache = root / "Readout.aglink"
            files = {"System/PEData.plf": b"PLF", "System/PEData.idx": b"IDX"}
            (root / "System").mkdir()
            for key, raw in files.items():
                (root / key).write_bytes(raw)
            tia.write_bytes(b"metadata")
            cache.write_bytes(codec.AGLINK_HEADER + b"test")
            proof = root / "receipt.json"
            files[tia.name] = tia.read_bytes()
            hashes = {key: hashlib.sha256(raw).hexdigest() for key, raw in files.items()}
            proof.write_text(json.dumps({
                "source": str(tia), "source_sha256": hashes[tia.name], "success": True,
                "direct_ap21": dict(returncode=0, stdout=PROBE_OK, stderr="", output_exists=True),
                "project_files_sha256": hashes,
                "staged_project_pre_post_sha256": {**hashes, "S7PlusInput.ap21": hashes[tia.name]},
                "cache": {"file": cache.name, "mode": "direct_ap21", "exists": True,
                          "sha256": hashlib.sha256(cache.read_bytes()).hexdigest(),
                          "bytes": cache.stat().st_size},
            }), encoding="utf-8")
            self.assertTrue(_read_receipt(proof, tia, None)[1]["cache_snapshot_matched"])
            cache.write_bytes(codec.AGLINK_HEADER + b"fake")
            with self.assertRaisesRegex(ValueError, "cache bytes differ"):
                _read_receipt(proof, tia, None)
            cache.write_bytes(codec.AGLINK_HEADER + b"test")
            (root / "System/PEData.idx").write_bytes(b"stale")
            with self.assertRaisesRegex(ValueError, "different TIA component"):
                _read_receipt(proof, tia, None)

    def test_missing_native_catalog_entry_fails_before_build(self):
        native = selection()
        incomplete = codec.S7PlusSelection(native.cache, native.tree, native.channels[:-1])
        with self.assertRaisesRegex(ValueError, "evidence is incomplete"):
            plan(native=incomplete)

    def test_direct_ap20_and_ap21_alias_preserve_immutable_inputs(self):
        for suffix, expected in ((".ap20", [".ap20"]), (".ap21", [".ap21", ".ap20"]),
                                 (".ap24_1", [".ap24_1", ".ap20"]), (".als22", [".als22", ".ap20"]),
                                 (".ams19", [".ams19"]), (".ap15_1", [".ap15_1"])):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                staged = root / "source"
                (staged / "System").mkdir(parents=True)
                project = staged / ("Test" + suffix)
                project.write_bytes(b"metadata")
                (staged / "System/PEData.plf").write_bytes(b"plf")
                (staged / "System/PEData.idx").write_bytes(b"idx")
                vendor = root / "vendor"
                vendor.mkdir()
                for filename in DRIVER_FILES:
                    (vendor / filename).write_bytes(b"fixture")
                visited = []

                def command(args, directory, timeout):
                    if args[1] != "project":
                        return subprocess.CompletedProcess(args, 0, "", "")
                    source = Path(args[3])
                    self.assertFalse(source.is_relative_to(staged))
                    self.assertEqual(source.read_bytes(), project.read_bytes())
                    visited.append(source.suffix)
                    if len(visited) == 1 and len(expected) > 1:
                        return subprocess.CompletedProcess(args, 3, "load=0xFFFA0075 root_nonnull=False", "")
                    Path(args[4]).write_bytes(codec.AGLINK_HEADER + b"test")
                    return subprocess.CompletedProcess(args, 0, PROBE_OK, "")

                with patch("s7plus_aglink.run_command", side_effect=command):
                    result = create_cache(project, vendor, root / "run", 30)
                self.assertEqual(visited, expected)
                self.assertEqual(result["cache"]["mode"], "direct_" + suffix[1:] if len(expected) == 1 else "alias_ap20")
                self.assertEqual([item.name for item in staged.iterdir() if item.is_file()], [project.name])
                self.assertEqual(project.read_bytes(), b"metadata")

    def test_activation_timeout_does_not_retry_via_alias(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            (source / "System").mkdir(parents=True)
            project = source / "Test.ap21"
            project.write_bytes(b"metadata")
            (source / "System/PEData.plf").write_bytes(b"plf")
            (source / "System/PEData.idx").write_bytes(b"idx")
            for filename in DRIVER_FILES:
                (root / filename).write_bytes(b"fixture")
            command = lambda args, cwd, timeout: subprocess.CompletedProcess(
                args, 124 if args[1] == "project" else 0, "", "",
            )
            with patch("s7plus_aglink.run_command", side_effect=command) as probe:
                with self.assertRaisesRegex(RuntimeError, "Activation"):
                    create_cache(project, root, root / "run", 30)
            self.assertEqual(probe.call_count, 2)
            self.assertFalse(any((root / "run").rglob("*.ap20")))
            self.assertFalse(any((root / "run").rglob("receipt.json")))
            self.assertTrue(any((root / "run").rglob("failure.json")))

    def test_other_driver_row_stays_unread_and_patch_is_bounded(self):
        import native_tool

        calls = []
        wnd, od = fixture()

        class DetachedExport:
            index = {"sha256": "a" * 64}
            fp = {"fingerprints": {
                "WndDevice": {"2": {"lbObjects": f"binary:{len(wnd)}:{hashlib.sha256(wnd).hexdigest()}"}},
                "System": {"ObjData": {"lbContext": f"binary:{len(od)}:{hashlib.sha256(od).hexdigest()}"}},
            }}
            rows = {("WndDevice", "2"): {}, ("WndDevice", "9"): {}, ("System", "ObjData"): {}}

            def blob(self, table, key, field):
                calls.append((table, key, field))
                if (table, key) == ("WndDevice", "2"):
                    return wnd
                if (table, key) == ("System", "ObjData"):
                    return od
                self.fail_unknown_row(table, key)

            @staticmethod
            def fail_unknown_row(table, key):
                raise AssertionError(f"Unexpected baseline row access: {table}/{key}")

        with tempfile.TemporaryDirectory() as temp, patch("s7plus_native_source.prepare_selection", return_value=selection()):
            root = Path(temp)
            cache = root / "saved.aglink"
            cache.write_bytes(selection().cache)
            out = root / "plan"
            native_tool.sync_s7plus_offline(DetachedExport(), out, device_row="2", aglink_cache=cache)
            commands = json.loads((out / "manifest.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(calls, [("WndDevice", "2", "lbObjects"), ("System", "ObjData", "lbContext")])
        self.assertEqual(set(commands) & {"operations", "input_sha256"}, {"operations", "input_sha256"})
        operations = commands["operations"]
        self.assertEqual(len(operations), 2)
        self.assertEqual({op["table"] for op in operations}, {"WndDevice", "System"})
        self.assertEqual({str(op["key"]) for op in operations}, {"2", "ObjData"})
        self.assertEqual(commands["input_sha256"], "a" * 64)
        by_table = {item["table"]: item for item in operations}
        self.assertEqual(by_table["WndDevice"]["before"]["lbObjects"],
                         DetachedExport.fp["fingerprints"]["WndDevice"]["2"]["lbObjects"])
        self.assertEqual(by_table["System"]["before"]["lbContext"],
                         DetachedExport.fp["fingerprints"]["System"]["ObjData"]["lbContext"])


if __name__ == "__main__":
    unittest.main()
