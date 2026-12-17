"""Tests for WndDevice inventory and channel CSV export without an editor process."""
from test_factory_data import requires_templates
import copy
import csv
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "assets/pro-3.5-cli/scripts"), str(ROOT / "scripts/native")]

from mcs_window_archive import write_cstring
from mcgs_native_zip import pack
import mcgs_file as project
import native_format as native
import offline_devices as devices


def blank_project(family):
    name = "blank-project-stu.json" if family == "Stu" else "blank-project.json"
    return json.loads((ROOT / "assets/pro-3.5-cli/assets" / name).read_text(encoding="utf-8"))


def stu_serial_archive(project, baud_code):
    window = project["WndDevice"]["rows"][0]
    empty = native.archive(window["lbObjects"])
    archive = (empty[:-2] + struct.pack("<4H", 1, 0xffff, 0, 11) + b"CDevHalComm"
               + write_cstring("演示串口") + write_cstring("通用父设备_串口")
               + struct.pack("<8IH3I", 1, 0, 1, 0, 0, 0, 0, 0, 0, 0, 1, 0)
               + struct.pack("<12I", baud_code, 1, 0, 0, 1, 0, 0, 0, 0, 3, 60, 0)
               + bytes.fromhex("fffeff00ffffffff"))
    window["lbObjects"] = native.wrap(archive)
    return archive


class DeviceInventoryTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows junctions")
    def test_device_output_refuses_windows_junction(self):
        with tempfile.TemporaryDirectory(prefix="mcgs-device-junction-") as workspace:
            root = Path(workspace)
            target = root / "target"
            target.mkdir()
            link = root / "junction"
            env = {**os.environ, "MCGS_TEST_DEVICE_TARGET": str(target), "MCGS_TEST_DEVICE_LINK": str(link)}
            subprocess.run(
                ["pwsh", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                 "New-Item -ItemType Junction -Path $env:MCGS_TEST_DEVICE_LINK -Target $env:MCGS_TEST_DEVICE_TARGET"],
                env=env, check=True, capture_output=True, timeout=20,
            )
            with self.assertRaisesRegex(ValueError, "Linked device output"):
                with devices.new_device_output(link / "new" / "channels.csv", ".csv"):
                    self.fail("Linked output must be rejected before yielding")
            self.assertFalse((target / "new").exists())

    @requires_templates('Stu', 'Pro')
    def test_factory_empty_windows(self):
        for family in ("Pro", "Stu"):
            with self.subTest(family=family):
                report = devices.inspect_devices(blank_project(family), family)
                window, = report["windows"]
                self.assertEqual(window["status"], "empty")
                self.assertEqual(window["devices"], [])
                self.assertTrue(report["complete"])

    @requires_templates('Pro')
    def test_whole_table_digest_orders_full_rows_and_keeps_multiplicity(self):
        data = blank_project("Pro")
        table = data["WndDevice"]
        second = {**table["rows"][0], "iWndDevID": 2, "strWndDevName": "另一个设备窗口"}
        table["rows"].append(second)
        digest = devices.wnd_device_table_sha256(table)
        table["rows"].reverse()
        table["indexes"].reverse()
        self.assertEqual(devices.inspect_devices(data, "Pro")["wnd_device_table_sha256"], digest)
        second["strWndDevComment"] = "摘要包含界面备注"
        self.assertNotEqual(devices.wnd_device_table_sha256(table), digest)
        second["strWndDevComment"] = None
        self.assertEqual(devices.wnd_device_table_sha256(table), digest)
        table["rows"].append(copy.deepcopy(second))
        self.assertNotEqual(devices.wnd_device_table_sha256(table), digest)
        table["rows"].pop()
        table["fields"].reverse()
        self.assertNotEqual(devices.wnd_device_table_sha256(table), digest)

    @requires_templates('Pro')
    def test_pro_simulator_reports_archived_path_only_for_identified_archive(self):
        data = blank_project("Pro")
        window = data["WndDevice"]["rows"][0]
        empty = native.archive(window["lbObjects"])
        path = r"D:\Example\Drivers\monidevdrv.ui"
        prefix = (empty[:-2] + struct.pack("<4H", 1, 0xffff, 0, 7) + b"CDevDll"
                  + write_cstring("设备1") + write_cstring("模拟设备"))
        archive = prefix.ljust(386, b"\0") + write_cstring(path)
        archive = archive.ljust(1246, b"\0")
        window["lbObjects"] = native.wrap(archive)
        self.assertEqual(devices.inspect_devices(data, "Pro")["windows"][0]["status"], "unsupported")
        with patch.object(devices, "PRO_SIMULATOR_SHA256", {hashlib.sha256(archive).hexdigest()}):
            report = devices.inspect_devices(data, "Pro")
        device, = report["windows"][0]["devices"]
        self.assertEqual(device["driver_path"], path)
        self.assertIsNone(device["channel_count"])
        self.assertFalse(report["complete"])

    @requires_templates('Stu')
    def test_single_stu_serial_parent_and_digest(self):
        for code, rate in ((6, 9600), (8, 19200)):
            with self.subTest(baud=rate):
                data = blank_project("Stu")
                archive = stu_serial_archive(data, code)
                before = copy.deepcopy(data)
                window, = devices.inspect_devices(data, "Stu")["windows"]
                parent, = window["devices"]
                self.assertEqual(window["status"], "recognized")
                self.assertEqual(window["blob_sha256"], hashlib.sha256(archive).hexdigest())
                self.assertEqual(window["archive_sha256"], window["blob_sha256"])
                self.assertEqual(parent["path"], ["演示串口"])
                self.assertEqual(parent["driver_key"], "通用父设备_串口")
                self.assertEqual(parent["channel_count"], 0)
                self.assertEqual(parent["properties"]["baud_rate"], rate)
                self.assertEqual(data, before)

    @requires_templates('Pro')
    def test_pro_oem_empty_serial_parent_requires_complete_record(self):
        data = blank_project("Pro")
        row, = data["WndDevice"]["rows"]
        empty = native.archive(row["lbObjects"])
        archive = (empty[:-2] + struct.pack("<4H", 1, 0xffff, 0, 11) + b"CDevHalComm"
                   + write_cstring("通用串口父设备0") + write_cstring("通用串口父设备")
                   + struct.pack("<8IH5I", 1, 0, 1, 0, 0, 0, 0, 0x02000000, 0, 0, 2, 0, 6, 1)
                   + struct.pack("<10I", 0, 0, 1, 0, 0, 0, 0, 3, 60, 0) + bytes.fromhex("fffeff00ffffffff"))
        row["lbObjects"] = native.wrap(archive)
        window, = devices.inspect_devices(data, "Pro")["windows"]
        parent, = window["devices"]
        self.assertEqual(window["status"], "recognized")
        self.assertEqual(parent["path"], ["通用串口父设备0"])
        self.assertEqual(parent["driver_key"], "通用串口父设备")
        self.assertEqual(parent["children"], [])
        self.assertEqual(parent["channel_count"], 0)
        self.assertEqual(parent["properties"], {"baud_rate": 9600})
        row["lbObjects"] = native.wrap(archive + b"\0")
        self.assertEqual(devices.inspect_devices(data, "Pro")["windows"][0]["status"], "unsupported")

    @requires_templates('Pro')
    def test_pro_serial_add_and_baud_use_one_exact_device_transition(self):
        data = blank_project("Pro")
        table = data["WndDevice"]
        baseline = copy.deepcopy(data)
        operation = {"wnd_device_table_sha256": devices.wnd_device_table_sha256(table), "window_id": 1,
                     "operation": "add-default", "device_path": ["通用串口父设备0"]}
        version = "McgsPro 3.5.2.12210"
        added = devices.stage_pro_serial_parent(data, operation, "Pro", version)
        self.assertEqual({key for key in data if data[key] != baseline[key]}, {"WndDevice"})
        original = copy.deepcopy(data)
        operation["wnd_device_table_sha256"] = added["after_table_sha256"]
        with self.assertRaisesRegex(ValueError, "empty device archive"):
            devices.stage_pro_serial_parent(data, operation, "Pro", version)
        self.assertEqual(data, original)
        operation.update(operation="set-baud", before=9600, after=19200)
        changed = devices.stage_pro_serial_parent(data, operation, "Pro", version)
        old, new = (native.archive(item["WndDevice"]["rows"][0]["lbObjects"]) for item in (original, data))
        self.assertEqual([(i, a, b) for i, (a, b) in enumerate(zip(old, new, strict=True)) if a != b], [(182, 6, 8)])
        operation.update(wnd_device_table_sha256=changed["after_table_sha256"], before=19200, after=9600)
        devices.stage_pro_serial_parent(data, operation, "Pro", version)
        self.assertEqual(data, original)

    @requires_templates('Stu')
    def test_serial_baud_change_roundtrips_plain_and_native_compressed_archives(self):
        cases = {"plain": lambda archive: archive, "wrapped": pack}
        for format_name, wrap in cases.items():
            with self.subTest(format=format_name):
                data = blank_project("Stu")
                source = stu_serial_archive(data, 6)
                table = data["WndDevice"]
                row, = table["rows"]
                row["lbObjects"] = native.wrap(wrap(source))
                original = copy.deepcopy(data)
                spec = {"wnd_device_table_sha256": devices.wnd_device_table_sha256(table), "window_id": 1,
                        "device_path": ["演示串口"], "before": 9600, "after": 19200}
                result = devices.stage_stu_serial_baud_rate(data, spec, "Stu")
                changed = native.archive(row["lbObjects"])
                differences = [(before, after) for before, after in zip(source, changed, strict=True) if before != after]
                self.assertEqual(differences, [(6, 8)])
                self.assertEqual({name for name in data if data[name] != original[name]}, {"WndDevice"})
                self.assertEqual({key for key in row if row[key] != original["WndDevice"]["rows"][0][key]}, {"lbObjects"})
                self.assertEqual(row["lbObjects"], native.wrap(wrap(changed)))
                reverse = {**spec, "wnd_device_table_sha256": result["after_table_sha256"], "before": 19200, "after": 9600}
                devices.stage_stu_serial_baud_rate(data, reverse, "Stu")
                self.assertEqual(data, original)

    @requires_templates('Stu')
    def test_serial_action_rejects_stale_table_identity_rates_and_pro(self):
        data = blank_project("Stu")
        stu_serial_archive(data, 6)
        original = copy.deepcopy(data)
        spec = {"wnd_device_table_sha256": devices.wnd_device_table_sha256(data["WndDevice"]),
                "window_id": 1, "device_path": ["演示串口"], "before": 9600, "after": 19200}
        for change in ({"wnd_device_table_sha256": "0" * 64}, {"window_id": 2}, {"device_path": ["其他设备"]},
                       {"before": 19200, "after": 9600}, {"after": 115200}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                devices.stage_stu_serial_baud_rate(data, {**spec, **change}, "Stu")
            self.assertEqual(data, original)
        with self.assertRaisesRegex(ValueError, "Stu project"):
            devices.stage_stu_serial_baud_rate(data, spec, "Pro")
        self.assertEqual(data, original)

    def test_device_output_reserves_new_directory_and_clears_failed_candidate(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = directory / "source.mcs"
            spec = {"source_sha256": "0" * 64, "stu_serial_baud_rate": {}}
            with self.assertRaises(FileExistsError):
                project.write_project(directory / "sibling.mcs", spec, source)
            target = directory / "output" / "edited.mcs"

            def fail(candidate, *_):
                candidate.write_bytes(b"incomplete")
                raise ValueError("readback failed")

            with patch.object(project, "_build_candidate", fail), self.assertRaisesRegex(ValueError, "readback failed"):
                project.write_project(target, spec, source)
            self.assertFalse(target.parent.exists())
            with self.assertRaises(FileExistsError):
                with devices.new_device_output(directory / "channels.csv", ".csv"):
                    self.fail("Existing output directory was accepted")
            self.assertFalse((directory / "channels.csv").exists())

    @requires_templates('Stu')
    def test_unproven_layout_and_missing_table_are_not_empty_windows(self):
        data = blank_project("Stu")
        archive = stu_serial_archive(data, 7)
        report = devices.inspect_devices(data, "Stu")
        self.assertFalse(report["complete"])
        window, = report["windows"]
        self.assertEqual(window["status"], "unsupported")
        self.assertEqual(window["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(report["unsupported_windows"][0]["window_id"], window["window_id"])
        self.assertFalse(devices.inspect_devices({}, "Pro")["table_present"])

    @requires_templates('Stu')
    def test_recognized_parent_keeps_opaque_child_channels_separate(self):
        data = blank_project("Stu")
        row = data["WndDevice"]["rows"][0]
        empty = native.archive(row["lbObjects"])
        archive = (empty[:-2] + struct.pack("<4H", 1, 0xffff, 0, 12) + b"CDevHalTcpip"
                   + write_cstring("演示以太网") + write_cstring("通用父设备_以太网")
                   + struct.pack("<4IH4H", 1, 0, 4, 0, 0, 1, 0xffff, 0, 13) + b"CDeviceDllTag"
                   + write_cstring("设备0") + write_cstring("Inovance_EVOs_Ethernet_FreeTag")
                   + struct.pack("<5I", 1, 1, 4, 0, 0) + bytes(242999)
                   + write_cstring("127.0.0.1") + write_cstring("127.0.0.2") + struct.pack("<4I", 0, 44819, 1, 0))
        wrapped = pack(archive)
        row["lbObjects"] = native.wrap(wrapped)
        report = devices.inspect_devices(data, "Stu")
        window, = report["windows"]
        parent, = window["devices"]
        child, = parent["children"]
        self.assertEqual(window["status"], "partial")
        self.assertEqual(window["blob_sha256"], hashlib.sha256(wrapped).hexdigest())
        self.assertEqual(window["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(parent["properties"]["remote_port"], 44819)
        self.assertEqual(child["path"], ["演示以太网", "设备0"])
        self.assertIsNone(child["channel_count"])
        self.assertEqual(report["unsupported_channels"][0]["device_path"], child["path"])
        self.assertFalse(report["complete"])

    def test_csv_quotes_text_escapes_formulas_and_never_overwrites(self):
        report = {"complete": False, "windows": [{"window_id": 1, "devices": [{
            "path": ["通用串口", '设备, "A"'], "parent_path": ["通用串口"], "children": [],
            "driver_key": "演示", "driver_path": None, "channels_status": "recognized", "channels": [{
                "channel_index": 0, "variable_name": " =test", "address": "D0,word", "data_type": "number",
            }],
        }, {"children": [], "channels_status": "unsupported", "channels": []}]}]}
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "channels.csv"
            result = devices.export_device_channels(report, path)
            self.assertEqual(result["channel_rows"], 1)
            self.assertFalse(result["complete"])
            data = path.read_bytes()
            self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
            with path.open(encoding="utf-8-sig", newline="") as stream:
                row, = csv.DictReader(stream)
            self.assertEqual(row["variable_name"], "' =test")
            self.assertEqual(row["address"], "D0,word")
            self.assertEqual(json.loads(row["device_path"]), ["通用串口", '设备, "A"'])
            with self.assertRaises(FileExistsError):
                devices.export_device_channels(report, path)
            self.assertEqual(path.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
