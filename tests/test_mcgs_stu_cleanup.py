"""Stu archive and bridge invariants using in-memory records only."""
from dataclasses import replace
import json
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

from engine.adapters.hmi import mcgs_stu_cleanup as cleanup
from engine.adapters.hmi import mcgs_stu_freetag as bridge
from engine.ir.models import BindingConfig, CanonicalTagIR


def setUpModule():
    scripts = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts"
    old_path = sys.path[:]
    unittest.addModuleCleanup(sys.path.__setitem__, slice(None), old_path)
    sys.path[:0] = [str(scripts), str(scripts / "native")]
    global ft, s7, native, sample, siemens, client
    import mcs_device_freetag as ft
    import mcs_device_s7plus as s7
    import native_tool as native
    import test_offline_freetag_sync as sample
    import test_offline_s7plus_sync as siemens
    import stu_native_client as client


def token(name):
    return struct.pack("<HHH", 0xffff, 0, len(name)) + name


def wide(name):
    return ft.MfcString.new(name).encode()


def compressed(data):
    return ft.native_zip.MARKER + struct.pack("<II", len(data), len(data)) + zlib.compress(data, 9)


def plain_child(wd):
    win = ft.StuWindow.parse(wd)
    leaf, = win.leaves
    offset = wd.index(token(leaf.kind))
    return wd[offset:leaf.end] + leaf.trailer


def peer(name, alias, ident):
    def scalar(path, value, key):
        return (wide(path) + wide(value) + wide("") * 2
                + struct.pack("<IIiIB", key, 1, -1 if key else 0, 1, 0))
    return (token(b"CDeviceDllPlc") + wide(name) + wide("Other") + bytes(20)
            + wide("Generic.4.ui") + bytes(13) + scalar("Status", "", 0)
            + struct.pack("<I", 1) + scalar("Bit1", alias, ident) + struct.pack("<I", 3) + b"ABC")


def serial(name, *children):
    return (token(b"CDevHalComm") + wide(name) + wide("Serial") + bytes(18)
            + struct.pack("<H", len(children)) + b"".join(children) + bytes(74) + wide("End") + bytes(4))


def document(*roots):
    return (struct.pack("<IBd", 9, 0, 12345.6) + wide("MCGS-SET DOCUMENT;VERSION 02.10")
            + struct.pack("<H", len(roots)) + b"".join(roots))


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.xml = self.tmp / "types.xml"
        self.wd, self.od = sample._build_synthetic_wnd_and_obj()
        self.doc = ft.WndDeviceArchive.parse(self.wd)
        self.request = dict(driver=cleanup.FT, device=self.doc.dev_name.value)
        self.archive = lambda wd, od: cleanup._Archive(wd, od, self.request, native, s7, ft)

    def test_actual_table_count_and_required_tables(self):
        tables = {"System": {}, "WndDevice": {}, "Vendor": {}}
        export = SimpleNamespace(fp={"fingerprints": tables})
        self.assertEqual(bridge._table_count(export, 3), 3)
        tables.update({f"Data{i}": {} for i in range(20)})
        self.assertEqual(bridge._table_count(export), len(tables))
        with self.assertRaises(ValueError):
            bridge._table_count(export, len(tables) - 1)
        for invalid in (None, True, float(len(tables))):
            with self.assertRaises(ValueError):
                bridge._table_count(export, invalid)
        del tables["WndDevice"]
        with self.assertRaises(ValueError):
            bridge._table_count(export, len(tables))

    def test_dynamic_table_receipt_of_both_readers(self):
        tables = {"System": {"ObjData": {}}, "WndDevice": {"0": {}}, "Plugin": {}}
        export = SimpleNamespace(fp={"fingerprints": tables}, blob=Mock(
            side_effect=lambda table, *args: self.wd if table == "WndDevice" else self.od))
        request = dict(self.request, sha="0" * 64, operations=[], changes=[], row="0", reference_names=[])
        with patch("engine.adapters.hmi.jet_inventory.JetInventory", return_value=export):
            for reader, args in ((bridge._run_archive, (ft,)), (cleanup._run_archive, (s7, ft))):
                with self.subTest(reader=reader.__module__):
                    result = reader(request, None, native, *args)
                    self.assertEqual(result["receipt"]["table_count"], len(tables))
                    self.assertEqual(result["receipt"]["device_row"], "0")
                    self.assertFalse(result["receipt"]["committed"])
            del tables["System"]
            for reader, args in ((bridge._run_archive, (ft,)), (cleanup._run_archive, (s7, ft))):
                with self.assertRaisesRegex(ValueError, "核心表"):
                    reader(request, None, native, *args)

    def test_protected_bound_peer_and_unchanged_multi_device_span(self):
        child = plain_child(self.wd)
        name = self.doc.channels[0].hmi_name.value
        left = serial("Com-A", peer("Other1", name, 2))
        right = serial("Com-B", peer("Other2", "", 0), child, peer("Other3", "", 0))
        original = compressed(document(left, right))
        archive = self.archive(original, self.od)
        self.assertEqual(archive.encode(), original)
        self.assertEqual(archive.peer_count, 3)
        self.assertFalse(archive.variable(archive.ids[2]).is_system)
        self.assertIn(2, archive.peer_ids)
        self.assertEqual(len(archive.variable(archive.ids[2]).bound_channels), 2)
        with self.assertRaisesRegex(ValueError, "受保护"):
            archive.project([dict(variable=archive.variable(archive.ids[2]),
                                  channel=archive.channel(archive.channels[0]), mode=cleanup.DELETE)], None)
        wd, od, proof = archive.project([dict(variable=archive.variable(archive.ids[3]),
                                              channel=archive.channel(archive.channels[1]), mode=cleanup.DELETE)], None)
        updated = self.archive(wd, od)
        self.assertEqual(updated.peer, archive.peer)
        self.assertEqual(list(updated.ids), [1, 2])
        self.assertTrue(all(proof["proofs"].values()))
        self.assertTrue(wd.startswith(ft.native_zip.MARKER))

    def test_duplicate_device_names_need_full_path(self):
        child = plain_child(self.wd)
        data = document(serial("Bus-A", child), serial("Bus-B", child))
        with self.assertRaisesRegex(ValueError, "唯一"):
            ft.WndDeviceArchive.parse(data, self.doc.dev_name.value)
        path = ["Bus-B", self.doc.dev_name.value]
        doc = ft.WndDeviceArchive.parse(data, full_path=path)
        doc.channels.pop()
        before, after = ft.StuWindow.parse(data), ft.StuWindow.parse(doc.encode())
        self.assertEqual([len(x.channels) for x in after.leaves], [2, 1])
        self.assertEqual(after.plain[:after.leaves[1].start], before.plain[:before.leaves[1].start])
        self.assertEqual(after.plain[after.leaves[1].end:], before.plain[before.leaves[1].end:])

    def test_multiple_s7_roots_and_other_vendor_on_same_row(self):
        wd, od = siemens.fixture(compressed=False)
        body = wd[wd.index(token(b"CDeviceDllTag")):]
        data = document(serial("Before", peer("Peer", "", 0)), body, serial("After"))
        target = ft.StuWindow.parse(data).leaves[1]
        request = dict(driver=cleanup.S7, device=target.name.value, cpu=siemens.DEVICE.swapcase())
        obj = cleanup._Archive(data, od, request, native, s7, ft)
        self.assertEqual(obj.encode(), data)
        self.assertEqual(obj.peer_count, 1)
        self.assertGreater(len(obj.leaves), 0)

    def test_noncontiguous_unbound_and_user_status_names(self):
        self.doc.system_channel = replace(self.doc.system_channel, ch_index=-2,
                                          hmi_name=ft.MfcString.new(""), obj_id=0xffffffff)
        self.doc.channels[0] = replace(self.doc.channels[0], hmi_name=ft.MfcString.new(""),
                                      obj_id=0, bound_flag=0, ch_index=12)
        archive = self.archive(self.doc.encode(), self.od)
        self.assertIsNone(archive.channel(archive.channels[0]).hmi_var_id)
        self.assertEqual(archive.verify_compiled_ids()["compiled_channel_count"], 1)
        self.assertFalse(archive.variable(archive.ids[1]).is_system)
        for name, protected in (("!Test", False), ("@Run通信状态", False), ("$Clock", True)):
            obj = replace(archive.ids[1], name=ft.obj_arch.new_string(name))
            self.assertEqual(archive.variable(obj).is_system, protected)

    def test_zero_compiled_id_needs_both_name_and_flag(self):
        version, objects = ft.parse_objdata_blob(self.od)
        objects[1] = ft.make_device_objdata_record(objects[1].name.value, objects[1].kind, 0)
        self.assertEqual(objects[1].id, 0)
        od = ft.serialize_objdata_blob(self.od, version, objects)
        self.doc.channels[0].obj_id = 0
        archive = self.archive(self.doc.encode(), od)
        self.assertEqual(archive.verify_compiled_ids()["compiled_channel_count"], 2)
        self.doc.channels[0].bound_flag = 0
        pending = self.archive(self.doc.encode(), od)
        with self.assertRaisesRegex(ValueError, "未编译"):
            pending.verify_compiled_ids()

    def test_unicode_identifier_boundary(self):
        for charset in ("utf-16le", "utf-8", "gb18030"):
            for text, hit in (("M100 + M10", False), ("M1_value", False), ("m1 + 2", True)):
                with self.subTest(charset=charset, text=text):
                    self.assertEqual(cleanup._contains_name(b"\x01" + text.encode(charset), "M1"), hit)

    def test_freetag_xml_types_and_shared_selection(self):
        self.xml.write_text("""<Symbolconfiguration><TypeList><TypeSimple name="T_BIT" iecname="BIT" size="1"/>
        <TypeEnum name="E" basetype="INT"/><TypeSubrange name="R" basetype="E"/>
        <TypeAlias name="Code" basetype="R"/><TypeString name="Label" length="20"/>
        <TypeUserDef name="Row"><UserDefElement name="A" type="Code" access="readonly"/>
        <UserDefElement name="B" type="Label"/></TypeUserDef><TypeExtension name="Vendor"/>
        <TypeArray name="A1" basetype="Row"><ArrayDim minrange="0" maxrange="1"/></TypeArray></TypeList>
        <NodeList><Node name="Enable" type="T_BIT"/><Node name="Group"><Node name="Line" type="A1"/>
        </Node></NodeList></Symbolconfiguration>""", "utf-8")
        tree, access = ft.parse_symbolconfiguration_xml(self.xml)
        self.assertEqual(access["Group.Line[1].A"], 0)
        self.assertEqual(access["Group.Line[0].B"], 2)
        tree.add_scalar_tag("One", "BOOL")
        tree.add_scalar_tag("Two.Item", "DATE")
        self.assertEqual(tree.remove_scalar_tags({"One", "Two.Item"}), 2)
        chosen = "Group.Line[1].A"
        plan = ft.plan_freetag_sync(wd_raw=compressed(self.wd), od_raw=self.od, xml_path=self.xml,
                                     explicit_tags=[chosen], rw_mode="from-xml")
        result = ft.WndDeviceArchive.parse(plan["new_wd_raw"])
        self.assertEqual([ch.plc_tag.value for ch in result.channels], [*(c.plc_tag.value for c in self.doc.channels), chosen])
        self.assertEqual(result.channels[-1].rw_dir, 0)
        archive = self.archive(plan["new_wd_raw"], plan["new_od_raw"])
        self.assertEqual(archive._ft_scalar(chosen).type_name, "T_INT")
        self.assertTrue(all(plan["proofs"].values()))

    def test_shared_alias_incremental_proof_and_unknown_tlvs(self):
        self.doc.channels.reverse()
        self.doc.channels[0].ch_index = 41
        self.doc.outer_tlv.entries.insert(0, ft.TlvEntry(90, b"extra-outer"))
        self.doc.inner_tlv.entries.append(ft.TlvEntry(91, b"extra-inner"))
        wd = compressed(self.doc.encode())
        od = compressed(self.od)
        xml = self.tmp / "symbols.xml"
        xml.write_text("""<Symbolconfiguration><TypeList>
          <TypeSimple name="Future" iecname="VendorExtension"/>
          <TypeSimple name="T_Switch" iecname="BOOL" size="1"/>
          </TypeList><NodeList><Node name="Line.运行"><Node name="A" type="T_Switch" rw_dir="0"/>
          <Node name="B" type="T_Switch" rw_dir="0"/></Node></NodeList></Symbolconfiguration>""", "utf-8")
        changes = [dict(tag="Line.运行." + x, name="@Δ_test", kind=1, comment="共享", add=True, rw_dir=0)
                   for x in ("A", "B")]
        request = dict(row="0", device=self.doc.dev_name.value, changes=changes,
                       driver_context=dict(hmi_platform="mcgs_stu", plc_platform="inovance_ifa",
                                           hmi_mode="offline_mcs", hmi_driver="inovance_freetag"))
        decoded = bridge._decode(ft, wd, od, request)
        with patch.object(native, "write_device_patch", return_value=dict(manifest="plan")) as write:
            _, preview, proofs = bridge._plan(native, ft, Mock(), self.tmp, request, wd, od, decoded)
        plan = write.call_args.args[5]
        self.assertTrue(all(proofs.values()))
        self.assertEqual(preview["receipt"]["variable_count"], 4)
        self.assertEqual([x["var_id"] for x in preview["rows"]], [3, 2, 4, 4])
        result = self.archive(plan["new_wd_raw"], plan["new_od_raw"])
        self.assertEqual(result._ft_scalar("Line.运行.A").type_name, "T_BOOL")
        self.assertEqual(result.bound[4], ["Line.运行.A", "Line.运行.B"])
        self.assertEqual(result.device.outer_tlv.get(90).payload, b"extra-outer")
        self.assertEqual(result.device.inner_tlv.get(91).payload, b"extra-inner")
        self.assertEqual([c.ch_index for c in result.channels], [41, 0, 42, 43])
        self.assertEqual(result.ids[4].comment.value, "共享")
        with self.assertRaisesRegex(ValueError, "未编译"):
            result.verify_compiled_ids()
        noop = ft.plan_freetag_sync(wd_raw=wd, od_raw=od, xml_path=xml, explicit_tags=[])
        self.assertFalse(noop["changed"])
        for reserved in ("$Time", self.doc.system_channel.hmi_name.value):
            with self.assertRaisesRegex(ValueError, "系统变量"):
                ft.plan_freetag_sync(wd_raw=wd, od_raw=od, xml_path=xml, explicit_tags=["Line.运行.A"],
                                     hmi_name_overrides={"Line.运行.A": reserved}, reuse_existing_obj=True)

    def test_metadata_update_preserves_shared_peer_and_protects_peer_status(self):
        name = self.doc.channels[0].hmi_name.value
        path = self.doc.channels[0].plc_tag.value
        changes = [dict(tag=path, name=name, kind=1, comment="改注释", old_comment="", add=False, id=2, rw_dir=2)]
        request = dict(row="0", device=self.doc.dev_name.value, changes=changes,
                       driver_context=dict(hmi_platform="mcgs_stu", plc_platform="inovance_ifa",
                                           hmi_mode="offline_mcs", hmi_driver="inovance_freetag"))
        decoded = bridge._decode(ft, self.wd, self.od, request)
        sibling = document(serial("Port", peer("Peer", name, 2)))
        export = SimpleNamespace(fp={"fingerprints": {"WndDevice": {"0": {}, "2": {}}}}, blob=Mock(return_value=sibling))
        with patch.object(native, "write_device_patch", return_value=dict(manifest="plan")) as write:
            _, preview, _ = bridge._plan(native, ft, export, self.tmp, request, self.wd, self.od, decoded)
            self.assertEqual(write.call_args.args[5]["new_wd_raw"], self.wd)
            self.assertEqual(preview["rows"][0]["comment"], "改注释")
            self.doc.system_channel = replace(self.doc.system_channel, hmi_name=ft.MfcString.new(name),
                                              obj_kind=1, ch_index=-2, obj_id=2)
            export.blob.return_value = self.doc.encode()
            with self.assertRaisesRegex(ValueError, "前像"):
                bridge._plan(native, ft, export, self.tmp, request, self.wd, self.od, decoded)
            write.assert_called_once()

    def test_nonempty_property_list_and_mfc_class_reference(self):
        child = plain_child(self.wd)
        start = child.index(self.doc.leaf.fields)
        fields = bytes(12) + struct.pack("<H", 1) + wide("Port") + struct.pack("<HIHIH", 1, 3, 1, 4, 0)
        child = child[:start] + fields + child[start + len(self.doc.leaf.fields):]
        ref = struct.pack("<H", 0x8003) + child[len(token(self.doc.leaf.kind)):]
        data = document(serial("Port1", child), serial("Port2", ref))
        parsed = ft.WndDeviceArchive.parse(data, full_path=["Port2", self.doc.dev_name.value])
        self.assertEqual(parsed.leaf.fields, fields)
        self.assertEqual(parsed.encode(), data)
        self.assertEqual(len(parsed.window.leaves), 2)

    def test_shared_cascade_preserves_ids_and_refuses_an_external_consumer(self):
        self.xml.write_text("""<Symbolconfiguration><TypeList/>
            <NodeList><Node name="Other" type="BOOL"/><Node name="New" type="BOOL"/></NodeList>
            </Symbolconfiguration>""", "utf-8")
        alias = self.doc.channels[0].hmi_name.value
        plan = ft.plan_freetag_sync(wd_raw=self.wd, od_raw=self.od, xml_path=self.xml,
            explicit_tags=["Other"], hmi_name_overrides={"Other": alias}, reuse_existing_obj=True)
        archive = self.archive(plan["new_wd_raw"], plan["new_od_raw"])
        var = archive.variable(archive.ids[2])
        channel = archive.channel(archive.channels[0])
        ref = dict(var_id=2, var_name=alias, project_sha256="abc", is_system=False,
                   scan_complete=True, uncovered_areas=[], external_references=["screen"],
                   device_channels=list(var.bound_channels))
        cleanup._authorize(cleanup.UPDATE, var, channel, ref, "abc")
        with self.assertRaisesRegex(ValueError, "引用"):
            cleanup._authorize(cleanup.CASCADE, var, channel, ref, "abc")
        cleanup._authorize(cleanup.CASCADE, var, channel, dict(ref, external_references=[]), "abc")
        tag = CanonicalTagIR(platform="inovance_ifa", canonical_key="ifa::New", symbolic_path="New",
                             canonical_type="Bool", mcgs_kind=1, access="RW")
        wd, od, proof = archive.project([dict(variable=var, channel=channel, mode=cleanup.CASCADE,
                                              target=tag)], self.xml)
        after = self.archive(wd, od)
        self.assertTrue(after.verify_links(proof)["zero_dangling_channels"])
        self.assertEqual(after.bound[2], ["New", "Other"])
        self.assertNotEqual(after.ids[2].name.value, alias)
        self.assertEqual(after.ids[3].encode(), archive.ids[3].encode())

    def test_incremental_struct_and_cross_container_rebind(self):
        self.xml.write_text("""<Symbolconfiguration><TypeList><TypeSimple name="T_BOOL" iecname="BOOL" size="1"/>
        <TypeUserDef name="Record"><UserDefElement name="Ready" type="T_BOOL"/></TypeUserDef></TypeList>
        <NodeList><Node name="Another"><Node name="Unit" type="Record"/></Node></NodeList>
        </Symbolconfiguration>""", "utf-8")
        source, _ = ft.parse_symbolconfiguration_xml(self.xml)
        self.xml.write_text(self.xml.read_text("utf-8").replace("</TypeUserDef>",
                            '<UserDefElement name="Busy" type="T_BOOL"/></TypeUserDef>'), "utf-8")
        changed, _ = ft.parse_symbolconfiguration_xml(self.xml)
        self.assertEqual(ft.merge_from_xml_tree(source, changed, {"Another.Unit.Busy"}), 1)
        self.assertEqual([x.plc_tag for x in source.flatten()], ["Another.Unit.Ready", "Another.Unit.Busy"])
        archive = self.archive(self.wd, self.od)
        new = "Another.Unit.Busy"
        tag = CanonicalTagIR(platform="inovance_ifa", canonical_key="ifa::" + new, symbolic_path=new,
                             canonical_type="Bool", mcgs_kind=1, access="RW")
        wd, od, proof = archive.project([dict(variable=archive.variable(archive.ids[2]),
            channel=archive.channel(archive.channels[0]), mode=cleanup.REBIND, target=tag)], self.xml)
        after = self.archive(wd, od)
        self.assertEqual(after.channels[0].plc_tag.value, new)
        self.assertEqual(after.channels[1].encode(), archive.channels[1].encode())
        self.assertEqual(od, self.od)
        self.assertTrue(all(proof["proofs"].values()))


class SessionTests(unittest.TestCase):
    def test_read_only_catalog_status_slot_unbound_and_driver_variant(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "mock.json"
            file.write_text("{}")
            binding = BindingConfig(plc_platform="inovance_ifa", hmi_driver="inovance_freetag",
                                    hmi_device="-Cell", hmi_options={"connection": str(file)})
            session = bridge._FreeTagSession(Mock(), binding, Path(folder))
            data = [dict(ch_index=-2, vector_index=0, tag_name="Old", var_name="old", var_type=2),
                    dict(ch_index=10, vector_index=1, tag_name="Run", var_name="", var_type=1, data_type=0, rw_dir=0),
                    dict(ch_index=15, vector_index=2, tag_name="通讯状态", var_name="USER", var_type=1, data_type=0, rw_dir=2)]
            device = dict(name="-cell", is_tag_device=True, ui_path="H5U.FreeTag.2.3.ui", channels=data,
                          channel_count=3, bound_channel_count=2)
            session._call = Mock(return_value=dict(read_only=True, devices=[device], device_count=1, total_device_count=1))
            session.data_catalog = Mock(return_value=dict(records=[
                dict(name="Old", index=1, native_id=0, native_type=2),
                dict(name="User", index=2, native_id=2, native_type=1)]))
            session.use_xml([])
            rows, _, _ = session.snapshot()
            self.assertEqual([ch.hmi_var_id for ch in rows], [None, 2])
            self.assertEqual(session.protected_ids, {0})
            data[0]["var_name"] = ""
            device["bound_channel_count"] = 1
            self.assertEqual(len(session.snapshot()[0]), 2)
            self.assertEqual(session.protected_ids, set())

    def test_unbound_catalog_without_binding_options(self):
        device = dict(name="-Free", is_tag_device=True, ui_path="Easy.FreeTag.1.ui",
                      channels=[], channel_count=0, bound_channel_count=0)
        session = SimpleNamespace(device="-free", xml={}, _call=Mock(return_value=dict(
            read_only=True, devices=[device], device_count=1, total_device_count=1)),
            _verify_ui=Mock(), data_catalog=Mock(return_value=dict(records=[])))
        self.assertEqual(bridge._FreeTagSession.snapshot(session)[0], [])
        self.assertEqual(session.device, "-Free")

    def test_client_selects_one_compatible_leaf_and_never_guesses_the_first(self):
        first = dict(is_tag_device=True, name="-PLC", ui_path="S7Plus.10.ui")
        second = dict(is_tag_device=True, name="单元 A", ui_module="AC800_FreeTag.2.ui")
        catalog = dict(ok=True, op=client.DEVICE_CATALOG_COMMAND, read_only=True,
                       devices=[first, second], device_count=2, total_device_count=2)
        self.assertEqual(client.select_tag_device(catalog, client.DEVICE_S7PLUS_PLAN_COMMAND), first["name"])
        self.assertEqual(client.select_tag_device(catalog, client.DEVICE_FREETAG_IMPORT_COMMAND), second["name"])
        self.assertNotIn("device", client.validate_device_s7plus_options({}, importing=False))
        self.assertNotIn("device", client.validate_device_s7plus_options({"device": ""}, importing=False))
        for change in (dict(devices=[second, second]), dict(devices=[first, first]), dict(read_only=False),
                       dict(total_device_count=3), dict(write_attempted=True)):
            with self.assertRaises(ValueError):
                client.select_tag_device(dict(catalog, **change), client.DEVICE_FREETAG_IMPORT_COMMAND)

    def test_client_wire_metadata_paths_and_tia_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            xml = Path(folder, "example.xml")
            xml.write_text("<Symbolconfiguration/>", "utf-8")
            spec = Path(folder, "spec.json")
            data = dict(xml_path=str(xml), vendor_version="v4",
                        tags=[dict(tag="T", var_name="A", native_type=2, custom="meta")])
            spec.write_text(json.dumps(data), "utf-8")
            options = client.device_freetag_import_specification(spec)
            self.assertEqual(options["tags"], [dict(tag="T", var_name="A", native_type=2)])
            data["tags"][0]["var_name"] = "$Time"
            spec.write_text(json.dumps(data), "utf-8")
            with self.assertRaises(ValueError):
                client.device_freetag_import_specification(spec)
            for suffix in (".AP15_1", ".als22", ".AMS22_1", ".zap23"):
                file = Path(folder) / ("mock" + suffix)
                file.touch()
                request = dict(project_file=str(file), device="-Unit",
                               tags=[dict(tag="A", var_name="Shared", rw_dir=1),
                                     dict(tag="B", var_name="Shared", rw_dir=0)])
                self.assertEqual(client.validate_device_s7plus_options(request, importing=False)["tags"],
                                 request["tags"])

    def test_serial_field_specific_readback(self):
        data = dict(path=["Network", "COM32"], native_class="CDevHalComm", driver_key="Serial.2",
                    name="COM32", native_id=0, child_driver_count=6, port_number=32, baud_rate=115200,
                    data_bits=7, stop_bits="1.5", parity="even",
                    native_codes=dict(port_number=32, baud_rate=12, data_bits=0, stop_bits=2, parity=1))
        check = dict(ok=True, native_compile_executed=True, native_compile_verified=True,
                     compile_result=0, compile_valid=1, errors=0, warnings=4)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "serial.json"
            for key, new in (("port_number", 11), ("baud_rate", 38400), ("data_bits", 8),
                             ("stop_bits", "2"), ("parity", "odd")):
                spec = dict(path=data["path"], native_id=0, field=key, before=data[key], after=new)
                path.write_text(json.dumps(spec), "utf-8")
                self.assertEqual(client.serial_specification(path, True), spec)
                record = {**data, key: new, "native_codes": {**data["native_codes"], key: 33}}
                receipt = dict(previous_record=data, record=record, modified_field=key, original_check=check,
                               status="serial_config_saved", read_only=False, write_attempted=True,
                               device_document_saved=True, project_saved=True, explicit_driver_runtime_calls=0,
                               native_result_may_be_partial=False)
                self.assertTrue(client.serial_receipt_matches(receipt, client.SERIAL_EDIT_COMMAND, spec))
                receipt["record"] = dict(record, child_driver_count=0)
                self.assertFalse(client.serial_receipt_matches(receipt, client.SERIAL_EDIT_COMMAND, spec))
