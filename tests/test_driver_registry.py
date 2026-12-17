"""§6.3 driver discovery, persistence and execution-time interlocks."""
from __future__ import annotations

from contextlib import closing, redirect_stdout
from dataclasses import replace
from hashlib import file_digest
from http.client import HTTPConnection
import io
import itertools
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
import zlib

from engine import cli
from engine.adapters.hmi import driver_registry as drivers
from engine.adapters.hmi.mcgs_pro import ProBindingConfig
from engine.adapters.hmi.readonly_inventory import read_inventory
from engine.core.hmi_reference_scanner import _Jet
from engine.core.orchestrator import Orchestrator
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig, HMI_MODES, HMI_PLATFORMS, PLC_PLATFORMS
from engine.server import EngineServer
from tests.external_samples import bridge_root, native_enabled, sample


R8 = sample("R8_PROJECT")
FREE = sample("FREETAG_PROJECT")
PRO = sample("PRO_PROJECT")
NATIVE = bridge_root() / "scripts/native"
S7_UI = "Siemens_S7plus_1200_1500_Tag.ui"
FT_UI = "Inovance_EVOs_Ethernet_FreeTag.ui"
DECISION = {"compatible", "severity", "recommended_driver", "resolved_driver", "real_write_supported", "reason"}
DRIVER = {"driver_id", "display_name", "ui_patterns", "addressing_mode", "supported_hmi_platforms",
          "compatible_plc_platforms", "real_write_hmi_platforms", "real_write_supported",
          "supports_s7plus_direction_policy", "notes"}
DEVICE = {"window", "full_path", "device_row", "device_name", "driver_id", "driver_display_name", "ui_module", "ui_path",
          "addressing_mode", "channel_count", "real_write_supported", "compatible",
          "compatibility_severity", "compatibility_reason"}


def digest(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def r8_dual_fixture(folder):
    """Use a supplied dual-device sample or add a Smart200 to a disposable copy.

    ACE re-saves the WndDevice long value on a disposable copy, exercising
    the same deleted slots as editing a device in an existing Jet project.
    """
    if not (native_enabled() and R8.is_file()):
        raise unittest.SkipTest("需要启用实物验证并配置 PLCMCGSSYNC_TEST_R8_PROJECT")
    devices = drivers.inspect_hmi_devices(R8, plc_platform="tia_portal")["devices"]
    if len(devices) == 2:
        return R8
    if len(devices) != 1 or devices[0]["driver_id"] != "siemens_s7plus":
        raise ValueError("Expected one S7Plus device or a dual-device fixture")
    project = folder / "dual.MCS"
    with R8.open("rb") as source, project.open("xb") as target:
        shutil.copyfileobj(source, target)
    jet = _Jet(project.read_bytes())
    table, = (t["Id"] for t in jet.records(2) if t["Name"] == "WndDevice")
    row, = jet.records(table)
    blob = row["lbObjects"]
    raw = zlib.decompress(blob[16:])

    def string(text):
        return b"\xff\xfe\xff" + bytes([len(text)]) + text.encode("utf-16le")

    def node(kind, name, driver):
        return struct.pack("<HHH", 0xffff, 0, len(kind)) + kind + string(name) + string(driver)

    def channel(name):
        return string(name) + string("") * 3 + struct.pack("<4IB", 0, 2, 0, 1, 0)

    header = struct.pack("<IBd", 4, 0, 12345.6) + string("MCGS-SET DOCUMENT;VERSION 01.00")
    if not raw.startswith(header + b"\x01\x00") or row["iWndDevID"] != 1:
        raise ValueError("R8 single-device fixture changed")
    peer = (node(b"CDevHalTcpip", "父设备", "TCPIP") + bytes(18) + b"\x01\x00"
            + node(b"CDeviceDllPlc", "设备1", "Smart200") + bytes(20)
            + string(r"Drivers\Smart200_EX.ui") + bytes(13) + channel("通讯状态")
            + struct.pack("<I", 8) + b"".join(channel(f"VW{2*i}") for i in range(8))
            + bytes(4 + 6) + string("") * 2 + bytes(16))
    dual = header + b"\x02\x00" + raw[len(header) + 2:] + peer
    (folder / "dual.bin").write_bytes(b"MCGSZIPE" + struct.pack("<II", len(dual), len(dual))
                                      + zlib.compress(dual, 1))
    command = r"""
    $ErrorActionPreference = 'Stop'
    . $env:FIXTURE_ACE_RUNTIME
    $db = Open-McgsAceConnection (Join-Path $PWD 'dual.MCS') 'ReadWrite'
    try {
        $cmd = $db.CreateCommand()
        $cmd.CommandText = 'UPDATE [WndDevice] SET [lbObjects]=? WHERE [iWndDevID]=1'
        $param = $cmd.Parameters.Add('blob', [Data.OleDb.OleDbType]::LongVarBinary)
        $param.Value = [IO.File]::ReadAllBytes((Join-Path $PWD 'dual.bin'))
        if ($cmd.ExecuteNonQuery() -ne 1) { throw 'Expected one WndDevice row' }
    } finally { $db.Dispose() }
    """
    subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", command], check=True,
                   cwd=folder, env=dict(os.environ, FIXTURE_ACE_RUNTIME=str(NATIVE.parent / "ace-runtime.ps1")),
                   timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return project


class DriverMatrix(unittest.TestCase):
    def test_f3_t_physical_window_pin_is_required_after_logical_selection(self):
        options = dict(device_row="2", logical_device_row="2", full_path=["Bus-B", "PLC"])
        live = BindingConfig(hmi_mode="online_stu", hmi_device="PLC", hmi_options=options)
        with self.assertRaisesRegex(ValueError, "物理窗口"):
            drivers.stu_disk_binding(live)
        live = replace(live, hmi_options=dict(options, window_key="0"))
        disk = drivers.stu_disk_binding(live)
        self.assertEqual(disk.hmi_options, dict(options, window_key="0", device_row="0"))
        self.assertEqual(drivers.stu_disk_binding(disk), disk)
        self.assertEqual(live.hmi_options["device_row"], "2")

    def test_classification_uses_leaf_and_not_vendor_folder(self):
        examples = {
            "siemens_s7plus": [S7_UI, "S7Plus", "Family_S7+.Tag.9.ui", "Family_S7-Plus.V2.ui", "Siemens_S7Plus_backup.ui", "西门子_S7plus_1500_1200_以太网_自由标签"],
            "inovance_freetag": [FT_UI, "Inovance_EVOs_Ethernet_FreeTag"],
            "siemens_s7_tcp": ["siemens_1200_ex.ui", "Siemens_S7-1200_TCP.ui", "Siemens_S7_TCP.ui"],
            "siemens_smart200": ["Smart200_Ex.ui", "S7-200.ui", "S7_200PPI.ui", "S7200CP243_1_Ex.ui"],
            "modbus_tcp": ["ModbusTCP_Str.ui", "Modbus_TCP.ui"],
            "mitsubishi_mc": ["mitsubishi_mc_4c_f5.ui", "三菱_MC.ui", "fx5u_ethernet_tag.ui"],
            "xinje_plc": ["XinJe_XD_ModbusRTUEx.ui", "信捷_XL.ui"],
            "codesys_opcua": ["CodesysTag.ui", "OpcuaClient.ui", "OPC_UA.ui"],
            "unknown": ["", "CDevDll", "Unrelated.ui", S7_UI + ".bak", "Family_S7+.Tag.9.ui.bak"],
        }
        for key, modules in examples.items():
            for module in modules:
                with self.subTest(module=module):
                    self.assertEqual(drivers.classify_ui_driver(module).driver_id, key)
                    if module:
                        path = "drivers\\ModbusTCP\\Siemens_S7Plus\\" + module.swapcase()
                        self.assertEqual(drivers.classify_ui_driver(path).driver_id, key)

    def test_exact_driver_schema_and_target_capabilities(self):
        catalog = drivers.driver_catalog()
        self.assertIsNone(catalog["compatibility"])
        self.assertIn("modbus_serial", {d["driver_id"] for d in catalog["drivers"]})
        for d in catalog["drivers"]:
            self.assertEqual(set(d), DRIVER)
            self.assertIn(d["addressing_mode"], ("symbolic", "absolute", "hybrid"))
            self.assertEqual(d["supports_s7plus_direction_policy"], d["driver_id"] == "siemens_s7plus")
            self.assertEqual(d["real_write_supported"], bool(d["real_write_hmi_platforms"]))
        for hmi in HMI_PLATFORMS:
            entries = drivers.driver_catalog(hmi_platform=hmi)["drivers"]
            ids = {r["driver_id"] for r in entries if r["real_write_supported"]}
            self.assertEqual(ids, {"siemens_s7plus", "inovance_freetag"} if hmi == "mcgs_stu"
                             else {"siemens_s7plus"})

    def test_all_combinations_can_be_loaded_before_execution_checks(self):
        choices = {"tia_portal": ("siemens_s7plus",), "inovance_ifa": ("inovance_freetag",),
                   "codesys_plcopen": ("codesys_opcua",),
                   "tabular_plc": ("siemens_s7_tcp", "siemens_smart200", "modbus_tcp", "modbus_serial",
                                   "mitsubishi_mc", "xinje_plc")}
        ids = ["auto", "unknown", *itertools.chain.from_iterable(choices.values())]
        checked = 0
        for plc, hmi, requested, mode in itertools.product(PLC_PLATFORMS, HMI_PLATFORMS, ids, HMI_MODES):
            with self.subTest(plc=plc, hmi=hmi, driver=requested, mode=mode):
                resolved = choices[plc][0] if requested == "auto" else requested
                pro = hmi == "mcgs_pro"
                native = resolved == "siemens_s7plus" or not pro and resolved == "inovance_freetag"
                supported = ("offline_mcp", "online_pro") if pro else ("offline_mcs", "online_stu")
                valid = mode == "auto" or mode in supported
                native = native and resolved in choices[plc]
                result = drivers.evaluate_driver_compatibility(plc, hmi, requested, mode)
                self.assertEqual(set(result), DECISION)
                self.assertEqual(result["recommended_driver"], choices[plc][0])
                self.assertEqual(result["resolved_driver"], resolved)
                self.assertIs(result["compatible"], valid)
                self.assertIs(result["real_write_supported"], valid and native)
                self.assertEqual(result["severity"], "error" if not valid else "ok" if native else "warning")
                self.assertTrue(result["reason"])
                if valid and not native:
                    self.assertIn("只读比对", result["reason"])
                kw = dict(plc_platform=plc, hmi_platform=hmi, hmi_driver=requested, hmi_mode=mode)
                self.assertEqual(BindingConfig(**kw).hmi_driver, requested)
                checked += 1
        self.assertEqual(checked, len(PLC_PLATFORMS) * len(HMI_PLATFORMS) * len(ids) * len(HMI_MODES))
        self.assertEqual(ProBindingConfig().hmi_driver, "auto")
        cross = ProBindingConfig(hmi_driver="inovance_freetag", plc_platform="inovance_ifa")
        self.assertFalse(drivers.evaluate_driver_compatibility(
            cross.plc_platform, cross.hmi_platform, cross.hmi_driver)["real_write_supported"])

    def test_fuzzy_or_forged_module_name_never_authorizes_native_write(self):
        binding = BindingConfig(hmi_mode="offline_mcs")
        self.assertEqual(drivers.verify_ui_driver(binding, S7_UI).driver_id, "siemens_s7plus")
        self.assertEqual(drivers.verify_ui_driver(binding, "S7Plus.v2.5.ui").driver_id, "siemens_s7plus")
        for name in ("S7Plus", "Smart200_Ex.ui", FT_UI, "", "unknown.ui", S7_UI + ".old"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "驱动"):
                drivers.verify_ui_driver(binding, name)


class DriverTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dbpath = self.root / "test.sqlite"
        self.server = EngineServer(self.dbpath, port=0)
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)
        self.engine = self.server.engine
        self.local = Orchestrator(self.engine.db)
        self.addCleanup(self.local.close)
        self.project = self.root / "test.MCS"
        self.binding = BindingConfig(name="试验", hmi_project_path=str(self.project),
                                     plc_project_path=str(self.root / "test.ap21"))

    def request(self, route, body=None, status=200):
        conn = HTTPConnection(*self.server.server_address, timeout=12)
        try:
            conn.request("GET" if body is None else "POST", "/api/" + route,
                         json.dumps(body).encode() if body is not None else None,
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, status, result)
            self.assertIs(result["ok"], status == 200)
            if status != 200:
                self.assertTrue(result["error"])
            return result
        finally:
            conn.close()

    def run_cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main([*map(str, args), "--db", str(self.dbpath)])
        self.assertEqual(code, 0, output.getvalue())
        return json.loads(output.getvalue())

    def test_saved_directory_is_explicitly_a_snapshot_not_live_write_evidence(self):
        from datetime import datetime, timezone
        target = self.root / "panel.MCP"
        target.write_bytes(b"saved")
        target.with_suffix(".ldb").write_bytes(b"busy")
        snapshot = dict(family="Pro", rows=[dict(name="saved", ui_path=S7_UI, window="1", count=2)])
        start = datetime.now(timezone.utc)
        with patch.object(drivers, "_read_copy", return_value=(target, "mcgs_pro", "a" * 64, snapshot)), \
                patch.object(drivers, "_pro_device_report") as live:
            report = drivers.inspect_hmi_devices(target)
            live.assert_not_called()
        self.assertEqual(report["catalog_source"], "saved_snapshot")
        self.assertTrue(report["catalog_only"] and report["fingerprint_verified"])
        self.assertGreaterEqual(datetime.fromisoformat(report["snapshot_at"]), start)
        self.assertEqual(report["devices"][0]["device_name"], "saved")
        binding = ProBindingConfig(hmi_mode="online_pro", hmi_project_path=str(target), hmi_device="saved",
                                   hmi_options=dict(scope_config="scope"))
        with patch.object(drivers, "_pro_device_report", return_value=(dict(report, project_sha256=None), {})):
            with self.assertRaisesRegex(ValueError, "指纹"):
                drivers.verify_project_driver(binding)

    def test_locked_mcp_prefers_fast_copy_and_does_not_mask_corruption(self):
        target = self.root / "panel.MCP"
        target.write_bytes(b"sample")
        target.with_suffix(".ldb").write_bytes(b"lock")
        with (patch.object(drivers, "_inspect", return_value=({"device_count": 3}, {})) as inspect,
              patch.object(drivers, "_pro_device_report") as live):
            self.assertEqual(drivers.inspect_hmi_devices(target)["device_count"], 3)
            for error in (ValueError("damaged"), PermissionError("unrelated")):
                inspect.side_effect = error
                with self.assertRaises(type(error)):
                    drivers.inspect_hmi_devices(target)
            live.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows 文件共享")
    def test_real_exclusive_copy_lock_confirmed_before_online_fallback(self):
        import ctypes as ct
        from ctypes import wintypes as wt

        target = self.root / "exclusive.MCP"
        target.write_bytes(b"synthetic")
        api = ct.WinDLL("kernel32", use_last_error=True)
        api.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
        api.CreateFileW.restype = wt.HANDLE
        api.CloseHandle.argtypes = [wt.HANDLE]
        handle = api.CreateFileW(str(target), 0x40000000, 0, None, 3, 0x80, None)
        self.assertNotEqual(handle, wt.HANDLE(-1).value)
        try:
            with patch.object(drivers, "_pro_device_report", return_value=({"device_count": 2}, {})) as live:
                self.assertEqual(drivers.inspect_hmi_devices(target)["device_count"], 2)
                live.assert_called_once()
        finally:
            api.CloseHandle(handle)
        with (patch.object(drivers, "_inspect", side_effect=PermissionError(13, "ACL", str(target))),
              patch.object(drivers, "_pro_device_report") as live):
            with self.assertRaises(PermissionError):
                drivers.inspect_hmi_devices(target)
            live.assert_not_called()

    def test_locked_mcp_http_reads_live_device_tree_before_a_device_is_selected(self):
        from engine.adapters.hmi import auto_route, mcgs_pro_bridge as pro
        from hashlib import sha256

        target = self.root / "panel.MCP"
        target.write_bytes(b"sample")
        lock = target.with_suffix(".ldb")
        lock.write_bytes(b"existing lock")
        scope = self.root / "p.scope.json"
        scope.write_bytes(b"{}")
        pin = sha256(scope.read_bytes()).hexdigest()
        receipt = dict(family="pro", status="connected", scope_config=str(scope), scope_sha256=pin,
                       target=dict(pid=51, creation_filetime=921, editor=str(self.root / "McgsSetPro.exe")))
        editor = dict(process_id=51, creation_filetime=921, native_thread_id=10, engine_sha256="1"*64,
                      editor_image_sha256="2"*64, bridge_bootstrap_scope_sha256="3"*64)
        digest = sha256(target.read_bytes()).hexdigest()
        host = dict(native_name="TCP", path=["TCP"], owned_child_completes=["child"],
                    native_fields=dict(name="TCP", uid="Host.ui", records=[]))
        leaf = dict(native_name="控制器", path=["TCP", "控制器"], owned_child_completes=[],
                    native_fields=dict(name="控制器", uid=S7_UI, records=[{}, {}]))
        tree = dict(ok=True, module_id=1, write_attempted=False, node_count=2, devices=[host, leaf])
        for bad in (dict(write_attempted=True), dict(node_count=1), dict(module_id=2)):
            with self.assertRaises(ValueError):
                pro._device_rows(dict(tree, **bad))

        def worker(folder, request):
            isolated = request["catalog_only"]
            self.assertEqual(request, dict(op="device-catalog", project=str(target), scope=str(scope), pin=pin,
                                          catalog_only=isolated))
            fingerprint = None if isolated else digest
            return dict(ok=True, project=str(target), scope_sha256=pin, editor=editor, rows=pro._device_rows(tree),
                        project_sha256_before=fingerprint, project_sha256_after=fingerprint,
                        catalog_only=isolated, write_attempted=False)

        locked = PermissionError(13, "locked", str(target))
        locked.winerror = 32
        with (patch.object(auto_route, "_pro_processes", return_value={51: 921}),
              patch.object(auto_route, "_ps", return_value=receipt) as prepare,
              patch.object(pro, "_worker", side_effect=worker),
              patch.object(pro.tempfile, "tempdir", str(self.root)),
              patch.object(drivers, "_read_copy", side_effect=locked)):
            original_open = Path.open
            def deny_source(path, *args, **kwargs):
                if path == target:
                    raise locked
                return original_open(path, *args, **kwargs)
            with patch.object(Path, "open", deny_source):
                report = self.request("hmi/inspect-devices", dict(hmi_project_path=str(target), plc_platform="tia_portal"))
                self.assertEqual(report["catalog_source"], "online_read_only")
                self.assertFalse(report["fingerprint_verified"])
                self.assertTrue(report["catalog_only"])
                from datetime import datetime
                self.assertIsNotNone(datetime.fromisoformat(report["snapshot_at"]).tzinfo)
                locked_binding = ProBindingConfig(hmi_mode="online_pro", hmi_project_path=str(target),
                                                   hmi_options=dict(scope_config=str(scope), scope_sha256=pin))
                with self.assertRaises(PermissionError):
                    pro.ProBridge.from_binding(locked_binding)
                with self.assertRaisesRegex(ValueError, "仅支持只读"):
                    pro.ProBridge.from_binding(locked_binding, catalog_only=True).catalog()
            binding = ProBindingConfig(hmi_mode="online_pro", hmi_project_path=str(target), hmi_device="控制器",
                                       hmi_options=dict(scope_config=str(scope), scope_sha256=pin))
            self.assertEqual(drivers.verify_project_driver(binding, expected_sha256=digest).hmi_options["device_row"], "1")
            with self.assertRaisesRegex(ValueError, "设备名称"):
                drivers.verify_project_driver(replace(binding, hmi_device="其他设备"))
            prepare.assert_called_once_with(self.engine.root.resolve() / "connections", "turnkey", "prepare-online",
                                            "--family", "pro", "--pid", "51", "--no-download")
        self.assertEqual((report["device_count"], report["project_sha256"], report["project_family"]), (1, None, "Pro"))
        row, = report["devices"]
        self.assertEqual((row["device_row"], row["device_name"], row["channel_count"], row["driver_id"]),
                         ("1", "控制器", 2, "siemens_s7plus"))
        self.assertEqual(lock.read_bytes(), b"existing lock")
        self.assertNotIn("scope", json.dumps(report))

    def test_migration_preserves_v1_ledger_through_reopen(self):
        path = self.root / "legacy.sqlite"
        b = replace(self.binding, binding_id="legacy")
        with closing(RegistryDB(path)) as db:
            saved = db.save_binding(b)
            db.begin_run(saved, "prior", "manual")
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("ALTER TABLE project_bindings DROP COLUMN hmi_driver")
            conn.commit()
        for expected in ("auto", "siemens_s7plus"):
            with closing(RegistryDB(path)) as db:
                old = db.get_binding("legacy")
                self.assertEqual(old.hmi_driver, expected)
                self.assertEqual(old.created_at, saved.created_at)
                if expected == "auto":
                    self.assertEqual(db.current_run_id("legacy"), "prior")
                    db.save_binding(replace(old, hmi_driver="siemens_s7plus"))
                self.assertEqual(db.get_run("legacy", "prior")["trigger"], "manual")
        with closing(sqlite3.connect(path)) as conn:
            col, = [v for v in conn.execute("PRAGMA table_info(project_bindings)") if v[1] == "hmi_driver"]
            self.assertEqual(col[2:5], ("TEXT", 1, "'auto'"))

    def test_cross_protocol_is_persisted_with_read_only_capability(self):
        b = self.local.save_binding(self.binding)
        mutated = replace(b)
        mutated.hmi_driver = "inovance_freetag"
        saved = self.local.save_binding(mutated)
        self.assertEqual(self.engine.db.get_binding(b.binding_id), saved)
        self.assertFalse(self.request("bindings", mutated.to_dict())["binding"]["real_write_supported"])
        self.assertEqual(self.request("bindings")["bindings"][0]["hmi_driver"], mutated.hmi_driver)
        for row in ("1.0", -1, True, [1]):
            with self.subTest(row=row), self.assertRaises(ValueError):
                self.local.save_binding(replace(b, hmi_options={"device_row": row}))

    def test_http_catalog_read_only_warning_and_row_roundtrip(self):
        self.assertIsNone(self.request("drivers")["compatibility"])
        query = "drivers?plc_platform=tabular_plc&hmi_platform=mcgs_stu&hmi_driver=modbus_tcp"
        self.assertEqual(self.request(query)["compatibility"]["severity"], "warning")
        for mode in ("auto", "simulation", "offline_mcs", "online_stu"):
            result = self.request(query + "&hmi_mode=" + mode)["compatibility"]
            self.assertTrue(result["compatible"])
            self.assertFalse(result["real_write_supported"])
            self.assertIn("只读比对", result["reason"])
        self.assertFalse(self.request(query + "&plc_platform=tia_portal")["compatibility"]["real_write_supported"])
        self.assertIn("drivers", self.request("drivers?extra=other"))
        b = replace(self.binding, plc_platform="tabular_plc", hmi_driver="siemens_smart200",
                    hmi_device="设备1", hmi_options={"device_row": "2"})
        self.assertEqual(self.request("bindings", b.to_dict())["binding"]["hmi_driver"], b.hmi_driver)
        public, = self.request("bindings")["bindings"]
        self.assertEqual((public["hmi_driver"], public["hmi_options"]), (b.hmi_driver, {"device_row": "2"}))
        explicit = self.request("bindings", dict(b.to_dict(), hmi_mode="offline_mcs"))["binding"]
        self.assertEqual(explicit["hmi_mode"], "offline_mcs")
        self.request("bindings", dict(b.to_dict(), hmi_mode="offline_mcp"), 400)
        body = self.binding.to_dict()
        del body["hmi_driver"]
        self.assertEqual(self.request("bindings", body)["binding"]["hmi_driver"], "auto")

    def test_cli_drivers_and_binding_add(self):
        decision = self.run_cli("drivers", "--plc-platform", "tia_portal", "--hmi-platform", "mcgs_stu",
                                "--hmi-mode", "online_stu")["compatibility"]
        self.assertEqual(decision["resolved_driver"], "siemens_s7plus")
        args = ["binding-add", "--name", "CLI", "--plc-project", "PLC.ap21", "--hmi-project", self.project]
        new = self.run_cli(*args, "--hmi-driver", "siemens_s7plus")["binding"]
        self.assertEqual(self.engine.db.get_binding(new["binding_id"]).hmi_driver, "siemens_s7plus")
        self.assertEqual(self.run_cli(*args)["binding"]["hmi_driver"], "auto")

    def test_reject_non_project_links_remote_path_and_arbitrary_tool_settings(self):
        bad = [None, "", str(self.root), str(self.root / "absent.MCS"), str(self.root / "file.log"),
               r"\\server\share\x.MCS", r"\\?\C:\x.MCS", r"C:\x:stream.MCS"]
        with patch.object(drivers, "_worker") as read:
            for path in bad:
                with self.subTest(path=path):
                    self.request("hmi/inspect-devices", {"hmi_project_path": path}, 400)
            self.request("hmi/inspect-devices", {"hmi_project_path": str(self.project), "skill_root": "x"}, 400)
            self.project.write_bytes(b"untouched")
            self.request("hmi/inspect-devices", {"hmi_project_path": str(self.project), "hmi_platform": "mcgs_pro"}, 400)
            read.assert_not_called()
            self.assertEqual(drivers.local_project_path(self.project.parent / "." / self.project.name),
                             self.project.resolve())

    def test_bad_archive_and_edited_scratch_copy_cannot_be_accepted(self):
        self.project.write_bytes(b"not a Jet database")
        before = digest(self.project)
        self.request("hmi/inspect-devices", {"hmi_project_path": str(self.project)}, 400)

        def damage(copy, native):
            self.assertFalse(copy.samefile(self.project))
            copy.write_bytes(b"altered")
            return dict(family="Stu", rows=[])

        with patch.object(drivers, "_worker", side_effect=damage), self.assertRaisesRegex(ValueError, "副本"):
            drivers.inspect_hmi_devices(self.project)
        self.assertEqual(digest(self.project), before)

    def test_row_validation_and_physical_record_key_are_distinct(self):
        self.project.write_bytes(b"isolated placeholder")
        devices = [dict(window="7", name="旁路", driver="Smart200", ui_path="Smart200_Ex.ui", count=4),
                   dict(window="7", name="主站", driver="Siemens_S7Plus", ui_path=S7_UI, count=2)]
        b = replace(self.binding, hmi_device="主站", hmi_mode="offline_mcs", hmi_options={"device_row": 2})
        with patch.object(drivers, "_worker", return_value=dict(family="Stu", rows=devices)):
            pinned = drivers.verify_project_driver(b, expected_sha256=digest(self.project))
            self.assertEqual(pinned.hmi_options["device_row"], "7")
            from engine.adapters.hmi.mcgs_stu_bridge import _verify_stu_project
            from engine.core.orchestrator import _source_evidence
            self.assertEqual(pinned.hmi_options["window_key"], "7")
            self.assertEqual(pinned.hmi_options["logical_device_row"], "2")
            for verified in (self.local._verify(pinned), _verify_stu_project(pinned, digest(self.project)),
                             self.local._verify(b, digest(self.project))):
                self.assertEqual(verified, pinned)
                self.assertEqual(_source_evidence(verified)["device"][:3], ["2", "7", "主站"])
            with self.assertRaisesRegex(ValueError, "物理窗口"):
                _verify_stu_project(replace(pinned, hmi_options=dict(pinned.hmi_options, window_key="1")))
            self.assertEqual(b.hmi_options["device_row"], 2)
            for other in (replace(b, hmi_options={"device_row": 1}), replace(b, hmi_device="旁路"),
                          replace(b, hmi_options={"device_row": 3})):
                with self.assertRaises(ValueError):
                    drivers.verify_project_driver(other)
            with self.assertRaises(ValueError):
                drivers.verify_project_driver(b, expected_sha256="wrong")

    def test_driver_replaced_after_scan_blocks_commit_without_backup(self):
        self.project.write_bytes(b"offline preimage")
        b = self.local.save_binding(replace(self.binding, hmi_mode="offline_mcs", hmi_driver="siemens_s7plus"))
        leaf = dict(window="1", name="设备0", driver="Siemens_S7Plus", ui_path=S7_UI, count=0)
        with patch.object(drivers, "_worker", return_value=dict(family="Stu", rows=[leaf])), \
                patch.object(self.local, "_prepare_source", side_effect=lambda binding, raw, **kw: binding), \
                patch("engine.adapters.hmi.mcgs_stu_bridge.read_offline", return_value=([], {})):
            scan = self.local.scan(b.binding_id, raw_root=Path(__file__).parent / "fixtures")
            self.assertGreater(scan["plan"]["summary"]["auto_apply_count"], 0)
            self.project.write_bytes(b"replaced with a different driver")
            leaf.update(driver="Inovance_FreeTag", ui_path=FT_UI)
            with patch.object(self.local.hmi, "execute") as execute, self.assertRaisesRegex(ValueError, "驱动"):
                self.local.apply(b.binding_id, scan["run_id"])
            execute.assert_not_called()
        self.assertEqual(self.project.read_bytes(), b"replaced with a different driver")
        self.assertEqual(self.engine.db.list_backups(b.binding_id), [])

    def test_auto_and_explicit_modes_reject_wrong_module_before_collecting(self):
        for mode, hmi, module in (("offline_mcs", "mcgs_stu", "Smart200_Ex.ui"),
                                  ("online_stu", "mcgs_stu", FT_UI),
                                  ("offline_mcp", "mcgs_pro", FT_UI),
                                  ("online_pro", "mcgs_pro", "Smart200_Ex.ui")):
            for requested in ("auto", "siemens_s7plus"):
                with self.subTest(mode=mode, requested=requested):
                    path = self.root / ("selected.MCS" if hmi == "mcgs_stu" else "selected.MCP")
                    path.write_bytes(b"test")
                    b = self.local.save_binding(replace(self.binding, hmi_platform=hmi, hmi_mode=mode,
                                                        hmi_project_path=str(path), hmi_driver=requested))
                    payload = dict(family="Stu" if hmi == "mcgs_stu" else "Pro",
                                   rows=[dict(window="1", name="设备0", driver="", ui_path=module, count=1)])
                    with patch.object(drivers, "_worker", return_value=payload), \
                            patch.object(self.local, "_route", side_effect=lambda binding: binding), \
                            patch("engine.adapters.plc.tia_portal.TiaPortalAdapter.collect") as capture, \
                            self.assertRaisesRegex(ValueError, "驱动"):
                        self.local.scan(b.binding_id)
                    capture.assert_not_called()
                    self.assertFalse(self.engine.db.list_backups(b.binding_id))

    @unittest.skipUnless(native_enabled() and R8.is_file() and NATIVE.is_dir(),
                         "需要启用实物验证并配置 PLCMCGSSYNC_TEST_R8_PROJECT 和桥接源码")
    def test_real_r8_dual_driver_http_and_runtime_selection(self):
        source_sha = digest(R8)
        try:
            fixture = r8_dual_fixture(self.root)
            if fixture != R8:
                live = self.request("hmi/inspect-devices", {"hmi_project_path": str(R8), "plc_platform": "tia_portal"})
                self.assertEqual((live["project_sha256"], live["device_count"]), (source_sha, 1))
                self.assertEqual(live["devices"][0]["channel_count"], 7329)
            original = digest(fixture)
            result = self.request("hmi/inspect-devices", {"hmi_project_path": str(fixture), "plc_platform": "tia_portal"})
            self.assertEqual(set(result), {"ok", "hmi_project_path", "project_sha256", "project_family",
                                           "hmi_platform", "device_count", "devices"})
            self.assertEqual((result["project_sha256"], result["device_count"]), (original, 2))
            first, second = result["devices"]
            self.assertEqual(set(first), DEVICE)
            self.assertEqual(set(second), DEVICE)
            self.assertEqual([(d["device_row"], d["device_name"], d["driver_id"], d["channel_count"],
                               d["compatible"], d["compatibility_severity"]) for d in result["devices"]],
                             [("1", "设备0", "siemens_s7plus", 7329, True, "ok"),
                              ("2", "设备1", "siemens_smart200", 8, False, "error")])
            self.assertEqual(first["ui_module"].lower(), S7_UI.lower())
            self.assertFalse(second["real_write_supported"])
            shutil.copyfile(fixture, self.project)
            readonly = replace(self.binding, plc_platform="tabular_plc", hmi_driver="siemens_smart200",
                               hmi_device="设备1", hmi_options={"device_row": "2"})
            channels, variables, refs = read_inventory(readonly)
            self.assertEqual(len(channels), 8)
            self.assertTrue(all(c.hmi_channel_path for c in channels))
            self.assertEqual(len(variables), len(refs))
            self.assertGreater(len(variables), 7300)
            with self.assertRaisesRegex(ValueError, "驱动不匹配"):
                read_inventory(replace(readonly, hmi_driver="modbus_tcp"))
            if fixture != R8:
                self._check_smart200_http_scan(readonly, original)
            b = self.local.save_binding(replace(self.binding, hmi_mode="offline_mcs",
                                                hmi_device="设备1", hmi_options={"device_row": "2"}))
            with patch("engine.adapters.plc.tia_portal.TiaPortalAdapter.collect") as capture, \
                    self.assertRaisesRegex(ValueError, "驱动"):
                self.local.scan(b.binding_id)
            capture.assert_not_called()
            self.assertEqual(digest(self.project), original)
            self.assertEqual(digest(fixture), original)
        finally:
            self.assertEqual(digest(R8), source_sha)

    def _check_smart200_http_scan(self, readonly, original):
        # The isolated peer contains eight genuinely unbound channel records.
        # A changed HMI driver must never be hidden behind an empty catalogue.
        csv = self.root / "Smart200.csv"
        csv.write_text("name,address,type,vendor\n" + "".join(
            f"Word{i},VW{2*i},INT,siemens\n" for i in range(8)), encoding="utf-8-sig")
        binding = replace(readonly, binding_id="smart200", plc_project_path=str(csv))
        with (patch("engine.adapters.hmi.auto_route._stu_processes",
                    side_effect=AssertionError("禁止探测真实进程")) as processes,
              patch("engine.adapters.hmi.auto_route._ps",
                    side_effect=AssertionError("禁止在线命令")) as live):
            saved = self.request("bindings", binding.to_dict())["binding"]
            self.assertFalse(saved["real_write_supported"])
            prefix = "bindings/smart200/"
            result = self.request(prefix + "scan", {"auto_execute_safe": True})
            self.assertEqual(result["execution_mode"], "read_only")
            self.assertEqual(result["receipt"]["channel_count"], 8)
            self.assertEqual(result["receipt"]["project_sha256"], original)
            self.assertFalse(result["real_write_supported"])
            self.assertFalse(result["auto_applied_result"])
            items = result["plan"]["items"]
            self.assertEqual(len(items), 8)
            self.assertEqual({i["symbolic_path"] for i in items}, {f"Word{i}" for i in range(8)})
            self.assertTrue(all(i["execution_tier"] == "require_confirm" for i in items))
            error = self.request(prefix + "apply", {"run_id": result["run_id"],
                                  "item_ids": [i["item_id"] for i in items]}, 400)
            self.assertIn("只读比对", error["error"])
            self.assertIn("只读比对", self.request(prefix + "rollback/no-backup", {}, 400)["error"])
            self.assertEqual(self.request(prefix + "backups")["backups"], [])
            self.assertEqual(digest(self.project), original)
            processes.assert_not_called()
            live.assert_not_called()

    @unittest.skipUnless(native_enabled() and FREE.is_file() and NATIVE.is_dir(),
                         "需要启用实物验证并配置 PLCMCGSSYNC_TEST_FREETAG_PROJECT 和桥接源码")
    def test_real_freetag_cli_and_wrong_plc(self):
        original = digest(FREE)
        try:
            result = self.run_cli("inspect-hmi", FREE, "--plc-platform", "inovance_ifa")
            self.assertEqual((result["project_family"], result["project_sha256"]), ("Stu", original))
            row, = result["devices"]
            self.assertEqual((row["driver_id"], row["channel_count"], row["compatible"]),
                             ("inovance_freetag", 1264, True))
            self.assertEqual(row["ui_module"].lower(), FT_UI.lower())
            wrong, = drivers.inspect_hmi_devices(FREE, plc_platform="tia_portal")["devices"]
            self.assertFalse(wrong["compatible"])
            self.assertEqual(wrong["compatibility_severity"], "error")
        finally:
            self.assertEqual(digest(FREE), original)

    @unittest.skipUnless(native_enabled() and PRO.is_file() and NATIVE.is_dir(),
                         "需要启用实物验证并配置 PLCMCGSSYNC_TEST_PRO_PROJECT 和桥接源码")
    def test_real_pro_cdevdll_inventory_and_family_mismatch(self):
        original = digest(PRO)
        try:
            report = drivers.inspect_hmi_devices(PRO, hmi_platform="mcgs_pro", plc_platform="tia_portal")
            row, = report["devices"]
            self.assertEqual(report["project_family"], "Pro")
            self.assertEqual(report["project_sha256"], original)
            self.assertEqual((row["driver_id"], row["channel_count"], row["compatible"]),
                             ("siemens_s7plus", 7329, True))
            shutil.copyfile(PRO, self.project)
            with self.assertRaisesRegex(ValueError, "家族"):
                drivers.inspect_hmi_devices(self.project)
        finally:
            self.assertEqual(digest(PRO), original)
