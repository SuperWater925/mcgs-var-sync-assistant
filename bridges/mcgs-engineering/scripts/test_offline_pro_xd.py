"""Test the independent XD driver, binding and original CSV mirrors."""
import csv
from hashlib import sha256
from io import StringIO
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "assets/pro-3.5-cli/scripts"), str(ROOT / "scripts/native")]

from mcs_window_archive import Reader, write_cstring
import offline_pro_xd as xd


STATUS = b"s" * 50
DRIVER = b"d" * 64
SUFFIX = bytes.fromhex("7800000078000000780000007800")
DEVICE = {"name": "设备0", "driver_key": "信捷_XD系列_串口",
          "driver_path": r"C:\Example\Drivers\PLC\信捷\信捷XD驱动\xinje_xd_modbusrtuex.ui"}
M = ("只读M0001", "", 0xffffffff, 1, (0, 0, 1, 0, 20, 0, 0), (0, 1))
M20 = ("读写M0020", "ProbeBitIn", 4, 1, (2, 0, 20, 0, 20, 0, 0), (0, 20))
Y = ("读写Y0027", "ProbeBitOut", 5, 1, (2, 0, 24599, 0, 20, 0, 0), (2, 27))
D = ("读写D0000.00", "ProbeWordIn", 6, 2, (2, 2, 0, 0, 0, 0, 0), (14, 0))
D_WORD = ("读写DWB0100", "ProbeWordOut", 7, 2, (2, 2, 100, 0, 84, 0, 0), (14, 100))
D_FLOAT = ("读写DDF0200", "ProbeFloat", 9, 2, (2, 2, 200, 0, 89, 0, 0), (14, 200))
D_DWORD = ("读写DDB0300", "ProbeDWord", 8, 2, (2, 2, 300, 0, 87, 0, 0), (14, 300))


def archive(rows, *, materialized=True):
    bindings = bytearray()
    descriptors = bytearray()
    for label, variable, variable_id, kind, words, tail in rows:
        bindings.extend(write_cstring(label) + write_cstring(variable) + write_cstring("") * 2)
        bindings.extend(struct.pack("<4IB", variable_id, kind, 0xffffffff, 1, 0))
        narrow = label.encode("gbk")
        descriptors.extend(struct.pack("<7I", *words) + struct.pack("<I", len(narrow)) + narrow + struct.pack("<2I", *tail))
    payload = DRIVER + struct.pack("<I", len(rows)) + descriptors + SUFFIX
    bindings = struct.pack("<I", len(rows)) + bindings if materialized else bytes(4)
    return STATUS + bindings + struct.pack("<H", len(payload)) + payload


def oem_csv(*, processing="", variable="ProbeWordIn", version="7.009", profiles=(), access="读写"):
    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\r\n")
    writer.writerows([["组态设备名称:设备0"], [f"驱动库文件路径:{DEVICE['driver_path']}"],
                      ["驱动构件名称:信捷_XD系列_串口"], [f"驱动构件版本:{version}"], [
        "通道号", "变量名", "变量类型", "通道名称", "读写类型", "寄存器名称", "数据类型", "寄存器地址",
        "地址偏移", "通道采集频次", "通道处理",
    ]])
    writer.writerow([0, "", "INTEGER", M[0], "只读", "M继电器", "NULL", 1, "", 1, ""])
    rows = profiles or [(variable, "INTEGER", D[0], "D寄存器", "通道的第00位", 0)]
    writer.writerows([index, name, var_type, label, access, register, data_type, address, "", 1, processing]
                     for index, (name, var_type, label, register, data_type, address) in enumerate(rows, 1))
    return stream.getvalue().encode("gbk")


class OriginalXdChannelTests(unittest.TestCase):
    def setUp(self):
        self.stock = archive([M], materialized=False)
        guards = patch.multiple(xd, _STATUS_PREFIX_SHA256=sha256(STATUS).hexdigest(),
                                _DRIVER_PREFIX_SHA256=sha256(DRIVER).hexdigest(),
                                _STOCK_CHANNELS_SHA256=sha256(self.stock).hexdigest())
        guards.start()
        self.addCleanup(guards.stop)

    def test_original_csv_reconstructs_materialized_mirrors(self):
        actual, count = xd.serialize_oem_channels(self.stock, oem_csv(), DEVICE, [(6, "ProbeWordIn", 2)])
        self.assertEqual(count, 2)
        self.assertEqual(actual, archive([M, D]))
        total, channels, unsupported, stock = xd.read_channel_tables(Reader(actual))
        self.assertEqual(total, 2)
        self.assertEqual(unsupported, [])
        self.assertFalse(stock)
        self.assertEqual((channels[1]["variable_id"], channels[1]["register_name"], channels[1]["data_type"]),
                         (6, "D寄存器", "通道的第00位"))

    def test_six_observed_profiles_preserve_addresses_bindings_and_wire_fields(self):
        records = (M20, Y, D, D_WORD, D_FLOAT, D_DWORD)
        identities = [(record[2], record[1], record[3]) for record in records]
        profiles = [
            (M20[1], "INTEGER", M20[0], "M继电器", "NULL", 20),
            (Y[1], "INTEGER", Y[0], "Y继电器", "NULL", 27),
            (D[1], "INTEGER", D[0], "D寄存器", "通道的第00位", 0),
            (D_WORD[1], "SINGLE", D_WORD[0], "D寄存器", "16位 有符号二进制", 100),
            (D_FLOAT[1], "SINGLE", D_FLOAT[0], "D寄存器", "32位 浮点数", 200),
            (D_DWORD[1], "SINGLE", D_DWORD[0], "D寄存器", "32位 有符号二进制", 300),
        ]
        raw = oem_csv(profiles=profiles)
        actual, count = xd.serialize_oem_channels(self.stock, raw, DEVICE, identities)
        self.assertEqual((count, actual), (7, archive([M, *records])))
        _, channels, unsupported, _ = xd.read_channel_tables(Reader(actual))
        self.assertEqual(unsupported, [])
        self.assertEqual([row["address"] for row in channels[1:]], ["20", "27", "0", "100", "200", "300"])
        self.assertEqual([row["variable_id"] for row in channels[1:]], [4, 5, 6, 7, 9, 8])

        for profile, bad_address in ((profiles[0], 4294967295), (profiles[1], 28), (profiles[1], 77), (profiles[2], 20480)):
            with self.subTest(profile=profile), self.assertRaisesRegex(ValueError, "unverified address"):
                xd.serialize_oem_channels(self.stock, oem_csv(profiles=[(*profile[:-1], bad_address)]), DEVICE, identities)
        with self.assertRaisesRegex(ValueError, "duplicates"):
            xd.serialize_oem_channels(self.stock, oem_csv(profiles=[profiles[1], profiles[1]]), DEVICE, identities)
        with self.assertRaisesRegex(ValueError, "duplicates"):
            conflicting_label = (*profiles[1][:2], M20[0], *profiles[1][3:])
            xd.serialize_oem_channels(self.stock, oem_csv(profiles=[profiles[0], conflicting_label]), DEVICE, identities)

    def test_decimal_m_and_d_ranges_roundtrip_at_low_mid_and_upper_addresses(self):
        profiles = (
            (M20, "M", "M继电器", "INTEGER", "NULL", (0, 21, 100, 20479)),
            (D, "D", "D寄存器", "INTEGER", "通道的第00位", (0, 1, 10, 20479)),
            (D_WORD, "DWB", "D寄存器", "SINGLE", "16位 有符号二进制", (0, 102, 500, 20479)),
            (D_FLOAT, "DDF", "D寄存器", "SINGLE", "32位 浮点数", (0, 202, 203, 20478)),
            (D_DWORD, "DDB", "D寄存器", "SINGLE", "32位 有符号二进制", (0, 302, 701, 20478)),
        )
        for record, prefix, register, variable_type, data_type, addresses in profiles:
            _, variable, variable_id, native_kind, words, tail = record
            access_modes = (("只读", 0), ("读写", 2)) if register == "M继电器" else (("读写", 2),)
            for access_text, access_code in access_modes:
                for address in addresses:
                    with self.subTest(prefix=prefix, access=access_text, address=address):
                        label = f"{access_text}{prefix}{address:04d}"
                        if prefix == "D":
                            label += ".00"
                        original_csv = oem_csv(access=access_text, profiles=[
                            (variable, variable_type, label, register, data_type, address),
                        ])
                        actual, count = xd.serialize_oem_channels(
                            self.stock, original_csv, DEVICE, [(variable_id, variable, native_kind)],
                        )
                        expected = (label, variable, variable_id, native_kind,
                                    (access_code, words[1], address, *words[3:]), (tail[0], address))
                        self.assertEqual((count, actual), (2, archive([M, expected])))
                        _, channels, unsupported, _ = xd.read_channel_tables(Reader(actual))
                        self.assertEqual(unsupported, [])
                        self.assertEqual((channels[1]["address"], channels[1]["access"], channels[1]["variable_id"]),
                                         (str(address), access_text, variable_id))

    def test_address_overflow_width_and_unverified_modes_fail_closed(self):
        boundary_profiles = (
            (M20, "INTEGER", "M继电器", "NULL", 20480),
            (D, "INTEGER", "D寄存器", "通道的第00位", 20480),
            (D_WORD, "SINGLE", "D寄存器", "16位 有符号二进制", 20480),
            (D_FLOAT, "SINGLE", "D寄存器", "32位 浮点数", 20479),
            (D_DWORD, "SINGLE", "D寄存器", "32位 有符号二进制", 20479),
        )
        for record, variable_type, register, data_type, address in boundary_profiles:
            label, variable, variable_id, native_kind, words, tail = record
            profile = (variable, variable_type, label, register, data_type, address)
            variables = [(variable_id, variable, native_kind)]
            with self.subTest(label=label, address=address):
                with self.assertRaisesRegex(ValueError, "unverified address"):
                    xd.serialize_oem_channels(self.stock, oem_csv(profiles=[profile]), DEVICE, variables)
                exceeded = (*record[:4], (*words[:2], address, *words[3:]), (tail[0], address))
                _, channels, unsupported, _ = xd.read_channel_tables(Reader(archive([M, exceeded])))
                self.assertEqual([channel["address"] for channel in channels], ["1"])
                self.assertEqual(unsupported, [{"channel_index": 1,
                                                 "reason": "XD channel address is outside the verified range"}])

        for address in ("-1", "+1", "01", "1.0", "0x10"):
            with self.subTest(address=address), self.assertRaisesRegex(ValueError, "invalid native address"):
                profile = (M20[1], "INTEGER", M20[0], "M继电器", "NULL", address)
                xd.serialize_oem_channels(self.stock, oem_csv(profiles=[profile]), DEVICE, [(4, "ProbeBitIn", 1)])

        with self.assertRaisesRegex(ValueError, "unverified register, type, access or processing"):
            xd.serialize_oem_channels(self.stock, oem_csv(access="只读"), DEVICE, [(6, "ProbeWordIn", 2)])
        with self.assertRaisesRegex(ValueError, "unverified unbound channel type"):
            xd.serialize_oem_channels(self.stock, oem_csv(variable=""), DEVICE, [])

    def test_stock_read_and_rejection_of_unknown_csv_fields(self):
        total, channels, unsupported, stock = xd.read_channel_tables(Reader(self.stock))
        self.assertEqual((total, channels[0]["variable_id"], channels[0]["address"]), (1, None, "1"))
        self.assertEqual(unsupported, [])
        self.assertTrue(stock)
        for complete_csv in (oem_csv(processing="线性"), oem_csv(version="7.010"), oem_csv(variable="Missing")):
            with self.subTest(csv=complete_csv), self.assertRaises(ValueError):
                xd.serialize_oem_channels(self.stock, complete_csv, DEVICE, [(6, "ProbeWordIn", 2)])
        with self.assertRaisesRegex(ValueError, "different type"):
            xd.serialize_oem_channels(self.stock, oem_csv(), DEVICE, [(6, "ProbeWordIn", 1)])
        with self.assertRaisesRegex(ValueError, "Malformed original XD GBK CSV"):
            xd.serialize_oem_channels(self.stock, b'"', DEVICE, [])

    def test_driver_mirror_and_parts_of_unknown_type_fail_closed(self):
        mismatch = (*M[:-1], (0, 2))
        with self.assertRaisesRegex(ValueError, "mirrored address"):
            xd.read_channel_tables(Reader(archive([mismatch])))
        unsupported_layout = (*D[:-1], (55, 0))
        total, channels, unsupported, _ = xd.read_channel_tables(Reader(archive([M, unsupported_layout])))
        self.assertEqual(total, 2)
        self.assertEqual([channel["channel_index"] for channel in channels], [0])
        self.assertEqual([channel["channel_index"] for channel in unsupported], [1])
        unsupported_y = (*Y[:-1], (2, 28))
        _, channels, unsupported, _ = xd.read_channel_tables(Reader(archive([M, unsupported_y])))
        self.assertEqual([channel["channel_index"] for channel in channels], [0])
        self.assertEqual([channel["channel_index"] for channel in unsupported], [1])


if __name__ == "__main__":
    unittest.main()
