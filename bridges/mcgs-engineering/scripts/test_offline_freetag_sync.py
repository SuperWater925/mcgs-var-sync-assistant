"""Synthetic unit tests for Inovance FreeTag offline codec, XML parsing, and bounded sync."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

SCRIPTS_DIR = Path(__file__).resolve().parent
NATIVE_DIR = SCRIPTS_DIR / 'native'
for p in (str(SCRIPTS_DIR), str(NATIVE_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import mcs_device_freetag as ft
import native_tool
import 对象归档 as obj_arch


def _build_synthetic_wnd_and_obj():
    """Construct a minimal valid WndDevice/1 FreeTag binary and matching System/ObjData."""
    xml_initial = """<?xml version="1.0" encoding="utf-8"?>
<Symbolconfiguration xmlns="http://www.3s-software.com/schemas/Symbolconfiguration.xsd">
  <TypeList>
    <TypeSimple name="T_BOOL" size="1" typeclass="Bool" iecname="BOOL" />
    <TypeSimple name="T_REAL" size="4" typeclass="Real" iecname="REAL" />
  </TypeList>
  <NodeList>
    <Node name="Application">
      <Node name="GVL_Main" access="public">
        <Node name="RunFlag" type="T_BOOL" access="ReadWrite" />
        <Node name="Pressure" type="T_REAL" access="ReadOnly" />
      </Node>
    </Node>
  </NodeList>
</Symbolconfiguration>
"""
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / 'init.xml'
        p.write_text(xml_initial, encoding='utf-8')
        tree, _ = ft.parse_symbolconfiguration_xml(p)

    sys_ch = ft.DeviceChannel(
        plc_tag=ft.MfcString.new('通讯状态'),
        hmi_name=ft.MfcString.new('设备0_通讯状态'),
        reserved_s3=ft.MfcString.new(''),
        reserved_s4=ft.MfcString.new(''),
        obj_id=1, obj_kind=2, bound_flag=-1, enable_flag=1, pad_u8=0, ch_index=0, rw_dir=0, is_array_elem=0,
    )
    ch0 = ft.DeviceChannel(
        plc_tag=ft.MfcString.new('Application.GVL_Main.RunFlag'),
        hmi_name=ft.MfcString.new('设备0_Application_GVL_Main_RunFlag'),
        reserved_s3=ft.MfcString.new(''),
        reserved_s4=ft.MfcString.new(''),
        obj_id=2, obj_kind=1, bound_flag=-1, enable_flag=1, pad_u8=0, ch_index=0, rw_dir=2, is_array_elem=0,
    )
    ch1 = ft.DeviceChannel(
        plc_tag=ft.MfcString.new('Application.GVL_Main.Pressure'),
        hmi_name=ft.MfcString.new('设备0_Application_GVL_Main_Pressure'),
        reserved_s3=ft.MfcString.new(''),
        reserved_s4=ft.MfcString.new(''),
        obj_id=3, obj_kind=2, bound_flag=-1, enable_flag=1, pad_u8=0, ch_index=1, rw_dir=2, is_array_elem=0,
    )
    dummy_z_plain = b'SYNTHETIC_ZLIB_STATE'
    dummy_z_comp = zlib.compress(dummy_z_plain)
    inner = ft.TlvContainer(magic=40000, reserved=0, entries=[
        ft.TlvEntry(entry_id=3, payload=tree.encode()),
        ft.TlvEntry(entry_id=5, payload=dummy_z_comp),
        ft.TlvEntry(entry_id=6, payload=struct.pack('<2I', len(dummy_z_plain), 0)),
        ft.TlvEntry(entry_id=7, payload=struct.pack('<2I', len(dummy_z_comp), 0)),
    ])
    outer = ft.TlvContainer(magic=40000, reserved=0, entries=[
        ft.TlvEntry(entry_id=0xFFFF, payload=inner.encode()),
    ])
    tail = ft.TcpipParentTail(
        proto_u32=1, reserved_pre_u32=0,
        local_ip=ft.MfcString.new('192.0.2.2'),
        remote_ip=ft.MfcString.new('192.0.2.88'),
        local_port=0, remote_port=44818, net_flag=1, reserved_end_u32=0,
    )
    wnd = ft.WndDeviceArchive(
        header_version_u32=4, header_flag_u8=0, header_magic_f64=12345.6,
        doc_version=ft.MfcString.new('MCGS-SET DOCUMENT;VERSION 01.00'),
        parent_count_u16=1, parent_class_schema=0, parent_class_name=b'CDevHalTcpip',
        parent_name=ft.MfcString.new('通用父设备_以太网0'),
        parent_type=ft.MfcString.new('通用父设备_以太网'),
        parent_mid_bytes=struct.pack('<4IH', 1, 0, 4, 0, 0),
        child_count_u16=1, child_class_schema=0, child_class_name=b'CDeviceDllTag',
        dev_name=ft.MfcString.new('设备0'),
        driver_name=ft.MfcString.new('Inovance_EVOs_Ethernet_FreeTag'),
        dev_mid_bytes=struct.pack('<5I', 1, 1, 4, 0, 0),
        ui_path=ft.MfcString.new(r'c:\mcgsstu\program\drivers\用户定制设备\inovance_evos_ethernet_freetag\inovance_evos_ethernet_freetag.ui'),
        poll_interval_ms=100, dev_init_flag=1, dev_pad_u8=0, dev_param_u32=30000,
        system_channel=sys_ch, channels=[ch0, ch1],
        outer_tlv=outer, inner_tlv=inner, type_tree=tree, parent_tail=tail,
    )
    objs = [
        ft.make_device_objdata_record('设备0_通讯状态', 2, 1),
        ft.make_device_objdata_record('设备0_Application_GVL_Main_RunFlag', 1, 2),
        ft.make_device_objdata_record('设备0_Application_GVL_Main_Pressure', 2, 3),
    ]
    ver = struct.pack('<I', 16)
    od_raw = obj_arch.serialize(ver, objs)
    return wnd.encode(), od_raw


class OfflineFreeTagSyncTests(unittest.TestCase):
    def test_roundtrip_and_incremental_sync_with_public_access(self):
        wd_raw, od_raw = _build_synthetic_wnd_and_obj()
        doc = ft.WndDeviceArchive.parse(wd_raw)
        self.assertEqual(doc.encode(), wd_raw)
        self.assertEqual(ft.parse_access_rw('public'), 2)

        xml_updated = """<?xml version="1.0" encoding="utf-8"?>
<Symbolconfiguration xmlns="http://www.3s-software.com/schemas/Symbolconfiguration.xsd">
  <TypeList>
    <TypeSimple name="T_BOOL" size="1" typeclass="Bool" iecname="BOOL" />
    <TypeSimple name="T_REAL" size="4" typeclass="Real" iecname="REAL" />
    <TypeArray name="T_ARR2_REAL" size="8" typeclass="Array" basetype="T_REAL">
      <ArrayDim minrange="1" maxrange="2" />
    </TypeArray>
  </TypeList>
  <NodeList>
    <Node name="Application">
      <Node name="GVL_Main" access="public">
        <Node name="RunFlag" type="T_BOOL" access="ReadWrite" />
        <Node name="Pressure" type="T_REAL" access="ReadOnly" />
      </Node>
      <Node name="GVL_Retain" access="public">
        <Node name="Valve" type="T_ARR2_REAL" access="ReadOnly" />
      </Node>
    </Node>
  </NodeList>
</Symbolconfiguration>
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xml_path = root / 'updated.xml'
            xml_path.write_text(xml_updated, encoding='utf-8')

            plan = ft.plan_freetag_sync(
                wd_raw=wd_raw, od_raw=od_raw, xml_path=xml_path,
                gvls=['GVL_Retain'], xml_mode='auto', bind_mode='native-import', rw_mode='native-rw',
            )
            self.assertTrue(plan['changed'])
            self.assertEqual(plan['effective_xml_mode'], 'incremental')
            self.assertEqual(plan['added_channel_count'], 2)
            self.assertEqual(plan['allocated_object_count'], 2)
            self.assertTrue(all(plan['proofs'].values()))

            wd_after = ft.WndDeviceArchive.parse(plan['new_wd_raw'])
            self.assertEqual(len(wd_after.channels), 4)
            self.assertEqual([c.plc_tag.value for c in wd_after.channels[-2:]],
                             ['Application.GVL_Retain.Valve[1]', 'Application.GVL_Retain.Valve[2]'])
            self.assertTrue(all(c.obj_id == 0 and c.bound_flag == 0 and c.rw_dir == 2 for c in wd_after.channels[-2:]))
            self.assertEqual(wd_after.parent_tail.remote_port, 44818)

            # Verify native_tool.sync_tags_offline emits valid bounded manifest + passes audit
            exp_dir = root / 'export'
            exp_dir.mkdir()
            (exp_dir / 'wd.bin').write_bytes(wd_raw)
            (exp_dir / 'od.bin').write_bytes(od_raw)
            wd_sha = hashlib.sha256(wd_raw).hexdigest()
            od_sha = hashlib.sha256(od_raw).hexdigest()
            (exp_dir / 'index.json').write_text(json.dumps({
                'sha256': 'a' * 64, 'project_family': 'Stu', 'project_version': 'McgsStu 3.5.3',
                'rows': [
                    {'table': 'System', 'row_key': 'ObjData', 'lbContext': {'file': 'od.bin', 'bytes': len(od_raw), 'sha256': od_sha}},
                    {'table': 'WndDevice', 'row_key': '1', 'lbObjects': {'file': 'wd.bin', 'bytes': len(wd_raw), 'sha256': wd_sha}},
                ],
            }), encoding='utf-8')
            (exp_dir / 'fingerprints.json').write_text(json.dumps({
                'sha256': 'a' * 64,
                'fingerprints': {
                    'System': {'ObjData': {'lbContext': f'binary:{len(od_raw)}:{od_sha}'}},
                    'WndDevice': {'1': {'lbObjects': f'binary:{len(wd_raw)}:{wd_sha}'}},
                },
            }), encoding='utf-8')

            exp = native_tool.Export(exp_dir)
            with patch.object(native_tool, '_audit_basic', return_value={'unsupported': []}):
                audit_res = native_tool.audit(exp)
            self.assertTrue(audit_res['supported_archives_roundtrip'])
            self.assertEqual(len(audit_res['freetag_devices_checked']), 1)
            self.assertEqual(audit_res['freetag_devices_checked'][0]['channel_count'], 2)

            patch_out = root / 'patch_out'
            res = native_tool.sync_tags_offline(exp, xml_path, patch_out, gvls=['GVL_Retain'])
            self.assertEqual(res['operation_count'], 2)
            self.assertFalse(res['native_compile_verified'])
            manifest = json.loads((patch_out / 'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(manifest['format'], 'mcgs-native-bounded-update-v1')
            self.assertEqual({op['table']: op['key_column'] for op in manifest['operations']},
                             {'System': 'strName', 'WndDevice': 'iWndDevID'})


if __name__ == '__main__':
    unittest.main()
