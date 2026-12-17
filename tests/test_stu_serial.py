"""Isolated serial bridge contract checks. No vendor binary, editor or project is loaded."""
import importlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BRIDGE = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering"
SRC = BRIDGE / "assets/stu-native/src"


def resource(kind, name, data):
    header = struct.pack("<II4HIHHII", len(data), 32, 0xffff, kind, 0xffff, name, 0, 0, 0, 0, 0)
    return header + data + bytes(-len(data) % 4)


def dialog(rates, parity, *, bits=(7, 8, 5, 6), stops=("1", "2", "1.5"), extra=()):
    rows = []
    for control, options in enumerate([rates, bits, stops, parity, *extra], 1):
        for value in options:
            label = str(value).encode("gbk") + b"\0"
            rows.append(struct.pack("<HHI", control, 0x0403 if control % 2 else 0x0143, len(label)) + label)
    return b"".join(rows) + bytes(2)


class SerialBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.object(sys, "path", [str(BRIDGE / "scripts"), *sys.path]):
            cls.client = importlib.import_module("stu_native_client")
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="stu-serial-")))
        cls.compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework/v4.0.30319/csc.exe"
        cls.rates = [110, 300, 600, 1200, 2400, 4800, 9600, 14400, 19200, 38400, 57600, 115200, 230400, 460800, 921600]
        cls.parity = ["None", "Odd", "Even", "Mark", "Space"]
        cls.receipts = cls.run_isolated([dialog(cls.rates, cls.parity)])

    @classmethod
    def run_isolated(cls, dialogs):
        resources = cls.root / "anonymous.res"
        resources.write_bytes(resource(0, 0, b"") + b"".join(
            resource(240, i, data) for i, data in enumerate(dialogs, 1)))
        exe = cls.root / "StuSerialChecks.exe"
        subprocess.run([str(cls.compiler), "/nologo", "/platform:x86", "/target:exe", "/codepage:65001",
                        "/debug-", "/optimize+", "/warnaserror+", "/reference:System.Web.Extensions.dll",
                        "/win32res:" + str(resources), "/out:" + str(exe), SRC / "StuSerialDevice.cs",
                        SRC / "StuSerialParameters.cs", BRIDGE / "tests/StuSerialChecks.cs"],
                       check=True, cwd=cls.root, timeout=60)
        raw = subprocess.check_output([str(exe)], cwd=cls.root, timeout=30)
        return json.loads(raw)

    def test_serial_options_and_targeted_readback(self):
        c = self.client
        for key, field, old, new, code in (("port", "port_number", 32, 257, 257),
                                            ("baud", "baud_rate", 9600, 115200, 11),
                                            ("data", "data_bits", 8, 7, 0),
                                            ("stop", "stop_bits", "1", "1.5", 2),
                                            ("parity", "parity", "none", "even", 2),
                                            ("empty", "baud_rate", 9600, 19200, 8)):
            with self.subTest(field=field):
                receipt = self.receipts[key]
                spec = dict(path=["bus", "-Line"], native_id=42, field=field, before=old, after=new)
                self.assertTrue(c.serial_receipt_matches(receipt, c.SERIAL_EDIT_COMMAND, spec), receipt)
                self.assertEqual(c.exit_status(receipt), 0)
                self.assertEqual(receipt["record"]["child_driver_count"], 0 if key == "empty" else 2)
                self.assertEqual(receipt["record"]["binding_count"], 3)
                self.assertEqual(receipt["record"]["native_codes"][field], code)
                self.assertEqual(receipt["explicit_driver_runtime_calls"], 0)
                self.assertFalse(c.serial_receipt_matches(receipt, c.SERIAL_EDIT_COMMAND, dict(spec, native_id=0)))

    def test_serial_profile_owns_all_child_array_offsets(self):
        profile = json.loads((SRC.parent / "profile/reference.json").read_text("utf-8-sig"))
        capabilities = profile["capabilities"]
        catalog = capabilities["device-catalog"]["layout"]
        serial = capabilities["device-serial-config-read"]["layout"]
        self.assertEqual(serial["serial_device_children"], catalog["dev_obj_children"])
        self.assertEqual(serial["pointer_array_data"], catalog["pointer_array_data"])
        self.assertEqual(serial["serial_device_array_count"], catalog["pointer_array_count"])

    def test_every_advertised_setting_round_trips_through_the_wire(self):
        options = {"baud_rate": self.rates, "data_bits": [7, 8, 5, 6],
                   "stop_bits": ["1", "2", "1.5"], "parity": [p.casefold() for p in self.parity]}
        seen = {field: set() for field in options}
        for receipt in self.receipts["transitions"]:
            field = receipt["modified_field"]
            old = receipt["previous_record"][field]
            new = receipt["record"][field]
            spec = dict(path=["Bus", "-Line"], native_id=42, field=field, before=old, after=new)
            with self.subTest(**spec):
                self.assertTrue(self.client.serial_receipt_matches(receipt, self.client.SERIAL_EDIT_COMMAND, spec))
                self.assertEqual(receipt["record"]["native_codes"][field], options[field].index(new))
                self.assertEqual(receipt["previous_record"]["native_codes"][field], options[field].index(old))
                self.assertEqual(receipt["original_check"]["warnings"], 1)
                self.assertFalse(receipt["automatic_retry"])
                seen[field].add((old, new))
        for field, values in options.items():
            initial = self.receipts["read"]["record"][field]
            expected = {(initial, value) for value in values if value != initial}
            self.assertEqual(seen[field], expected | {(b, a) for a, b in expected})

    def test_multiple_parents_and_native_id_disambiguation(self):
        c = self.client
        for key, port in (("lowPort", 1), ("highPort", 2**31 - 1)):
            receipt = self.receipts[key]
            self.assertEqual(c.exit_status(receipt), 0, receipt)
            self.assertEqual(receipt["record"]["port_number"], port)
            self.assertEqual(receipt["record"]["native_codes"]["port_number"], port)
        for key, count in (("samePaths", 2), ("manyChildren", 17)):
            receipt = self.receipts[key]
            self.assertEqual(c.exit_status(receipt), 0, receipt)
            self.assertEqual(receipt["record"]["child_driver_count"], count)
            self.assertEqual(receipt["record"]["native_id"], 42)
            self.assertEqual(receipt["record"]["port_number"], 33)
        receipt = self.receipts["selectId"]
        self.assertEqual(receipt["record"]["path"], ["-Line"])
        spec = self.root / "parent.json"
        spec.write_text(json.dumps(dict(path=["-line"], native_id=42, metadata="extra")), "utf8")
        expected = c.serial_specification(spec, False)
        self.assertEqual(expected, dict(path=["-line"], native_id=42))
        self.assertTrue(c.serial_receipt_matches(receipt, c.SERIAL_READ_COMMAND, expected))
        self.assertFalse(c.serial_receipt_matches(receipt, c.SERIAL_READ_COMMAND, dict(expected, native_id=91)))

    def test_unknown_code_is_visible_and_unchanged(self):
        for key in ("read", "unknown"):
            receipt = self.receipts[key]
            self.assertEqual(self.client.exit_status(receipt), 0, receipt)
            self.assertTrue(receipt["read_only"])
            self.assertFalse(receipt["write_attempted"])
        unknown = self.receipts["unknown"]["record"]
        self.assertEqual(unknown["unresolved_fields"], ["baud_rate"])
        self.assertEqual(unknown["native_codes"]["baud_rate"], 81)
        self.assertIsNone(unknown["baud_rate"])
        changed = self.receipts["unknownPeer"]
        self.assertEqual(self.client.exit_status(changed), 0)
        self.assertEqual(changed["record"]["native_codes"]["baud_rate"], 81)

    def test_check_precedes_mutation_and_partial_results_never_pass(self):
        for case in ("badCode", "badPort", "wrongId", "shortArray", "stale", "swap", "swapPeer",
                     "checkFailed", "dirty", "cycle", "duplicate", "partial", "drift"):
            with self.subTest(case=case):
                receipt = self.receipts[case]
                self.assertNotEqual(self.client.exit_status(receipt), 0)
                self.assertEqual(receipt["write_attempted"], case in ("partial", "drift"))
                self.assertEqual(receipt["native_result_may_be_partial"], receipt["write_attempted"])
                self.assertFalse(receipt["automatic_retry"])

    def test_different_option_order_and_incomplete_resources(self):
        # Exercise a different host order rather than hardcode native codes.
        changed = dialog(self.rates[:9] + [115200, 38400, 57600], ["None", "Even", "Odd"])
        reports = self.run_isolated([b"\x01\x00\x03\x04\xff\xff\xff\xff", changed])
        self.assertEqual(reports["baud"]["record"]["native_codes"]["baud_rate"], 9)
        self.assertEqual(reports["parity"]["record"]["native_codes"]["parity"], 1)
        self.assertEqual(self.client.exit_status(reports["baud"]), 0)
        conflict = self.run_isolated([dialog(self.rates, self.parity), changed])
        self.assertFalse(conflict["baud"]["write_attempted"])
        self.assertEqual(self.client.exit_status(conflict["empty"]), 0)

    def test_dialog_reorders_even_default_codes_and_keeps_unknown_positions(self):
        rates = self.rates.copy()
        rates[6], rates[8] = rates[8], rates[6]
        changed = dialog([f"{rate} bps" for rate in rates], ["奇校验", "偶校验", "无校验"],
                         bits=["8 bits", "7 bits"], stops=["2", "other", "1.5", "1"], extra=[range(1, 33)])
        reports = self.run_isolated([changed])
        self.assertEqual(self.client.exit_status(reports["read"]), 0)
        record = reports["read"]["record"]
        self.assertEqual((record["baud_rate"], record["data_bits"], record["stop_bits"], record["parity"]),
                         (19200, 7, "2", "odd"))
        self.assertEqual(reports["read"]["serial_options"]["stop_bits"]["3"], "1")
        self.assertFalse(reports["baud"]["write_attempted"])
        conflict = self.run_isolated([changed, dialog(self.rates, self.parity)])
        record = conflict["read"]["record"]
        self.assertEqual(self.client.exit_status(conflict["read"]), 0)
        self.assertIsNone(record["baud_rate"])
        self.assertEqual(record["native_codes"]["baud_rate"], 6)
        self.assertFalse(conflict["baud"]["write_attempted"])
        self.assertEqual(self.client.exit_status(conflict["port"]), 0)

    def test_non_default_rate_list_does_not_depend_on_specific_rates_or_dialog_names(self):
        rates = [50, 75, 110, 134, 150, 200, 300, 600, 1200, 1800, 2400, 4800]
        reports = self.run_isolated([dialog(rates, self.parity, extra=[range(1, 17)])])
        options = reports["read"]["serial_options"]
        self.assertEqual(options["baud_rate"], {str(i): rate for i, rate in enumerate(rates)})
        self.assertEqual(reports["read"]["record"]["baud_rate"], rates[6])
        self.assertFalse(reports["empty"]["write_attempted"])
        transitions = [r for r in reports["transitions"] if r["modified_field"] == "baud_rate"]
        self.assertEqual({r["record"]["baud_rate"] for r in transitions}, set(rates))
        for receipt in transitions:
            self.assertEqual(self.client.exit_status(receipt), 0)

    def test_missing_serial_options_do_not_imply_extra_native_codes(self):
        reports = self.run_isolated([dialog(self.rates, [], bits=[], stops=[])])
        self.assertEqual(self.client.exit_status(reports["empty"]), 0)
        for field in ("baud", "stop", "parity", "data"):
            self.assertFalse(reports[field]["write_attempted"])
            self.assertNotEqual(self.client.exit_status(reports[field]), 0)

    def test_receipt_mismatch_and_input_normalization(self):
        receipt = self.receipts["baud"]
        record = receipt["record"]
        for invalid in (dict(record, child_driver_count=1), dict(record, parity="odd"),
                        dict(record, native_codes=dict(record["native_codes"], baud_rate=10))):
            self.assertNotEqual(self.client.exit_status(dict(receipt, record=invalid)), 0)
        for change in (dict(project_dirty=True), dict(device_document_dirty=True), dict(automatic_retry=True),
                       dict(serial_options=None), dict(operation_phase="save_root"), dict(ok=False),
                       dict(project_saved=False), dict(explicit_driver_runtime_calls=1)):
            self.assertNotEqual(self.client.exit_status(dict(receipt, **change)), 0)
        self.assertFalse(self.client.serial_receipt_matches(receipt, self.client.SERIAL_EDIT_COMMAND, {}))
        for field, invalid in (("port_number", "COM0"), ("port_number", 2**31), ("port_number", True),
                               ("baud_rate", 0), ("data_bits", 9), ("parity", "typo"), ("stop_bits", 3)):
            with self.subTest(field=field, invalid=invalid), self.assertRaises(ValueError):
                self.client.serial_parameter(field, invalid)
        for field, old, new, expected in (("port_number", "COM3", "com32", 32),
                                          ("stop_bits", 1.0, 2, "2"), ("parity", "NONE", "EVEN", "even"),
                                          ("parity", "奇校验", "M", "mark")):
            spec = self.root / "settings.json"
            spec.write_text(json.dumps(dict(field=field, before=old, after=new, native_id=5, path=["Bus"])), "utf8")
            self.assertEqual(self.client.serial_specification(spec, True)["after"], expected)
