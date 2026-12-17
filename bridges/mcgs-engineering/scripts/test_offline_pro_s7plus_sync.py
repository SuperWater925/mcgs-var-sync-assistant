"""Pro G2 wire-format and sync regressions, without an editor, ACE or project.

The byte fixtures below use struct directly. Neither the Pro reader nor the
writer under test produces the expected CDevDll, SChlInfo, ObjData or TLV bytes.
"""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from struct import pack
import sys
import unittest

SCRIPTS = Path(__file__).resolve().parent
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "native")]

import mcs_device_s7plus as codec
import mcgs_native_zip as envelope
import pro_s7plus_objdata as objdata


CPU = "G2_Test"
UI = r"C:\Drivers\Siemens_S7plus_1200_1500_Tag.ui"
CACHE = b"AGLINK\0\0new"
STATUS = "设备0_通讯状态"
UNBOUND = 0xffffffff
TEMPLATE = "PLC.UDTs.模板.定义"
INPUT = "PLC.Tags.表一.输入"
HIDDEN = 'PLC.Tags.表一."字面.点"'
TEMP1 = "PLC.Blocks.DB.温度[-1]"
TEMP2 = "PLC.Blocks.DB.温度[0]"
TEXT = "PLC.Blocks.DB.文本"
PLACEHOLDER = "PLC.Blocks.DB.未定义"
PATHS = (TEMPLATE, INPUT, HIDDEN, TEMP1, TEMP2, TEXT)
KINDS = (1, 1, 1, 2, 2, 3)


def words(*values):
    return pack(f"<{len(values)}I", *values)


def wide(text):
    raw = text.encode("utf-16-le")
    return b"\xff\xfe\xff" + bytes([len(raw) // 2]) + raw


def utf8(text):
    raw = text.encode("utf-8")
    return words(len(raw)) + raw


def token(name):
    return pack("<HHH", 0xffff, 0, len(name)) + name


def symbol_tree(cpu=CPU, note=""):
    def node(kind, code, name, size=0):
        return pack("<BI", kind, code) + utf8(name) + utf8(note) + words(size, 2)

    def structure(name, *fields):
        members = b"".join(utf8(k) + utf8(v) + utf8("") + words(0) for k, v in fields)
        return node(2, 20, name) + words(len(fields)) + members

    # The UDT consumes index 0 even when excluded. The placeholder consumes none.
    definitions = (
        structure("MCGS_ROOT", ("PLC", cpu)),
        structure(cpu, ("UDTs", "types"), ("Tags", "tables"), ("Blocks", "blocks")),
        structure("types", ("模板", "type")),
        structure("type", ("定义", "Bool")),
        structure("tables", ("表一", "table")),
        structure("table", ("输入", "Bool"), ('"字面.点"', "Bool")),
        structure("blocks", ("DB", "data")),
        structure("data", ("未定义", ""), ("温度", "arr"), ("文本", "String")),
        node(1, 19, "arr", 8) + utf8("Real") + pack("<Iii", 1, -1, 0),
        node(0, 0, "Bool", 1), node(0, 9, "Real", 4), node(0, 16, "String", 12),
    )
    return utf8("MCGS_ROOT") + words(len(definitions)) + b"".join(definitions)


def directory(entries):
    payload = bytearray()
    offsets = bytearray()
    for key, data in entries:
        offsets.extend(words(key, 20 + len(payload), len(data)))
        payload.extend(data)
    start = 20 + len(payload)
    return words(40000, start + len(offsets), 0, len(entries), start) + payload + offsets


def payload(indices=(), *, index_blob=None, tree=None, cache=b"AGLINK\0\0old"):
    ip = "IP地址".encode("utf-8")
    field = words(36, 3, 20000, 16 + len(ip)) + ip + b"192.0.2.10"
    settings = words(50000, 1, 36 + len(field), 0, 32 + len(field), 0, 0, 0) + field + words(32)
    if index_blob is None:
        index_blob = words(len(indices), 4, *indices)
    inner = directory(((1, words(20000)), (2, words(1)),
                       (3, tree or symbol_tree()), (4, words(20000, 6, 0))))
    outer = directory((
        (1, settings), (5, cache), (7, b"opaque-7"), (9, b""),
        (10, words(1) + utf8(CPU) + words(1)), (11, b"opaque-11"), (12, b"opaque-12"),
        (99, bytes.fromhex("1b01000830750000")), (65534, index_blob), (65535, inner),
    ))
    return words(len(outer), 2, len(outer), 0) + outer + words(0)


def channel(path, name, ident, kind=1, *, lookup=UNBOUND, processing=b""):
    return (wide(path) + wide(name) + wide("") * 2 +
            pack("<4IB", ident, kind, lookup, 1, bool(processing)) + processing)


def leaf(*, ui=UI, channels=(), private=None, status=None, name="设备0"):
    if status is None:
        status = channel("通讯状态", STATUS, 0)
    if private is None:
        private = payload()
    return (wide(name) + wide("西门子_S7plus_1500_1200_以太网_自由标签") + words(1, 0, 0) +
            bytes(8) + wide(ui) + pack("<IBI", 100, 1, 30000) + status +
            words(len(channels)) + b"".join(channels) + words(len(private)) + private)


def document(*roots):
    return (pack("<IBd", 1, 0, 12345.6) + wide("MCGS-SET DOCUMENT;VERSION 01.00") +
            pack("<H", len(roots)) + b"".join(roots))


def wnd(**kwargs):
    return document(token(b"CDevDll") + leaf(**kwargs))


def record(name, ident, kind=1, *, members=(), flag=1):
    return (wide(name) + wide("") * 2 + words(kind, 0x3f800000, 100, 0, 0, 0, 0, UNBOUND, 0) +
            wide("") + words(0, 0, 0, 10, 0, 0, 0) + wide("0") +
            words(0x501502f9, 0xd01502f9, 0, ident, flag, 0, len(members)) +
            b"".join(members) + words(0, 0) + wide(""))


def database(*extra, version=13.0):
    body = words(1 + len(extra)) + record(STATUS, 0) + b"".join(extra)
    return pack("<fI", version, len(body)) + body


def selection():
    names = ("模板", "输入", "别名", "温度", "温度", "文本")
    rows = tuple(codec.S7PlusChannel(path, name, kind, 2, "[" in path)
                 for path, name, kind in zip(PATHS, names, KINDS, strict=True))
    return codec.S7PlusSelection(CACHE, codec.SymbolTree.parse(symbol_tree(note="新")), rows)


def manifest():
    def tag(name, address, **flags):
        return {
            "container_kind": "plc_tag_table", "symbol_parts": [name], "gvl": "表一",
            "logical_address": address, "mcgs_kind": 1,
            "external_flags": {"ExternalAccessible": True, "ExternalVisible": True,
                               "ExternalWritable": True, **flags},
        }

    return {"schema": "mcgs-plc-tags/v1", "driver_family": "siemens-s7plus",
            "plc": {"name": CPU},
            "tags": [tag("输入", "%I1.2"), tag("字面.点", "%Q1.3", ExternalVisible=False)]}


def plan(wd=None, od=None, native=None, **options):
    return codec.plan_s7plus_sync(project_family="Pro", wd_raw=wnd() if wd is None else wd,
                                  od_raw=database() if od is None else od,
                                  selection=selection() if native is None else native, **options)


def audit(wd, od):
    return codec.audit_s7plus_archive(wd, od, project_family="Pro")


def decode(wd):
    return codec.checked_archive(wd, project_family="Pro")


class ProArchiveTests(unittest.TestCase):
    def test_empty_pro_window_and_family_gate(self):
        raw = document()
        self.assertEqual(len(raw), 81)
        self.assertEqual(decode(raw).encode(), raw)
        self.assertEqual(decode(raw).leaves(), [])
        with self.assertRaises(ValueError):
            plan(raw)
        self.assertEqual(codec.checked_archive(raw).encode(), raw)
        self.assertEqual(decode(words(4) + raw[4:]).version, 4)

    def test_prebound_channel_and_index_are_byte_exact(self):
        row = channel(TEXT, "旧文本", 41, 3)
        wd = wnd(channels=(row,), private=payload((5,)))
        od = database(record("旧文本", 41, 3))
        doc = decode(wd)
        target = doc.target()
        self.assertEqual(doc.encode_plain(), wd)
        self.assertEqual(target.status.encode(), channel("通讯状态", STATUS, 0))
        self.assertEqual(target.channels[0].encode(), row)
        self.assertEqual(row[-17:], pack("<4IB", 41, 3, UNBOUND, 1, 0))
        self.assertEqual(target.channels_end - target.channels_start, len(row))
        source = doc.require_selection_source()
        self.assertEqual(source.scalar_paths(), PATHS)
        self.assertEqual(source.indices, (5,))
        self.assertEqual(source.encode(), payload((5,)))
        report = audit(wd, od)
        self.assertEqual(report["native_class"], "CDevDll")
        self.assertTrue(report["roundtrip_equal"] and report["status_binding_checked"])
        self.assertEqual(report["bound_objects_checked"], 1)
        self.assertEqual(report["scalar_indices_checked"], 1)

    def test_audit_identifies_nested_device_and_hashes_wire_bindings_in_order(self):
        # Siblings share a display name. Only the last one is G2.
        peer = leaf(ui=r"C:\Other\Private.ui", private=b"peer",
                    status=channel("通讯状态", "", UNBOUND))
        first = token(b"CDevDll") + peer
        sibling = pack("<H", 0x8001) + peer
        status = channel("通讯状态", "运行状态", 47)
        rows = (channel(TEXT, "字符串", 16, 3), channel(INPUT, "开关", 5))
        target = pack("<H", 0x8001) + leaf(status=status, channels=rows, private=payload((5, 1)))
        parent = token(b"CDevHalTcpip") + wide("父设备") + wide("TCP/IP") + words(1, 0, 0)
        parent += bytes(6) + pack("<H", 3) + sibling + sibling + target
        parent += bytes(6) + wide("") * 2 + bytes(16)
        od = database(record("运行状态", 47), record("开关", 5), record("字符串", 16, 3))
        report = audit(document(first, parent), od)
        self.assertEqual(report["device_path"], ["父设备", "设备0"])
        self.assertEqual(report["device_indices"], [1, 2])
        self.assertEqual(report["device_uid"], report["ui_path"])
        self.assertEqual(report["status_object_id"], 47)
        self.assertEqual(report["bindings_sha256"], sha256(status + b"".join(rows)).hexdigest())

    def test_audit_root_status_only_hash_includes_status(self):
        report = audit(wnd(), database())
        self.assertEqual(report["device_path"], ["设备0"])
        self.assertEqual(report["device_indices"], [0])
        self.assertEqual(report["device_uid"], report["ui_path"])
        self.assertEqual(report["status_object_id"], 0)
        self.assertEqual(report["bindings_sha256"], sha256(channel("通讯状态", STATUS, 0)).hexdigest())

    def test_processing_method_and_class_reference_preserved(self):
        def processed(path, name, ident, method):
            data = pack("<H", 1) + method + words(*range(8)) + words(3, 5) + wide("工程转换")
            return channel(path, name, ident, processing=data)

        rows = (processed(INPUT, "原输入", 1, token(b"CDevDealMethodGCZH")),
                processed(HIDDEN, "原输出", 2, pack("<H", 0x8003)))
        wd = wnd(channels=rows, private=payload((1, 2)))
        od = database(record("原输入", 1), record("原输出", 2))
        result = plan(wd, od, explicit_tags=[TEXT])
        channels = decode(result["new_wd_raw"]).target().channels
        self.assertEqual(tuple(row.encode() for row in channels[:2]), rows)
        self.assertIsNone(channels[2].processing)

    def test_reject_corrupt_class_references_and_processing_marker(self):
        bad_status = channel("通讯状态", STATUS, 0)[:-1] + b"\x02"
        for raw in (document(pack("<H", 0x8001) + leaf()), wnd(status=bad_status),
                    wnd()[:-1], wnd() + b"\0", document(token(b"CUnknown") + leaf())):
            with self.subTest(tail=raw[-8:]), self.assertRaises(ValueError):
                decode(raw)

    def test_reject_wrong_ui_and_ambiguous_matching_devices(self):
        wrong = wnd(ui=UI + ".backup")
        multiple = document(token(b"CDevDll") + leaf(), pack("<H", 0x8001) + leaf(name="设备1"))
        for raw in (wrong, multiple):
            with self.subTest(n=len(raw)), self.assertRaises(ValueError):
                plan(raw)

    def test_private_envelope_guards(self):
        data = payload()
        flags = data[:24] + words(3) + data[28:]
        self.assertEqual(decode(wnd(private=flags)).require_selection_source().encode(), flags)
        for offset in (0, 4, 8, 12, 16, 20, 28, 32, len(data) - 4):
            damaged = bytearray(data)
            damaged[offset] ^= 1
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                audit(wnd(private=bytes(damaged)), database())

    def test_opaque_one_byte_cache_roundtrips_only_with_an_empty_selection(self):
        for marker in (b"\x00", b"\x43", b"\xff"):
            with self.subTest(marker=marker):
                raw = payload(cache=marker)
                wd = wnd(private=raw)
                driver = decode(wd).require_selection_source()
                self.assertEqual(driver.indices, ())
                self.assertEqual(driver.cache, marker)
                self.assertEqual(driver.encode(), raw)
                self.assertEqual(driver.scalar_paths(), PATHS)
                stats = audit(wd, database())
                self.assertEqual((stats["cache_bytes"], stats["bound_objects_checked"]), (1, 0))
                self.assertTrue(stats["status_binding_checked"] and stats["roundtrip_exact"])

    def test_reject_one_byte_marker_with_host_channels_or_indices(self):
        live = (channel(INPUT, "A", 1),)
        for marker in (b"\x00", b"\x43", b"\xff"):
            for channels, indices in ((live, ()), ((), (1,)), (live, (1,))):
                raw = payload(indices, cache=marker)
                with self.subTest(marker=marker, count=len(channels), indices=indices), self.assertRaises(ValueError):
                    audit(wnd(channels=channels, private=raw), database(record("A", 1)))

    def test_reject_other_cache_markers_and_wrong_zero_channel_cpu(self):
        for raw in [payload(cache=c) for c in (b"", b"\x00\x00", b"CC", b"bad", codec.AGLINK_HEADER)] + [
            payload(cache=b"\x43", tree=symbol_tree(cpu="Other_CPU")),
            payload(cache=b"\x00", index_blob=words(0, 8)),
        ]:
            with self.subTest(digest=sha256(raw).hexdigest()), self.assertRaises(ValueError):
                audit(wnd(private=raw), database())

    def test_reject_corrupt_index_vectors(self):
        rows = (channel(INPUT, "A", 1), channel(HIDDEN, "B", 2))
        od = database(record("A", 1), record("B", 2))
        bad = {
            "missing header": words(0), "wrong width": words(2, 8, 1, 2),
            "wrong count": words(3, 4, 1, 2), "too few": words(1, 4, 1),
            "duplicate": words(2, 4, 1, 1), "out of range": words(2, 4, 1, len(PATHS)),
            "reversed": words(2, 4, 2, 1), "trailing bytes": words(2, 4, 1, 2, 0),
        }
        for label, raw in bad.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                audit(wnd(channels=rows, private=payload(index_blob=raw)), od)

    def test_reject_wrong_channel_identity_kind_or_lookup(self):
        od = database(record("原输入", 7))
        for row in (channel(INPUT, "原输入", 9), channel(INPUT, "原输入", 7, 2),
                    channel(INPUT, "别名", 7), channel(INPUT, "原输入", 7, lookup=0),
                    channel(INPUT, "", 7)):
            with self.subTest(row=row), self.assertRaises(ValueError):
                audit(wnd(channels=(row,), private=payload((1,))), od)

    def test_unbound_status_is_distinct_from_valid_object_zero(self):
        wd = wnd(status=channel("通讯状态", "", UNBOUND))
        self.assertFalse(audit(wd, database())["status_binding_checked"])
        self.assertTrue(audit(wnd(), database())["status_binding_checked"])
        with self.assertRaises(ValueError):
            audit(wnd(status=channel("通讯状态", "", 0)), database())


class ProObjDataTests(unittest.TestCase):
    def test_scalar_factory_uses_native_pro_tail_for_every_kind(self):
        for kind in (1, 2, 3):
            obj = objdata.make_device_objdata_record("测试", kind, 72)
            self.assertEqual(obj.encode(), record("测试", 72, kind))
            self.assertEqual(obj.suffix[3:5], (72, 1))

    def test_pro_12_id_group_and_pro_13_string_group(self):
        for version, member in ((12.0, words(47)), (13.0, wide("已有"))):
            with self.subTest(version=version):
                existing = record("已有", 47, 2, flag=0)
                group = record("分组", 12, UNBOUND, members=(member,), flag=0)
                od = database(existing, group, version=version)
                header, objects = codec.checked_objdata(od, project_family="Pro")
                self.assertEqual(header, pack("<f", version))
                self.assertEqual(objects[-1].members[0].value, "已有")
                self.assertEqual(objdata.serialize_objdata_blob(od, header, objects), od)
                result = plan(od=od, explicit_tags=[TEXT])
                expected = database(existing, group, record("文本", 48, 3), version=version)
                self.assertEqual(result["new_od_raw"], expected)

    def test_invalid_id_vectors_and_duplicate_identity_rejected(self):
        for raw in (database(record("重号", 0)),
                    database(record("abc", 1), record("ABC", 2)),
                    database(record("错误组", 1, UNBOUND, members=(words(137),)), version=12.0),
                    database(record("错误组", 1, UNBOUND, members=(wide("不存在"),))),
                    database()[:-1], database() + b"\0"):
            with self.subTest(n=len(raw)), self.assertRaises(ValueError):
                codec.checked_objdata(raw, project_family="Pro")

    def test_reject_new_id_colliding_with_unbound_sentinel(self):
        with self.assertRaises(ValueError):
            plan(od=database(record("末号", UNBOUND - 1)))

    def test_future_version_append_and_inverse(self):
        result = plan(od=database(version=14.0))
        self.assertEqual(result["new_od_raw"][:4], pack("<f", 14.0))
        self.assertTrue(result["proofs"]["inverse_exact"])


class ProSyncTests(unittest.TestCase):
    def test_import_from_one_byte_marker_requires_real_replacement_and_is_reversible(self):
        wd = wnd(private=payload(cache=b"\x43"))
        for cache in (b"", b"\x00", b"\x43", b"\xff", codec.AGLINK_HEADER):
            with self.subTest(cache=cache), self.assertRaisesRegex(ValueError, "AGLINK cache"):
                plan(wd, native=replace(selection(), cache=cache))
        result = plan(wd, manifest=manifest())
        self.assertTrue(result["proofs"]["inverse_exact"])
        target = decode(result["new_wd_raw"]).require_selection_source()
        self.assertEqual(target.cache, CACHE)
        self.assertEqual(target.indices, (1, 3, 4, 5))
        again = plan(result["new_wd_raw"], result["new_od_raw"], manifest=manifest())
        self.assertFalse(again["changed"])

    def test_default_import_exact_bytes_and_four_proofs(self):
        result = plan(manifest=manifest())
        self.assertEqual(result["project_family"], "Pro")
        self.assertEqual(result["bind_mode"], "prebound")
        self.assertEqual(result["added_channels_by_group"], {"Tags": 1, "Blocks": 3})
        self.assertEqual(result["excluded_by_reason"], {"udt_definition": 1, "manifest_access_denied": 1})
        self.assertEqual(result["placeholder_count"], 1)
        self.assertEqual(result["physical_io"], {INPUT: "%I1.2"})
        proofs = result["proofs"]
        for key in ("before_roundtrip_exact", "after_roundtrip_exact", "inverse_exact",
                    "protected_device_fields_exact", "existing_channel_and_objdata_records_exact",
                    "tail_preserved"):
            self.assertIs(proofs[key], True)
        rows = result["allocated_objects"]
        self.assertEqual([row["path"] for row in rows], [INPUT, TEMP1, TEMP2, TEXT])
        self.assertEqual([row["scalar_index"] for row in rows], [1, 3, 4, 5])
        names = [row["hmi_name"] for row in rows]
        self.assertEqual([names[0], names[1], names[3]], ["输入", "温度", "文本"])
        self.assertNotEqual(names[1], names[2])
        expected_channels = tuple(channel(PATHS[i], name, ident, KINDS[i])
                                  for ident, (i, name) in enumerate(zip((1, 3, 4, 5), names), 1))
        expected_payload = payload((1, 3, 4, 5), tree=symbol_tree(note="新"), cache=CACHE)
        self.assertEqual(result["new_wd_raw"], wnd(channels=expected_channels, private=expected_payload))
        self.assertEqual(result["new_od_raw"], database(*(record(name, ident, kind)
                         for ident, (name, kind) in enumerate(zip(names, (1, 2, 2, 3)), 1))))
        self.assertEqual(audit(result["new_wd_raw"], result["new_od_raw"])["bound_objects_checked"], 4)

    def test_tia_access_evidence_does_not_claim_runtime_direction(self):
        result = plan(manifest=manifest(), explicit_tags=[INPUT])
        row, = result["allocated_objects"]
        self.assertEqual((row["native_access"], row["planned_access"]), (2, 0))
        self.assertIsNone(result["wire_direction_field"])
        self.assertIs(result["runtime_direction_verified"], False)
        from pro_s7plus_sync import check_native_directions
        with self.assertRaisesRegex(ValueError, "方向"):
            check_native_directions([row])
        check_native_directions([dict(row, native_access=0)])

    def test_existing_and_new_alias_conflicts_are_deterministic(self):
        source = selection()
        preferred = ("模板", "pUmP", "1反馈/1", "冷却温度" * 15, "冷却温度" * 15, "PUMP")
        native = replace(source, channels=tuple(replace(r, hmi_name=name)
                         for r, name in zip(source.channels, preferred, strict=True)))
        od = database(record("Pump", 5, flag=0))
        first, second = (plan(od=od, native=native) for _ in range(2))
        self.assertEqual(first["new_wd_raw"], second["new_wd_raw"])
        self.assertEqual(first["new_od_raw"], second["new_od_raw"])
        names = [row["hmi_name"] for row in first["allocated_objects"]]
        self.assertEqual(len({s.casefold() for s in ["Pump", *names]}), 6)
        self.assertEqual(names[1], "PLC_1反馈_1")
        for name in names:
            self.assertLessEqual(len(name.encode("utf-16-le")), codec.HMI_NAME_BYTES)
            self.assertRegex(name, r"^[A-Za-z\u4e00-\u9fff][0-9A-Za-z_\u4e00-\u9fff]*$")

    def test_pro_alias_rejects_leading_underscore_and_reserved_words_after_normalization(self):
        reserved = {"exit", "byte", "integer", "single", "float", "string"}
        source = selection()
        for alias in ("_A", "__温度", "/X", "Exit", "BYTE", "integer", "single", "Float", "sTrInG"):
            with self.subTest(alias=alias):
                native = replace(source, channels=source.channels[:-1] +
                                 (replace(source.channels[-1], hmi_name=alias),))
                result = plan(native=native, explicit_tags=[TEXT])
                row, = result["allocated_objects"]
                actual = row["hmi_name"]
                self.assertRegex(actual, r"^[A-Za-z\u4e00-\u9fff]")
                self.assertNotIn(actual.casefold(), reserved)
                self.assertEqual(result["new_od_raw"], database(record(actual, 1, 3)))
                self.assertEqual(decode(result["new_wd_raw"]).target().channels[0].hmi_name.value, actual)

    def test_no_changes_on_repeated_import_plain_and_wrapped(self):
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped):
                wd, od = wnd(), database()
                if wrapped:
                    wd, od = envelope.pack(wd), envelope.pack(od)
                first = plan(wd, od)
                new_wd, new_od = first["new_wd_raw"], first["new_od_raw"]
                self.assertEqual(new_wd.startswith(envelope.MARKER), wrapped)
                self.assertEqual(new_od.startswith(envelope.MARKER), wrapped)
                second = plan(new_wd, new_od)
                self.assertIs(second["changed"], False)
                self.assertEqual(second["skipped_existing_count"], 5)
                self.assertEqual(second["added_channel_count"], 0)
                self.assertEqual(second["allocated_object_count"], 0)
                self.assertEqual((second["new_wd_raw"], second["new_od_raw"]), (new_wd, new_od))

    def test_append_keeps_old_index_order_and_sparse_ids(self):
        old = channel(TEXT, "保留名称", 17, 3)
        wd = wnd(channels=(old,), private=payload((5,)))
        od = database(record("保留名称", 17, 3))
        result = plan(wd, od, explicit_tags=[TEXT, INPUT])
        self.assertEqual(result["skipped_existing_count"], 1)
        doc = decode(result["new_wd_raw"])
        self.assertEqual(doc.require_selection_source().indices, (5, 1))
        self.assertEqual(doc.target().channels[0].encode(), old)
        self.assertEqual(doc.target().channels[1].encode(), channel(INPUT, "输入", 18))
        self.assertEqual(result["new_od_raw"][12:len(od)], od[12:])

    def test_peer_and_parent_network_settings_survive_append(self):
        peer = leaf(ui=r"C:\Other\Private.ui", private=b"opaque peer",
                    status=channel("通讯状态", "", UNBOUND), name="其他设备")
        first = token(b"CDevDll") + peer
        target = pack("<H", 0x8001) + leaf()
        parent = token(b"CDevHalTcpip") + wide("父设备") + wide("TCP/IP") + words(1, 0, 0)
        parent += bytes(6) + pack("<H", 1)
        parent_tail = bytes(6) + wide("192.0.2.5") + wide("127.0.0.1") + words(1, 3, 102, 2000)
        last = pack("<H", 0x8001) + peer
        raw = document(first, parent + target + parent_tail, last)
        result = plan(raw, explicit_tags=[TEXT])
        actual = result["new_wd_raw"]
        self.assertTrue(actual.startswith(raw[:81] + first + parent))
        self.assertTrue(actual.endswith(parent_tail + last))
        self.assertEqual(decode(actual).require_selection_source().indices, (5,))
        self.assertEqual(audit(actual, result["new_od_raw"])["channel_count"], 1)

    def test_access_denied_in_full_and_explicit_plans(self):
        data = manifest()
        data["tags"][0]["external_flags"]["ExternalAccessible"] = False
        result = plan(manifest=data)
        self.assertEqual(result["excluded_by_reason"]["manifest_access_denied"], 2)
        self.assertEqual(result["added_channels_by_group"], {"Blocks": 3})
        for path in (INPUT, HIDDEN):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "manifest_access_denied"):
                plan(manifest=data, explicit_tags=[path])

    def test_native_write_only_is_preserved(self):
        source = selection()
        native = replace(source, channels=tuple(replace(r, access=1) if r.path == TEXT else r
                                                for r in source.channels))
        evidence = dict(container_kind="global_db", gvl="DB", symbol_parts=["DB", "文本"], mcgs_kind=3,
                        external_flags=dict(ExternalAccessible=True, ExternalVisible=True, ExternalWritable=True))
        def run(row):
            return plan(native=native, explicit_tags=[TEXT], direction_policy="tia",
                        manifest=dict(manifest(), tags=[row],
                                      provenance={"aglink_cache_sha256": sha256(native.cache).hexdigest()}))
        result = run(evidence)
        self.assertEqual(result["added_channel_count"], 1)
        row, = result["allocated_objects"]
        self.assertEqual((row["path"], row["native_access"], row["planned_access"]), (TEXT, 1, 1))
        with self.assertRaisesRegex(ValueError, "manifest_access_denied"):
            plan(native=native, explicit_tags=[TEXT], direction_policy="tia")
        for change in (dict(external_flags={"ExternalAccessible": True}),
                       dict(external_flags={"ExternalWritable": True}),
                       dict(external_flags=dict(evidence["external_flags"], ExternalWritable=False)),
                       dict(external_flag_evidence={"ExternalWritable": [("DB", False), ("文本", True)]}),
                       dict(logical_address="%IW4"), dict(symbol_parts=["DB", "其他"])):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "manifest_access_denied"):
                run(dict(evidence, **change))

    def test_existing_denied_or_type_changed_path_blocks_refresh(self):
        wd = wnd(channels=(channel(HIDDEN, "旧变量", 1),), private=payload((2,)))
        od = database(record("旧变量", 1))
        with self.assertRaises(ValueError):
            plan(wd, od, manifest=manifest())
        source = selection()
        changed = replace(source, channels=tuple(replace(r, kind=3) if r.path == HIDDEN else r
                                                  for r in source.channels))
        with self.assertRaises(ValueError):
            plan(wd, od, native=changed)

    def test_filters_cannot_hide_permission_conflicts_on_existing_channels(self):
        wd = wnd(channels=(channel(HIDDEN, "旧变量", 1),), private=payload((2,)))
        od = database(record("旧变量", 1))
        for filters in ({"explicit_tags": [TEXT]}, {"prefixes": ["PLC.Blocks."]},
                        {"globs": ["*.文本"]}, {"regexes": [r"文本$"]}):
            with self.subTest(filters=filters):
                self.assertEqual(plan(wd, od, **filters)["added_channel_count"],
                                 3 if "prefixes" in filters else 1)
                for denied in ("ExternalAccessible", "ExternalVisible"):
                    source = manifest()
                    flags = source["tags"][1]["external_flags"]
                    flags.update(ExternalAccessible=True, ExternalVisible=True)
                    flags[denied] = False
                    with self.subTest(denied=denied), self.assertRaises(codec.CodecError):
                        plan(wd, od, manifest=source, **filters)

    def test_explicit_unbound_user_channel_cannot_count_as_successful_no_op(self):
        wd = wnd(channels=(channel(INPUT, "", UNBOUND),), private=payload((1,)))
        od = database()
        self.assertEqual(audit(wd, od)["bound_objects_checked"], 0)
        with self.assertRaises(codec.CodecError):
            plan(wd, od, explicit_tags=[INPUT])

    def test_exact_selector_and_placeholder_handling(self):
        self.assertEqual(plan(explicit_tags=[])["added_channel_count"], 0)
        for requests in ([PLACEHOLDER], [TEMPLATE], [INPUT, INPUT], [INPUT, "PLC.Tags.不存在"]):
            with self.subTest(requests=requests), self.assertRaises(ValueError):
                plan(explicit_tags=requests)
        result = plan(include_udts=True, explicit_tags=[TEMPLATE])
        self.assertEqual(result["added_channels_by_group"], {"UDTs": 1})
        self.assertEqual(decode(result["new_wd_raw"]).require_selection_source().indices, (0,))

    def test_wrong_manifest_driver_and_cpu_rejected(self):
        for incorrect in ({"driver_family": "other"}, {"plc": {"name": "CPU_B"}}):
            with self.subTest(incorrect=incorrect), self.assertRaises(ValueError):
                plan(manifest={**manifest(), **incorrect})

    def test_reject_wrong_cache_source_and_incomplete_or_duplicate_dto(self):
        source = selection()
        bad = (
            replace(source, cache=b"bad"),
            replace(source, tree=codec.SymbolTree.parse(symbol_tree(cpu="CPU_B"))),
            replace(source, channels=source.channels[:-1]),
            replace(source, channels=source.channels + (source.channels[0],)),
        )
        for native in bad:
            with self.subTest(cache=native.cache, count=len(native.channels)), self.assertRaises(ValueError):
                plan(native=native)


if __name__ == "__main__":
    unittest.main()
