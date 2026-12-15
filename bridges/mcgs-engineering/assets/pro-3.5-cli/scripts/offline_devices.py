"""Read WndDevice layouts and stage the verified empty Stu serial baud change."""
from __future__ import annotations

from contextlib import contextmanager
import csv
import hashlib
from ipaddress import IPv4Address
import json
import os
from pathlib import Path, PureWindowsPath
import stat
import re
import struct
import sys
from tempfile import TemporaryDirectory

import native_format as native
from mcs_window_archive import Reader, write_cstring
from offline_pro_xd import read_channel_tables, serialize_oem_channels


DOCUMENT_PREFIX = {
    "Pro": bytes.fromhex("0100000000cdcccccccc1cc840"),
    "Stu": bytes.fromhex("0400000000cdcccccccc1cc840"),
}
DOCUMENT_NAME = "MCGS-SET DOCUMENT;VERSION 01.00"
EMPTY_LIST = b"\x00\x00"
PRO_SIMULATOR_TAG = bytes.fromhex("0100ffff00000700") + b"CDevDll"
# Installed Pro OEM E/G and 4.3-inch examples carry two verified simulator
# archive variants. The root, name and path match. Channels remain opaque.
PRO_SIMULATOR_BYTES = 1246
PRO_SIMULATOR_SHA256 = frozenset((
    "62a4e6c830555660fd663b904ce84963480b95092ffb26b1dcf9aed71c4ba905",
    "5afc8fe950d5bdb3c73ae91b989bf17ece89dfe8fc7f2401e2371e914ad12626",
))
PRO_SIMULATOR_PATH_OFFSET = 386
SERIAL_PARENT_TAG = bytes.fromhex("0100ffff00000b00") + b"CDevHalComm"
SERIAL_PARENT_FIELDS = struct.pack("<8IH3I", 1, 0, 1, 0, 0, 0, 0, 0, 0, 0, 1, 0)
SERIAL_PARENT_TRAILER = struct.pack("<10I", 0, 0, 1, 0, 0, 0, 0, 3, 60, 0) + bytes.fromhex("fffeff00ffffffff")
SERIAL_BAUD_RATES = {6: 9600, 8: 19200}
# Original Pro 3.5.2.12210 toolbox insertion into an empty device window.
PRO_DEFAULT_SERIAL_NAME = "通用串口父设备0"
PRO_SERIAL_DRIVER_KEY = "通用串口父设备"
PRO_SERIAL_FACTORY_VERSION = "McgsPro 3.5.2.12210"
PRO_EMPTY_SERIAL_BEFORE_BAUD = struct.pack("<8IH3I", 1, 0, 1, 0, 0, 0, 0, 0x02000000, 0, 0, 2, 0)
PRO_SERIAL_BEFORE_CHILDREN = struct.pack("<4IH", 1, 0, 1, 0, 0)
PRO_XD_CHILD_TAG = bytes.fromhex("0100ffff00000700") + b"CDevDll"
PRO_XD_CHILD_NAME = "设备0"
PRO_XD_DRIVER_KEY = "信捷_XD系列_串口"
PRO_XD_DRIVER_PATH_SUFFIX = ("drivers", "plc", "信捷", "信捷xd驱动", "xinje_xd_modbusrtuex.ui")
PRO_XD_CHILD_FIELDS = struct.pack("<5I", 1, 1, 1, 0, 0)
ETHERNET_PARENT_TAG = bytes.fromhex("0100ffff00000c00") + b"CDevHalTcpip"
ETHERNET_PARENT_FIELDS = struct.pack("<4IH", 1, 0, 4, 0, 0)
ETHERNET_CHILD_TAG = bytes.fromhex("0100ffff00000d00") + b"CDeviceDllTag"
ETHERNET_CHILD_FIELDS = struct.pack("<5I", 1, 1, 4, 0, 0)
ETHERNET_CHILD_PAYLOAD_SIZE = 242999
CSV_FIELDS = (
    "window_id", "parent_path", "device_path", "driver_key", "driver_path",
    "channel_index", "channel_name", "variable_name", "variable_id", "variable_type",
    "access", "register_name", "address", "data_type", "channel_processing",
)


def _wide_text(reader: Reader):
    value, _, wide = reader.cstring()
    if not wide or "\0" in value or not value.strip():
        raise ValueError("Device archive text does not match the recognized format")
    return str(value)


def _expect_bytes(reader: Reader, expected: bytes, context: str):
    if reader.take(len(expected)) != expected:
        raise ValueError(f"Unrecognized {context}")


def _require_end(reader: Reader):
    if reader.pos != len(reader.data):
        raise ValueError("Unrecognized device archive tail")


def _device_node(name, driver, native_class, *, driver_path=None, parent_path=(), children=None, channels=None, properties=None):
    return {
        "name": name,
        "path": [*parent_path, name],
        "parent_path": list(parent_path),
        "native_class": native_class,
        "driver_key": driver,
        "driver_path": driver_path,
        "children": [] if children is None else children,
        "channels": [] if channels is None else channels,
        "channel_count": None if channels is None else len(channels),
        "channels_status": "unsupported" if channels is None else "recognized",
        "properties": {} if properties is None else properties,
    }


def _stu_serial_parent(reader: Reader):
    _expect_bytes(reader, SERIAL_PARENT_TAG, "Stu serial parent tag")
    name = _wide_text(reader)
    driver = _wide_text(reader)
    if driver != "通用父设备_串口":
        raise ValueError("Unrecognized Stu serial driver identity")
    _expect_bytes(reader, SERIAL_PARENT_FIELDS, "Stu empty serial parent fields")
    baud_offset = reader.pos
    baud_rate = SERIAL_BAUD_RATES.get(reader.u32())
    if baud_rate is None or reader.u32() != 1:
        raise ValueError("Unrecognized Stu serial parameters")
    _expect_bytes(reader, SERIAL_PARENT_TRAILER, "Stu empty serial parent tail")
    _require_end(reader)
    node = _device_node(name, driver, "CDevHalComm", channels=[], properties={
        "port": 1, "baud_rate": baud_rate, "data_bits": 8, "stop_bits": 1, "parity": "none",
    })
    return node, baud_offset


def _stu_ethernet_parent(reader: Reader):
    _expect_bytes(reader, ETHERNET_PARENT_TAG, "Stu Ethernet parent tag")
    name = _wide_text(reader)
    driver = _wide_text(reader)
    if driver != "通用父设备_以太网":
        raise ValueError("Unrecognized Stu Ethernet driver identity")
    _expect_bytes(reader, ETHERNET_PARENT_FIELDS, "Stu Ethernet parent fields")
    _expect_bytes(reader, ETHERNET_CHILD_TAG, "Stu Ethernet child tag")
    child = _wide_text(reader)
    child_driver = _wide_text(reader)
    if child != "设备0" or child_driver != "Inovance_EVOs_Ethernet_FreeTag":
        raise ValueError("Unrecognized Stu Ethernet child identity")
    _expect_bytes(reader, ETHERNET_CHILD_FIELDS, "Stu Ethernet child fields")
    reader.take(ETHERNET_CHILD_PAYLOAD_SIZE)
    local = _wide_text(reader)
    remote = _wide_text(reader)
    local_port, remote_port, mode, option = struct.unpack("<4I", reader.take(16))
    if (local_port, mode, option) != (0, 1, 0) or not 1 <= remote_port <= 65535:
        raise ValueError("Unrecognized Stu Ethernet endpoint layout")
    if any(not IPv4Address(value).is_loopback or str(IPv4Address(value)) != value for value in (local, remote)):
        raise ValueError("Unrecognized Stu Ethernet endpoints")
    _require_end(reader)
    child_node = _device_node(child, child_driver, "CDeviceDllTag", parent_path=(name,))
    return _device_node(name, driver, "CDevHalTcpip", children=[child_node], channels=[], properties={
        "local_ip": local, "local_port": local_port, "remote_ip": remote, "remote_port": remote_port,
    })


def _pro_oem_simulator(reader: Reader):
    _expect_bytes(reader, PRO_SIMULATOR_TAG, "Pro OEM simulator root tag")
    name = _wide_text(reader)
    driver = _wide_text(reader)
    if name != "设备1" or driver != "模拟设备":
        raise ValueError("Unrecognized Pro OEM simulator identity")
    reader.take(PRO_SIMULATOR_PATH_OFFSET - reader.pos)
    path = _wide_text(reader)
    filesystem_path = PureWindowsPath(path)
    if not filesystem_path.is_absolute() or filesystem_path.name.casefold() != "monidevdrv.ui":
        raise ValueError("Unrecognized Pro OEM simulator path")
    return _device_node(name, driver, "CDevDll", driver_path=path)


def _pro_serial_identity(reader: Reader):
    _expect_bytes(reader, SERIAL_PARENT_TAG, "Pro serial parent tag")
    name = _wide_text(reader)
    driver = _wide_text(reader)
    if driver != PRO_SERIAL_DRIVER_KEY:
        raise ValueError("Unrecognized Pro serial driver identity")
    return name, driver


def _pro_empty_serial_parent(reader: Reader):
    name, driver = _pro_serial_identity(reader)
    _expect_bytes(reader, PRO_EMPTY_SERIAL_BEFORE_BAUD, "Pro empty serial parent fields")
    baud_offset = reader.pos
    baud_rate = SERIAL_BAUD_RATES.get(reader.u32())
    if baud_rate is None or reader.u32() != 1:
        raise ValueError("Unrecognized Pro serial parameters")
    _expect_bytes(reader, SERIAL_PARENT_TRAILER, "Pro empty serial parent tail")
    _require_end(reader)
    node = _device_node(name, driver, "CDevHalComm", channels=[], properties={"baud_rate": baud_rate})
    return node, baud_offset


def _pro_serial_with_xd(archive, *, require_stock=False):
    reader = _device_document(archive, "Pro")
    parent_name, _ = _pro_serial_identity(reader)
    _expect_bytes(reader, PRO_SERIAL_BEFORE_CHILDREN, "Pro serial child-list prefix")
    child_start = reader.pos
    _expect_bytes(reader, PRO_XD_CHILD_TAG, "Pro XD child tag")
    child_name = _wide_text(reader)
    driver = _wide_text(reader)
    if child_name != PRO_XD_CHILD_NAME or driver != PRO_XD_DRIVER_KEY:
        raise ValueError("Unrecognized default Pro serial XD child identity")
    _expect_bytes(reader, PRO_XD_CHILD_FIELDS, "Pro XD child fields")
    driver_path = _wide_text(reader)
    path = PureWindowsPath(driver_path)
    if not path.is_absolute() or tuple(part.casefold() for part in path.parts[-5:]) != PRO_XD_DRIVER_PATH_SUFFIX:
        raise ValueError("Unrecognized archive driver path for the original Pro XD profile")
    channel_start = reader.pos
    count, channels, unsupported, stock = read_channel_tables(reader)
    channel_end = reader.pos
    if require_stock and not stock:
        raise ValueError("Pro XD addition requires the verified original stock donor payload")
    stripped = archive[:child_start] + archive[reader.pos:]
    parent, _ = _pro_empty_serial_parent(_device_document(stripped, "Pro"))
    child = _device_node(child_name, driver, "CDevDll", driver_path=driver_path, parent_path=(parent_name,), channels=channels)
    child["channel_count"] = count
    if unsupported:
        child["channels_status"] = "partial" if channels else "unsupported"
        child["unsupported_channels"] = unsupported
    parent["children"] = [child]
    return parent, stripped, (channel_start, channel_end)


def _device_document(archive: bytes, family: str):
    if family not in DOCUMENT_PREFIX:
        raise ValueError("Unsupported device archive family")
    reader = Reader(archive)
    _expect_bytes(reader, DOCUMENT_PREFIX[family], f"{family} device document header")
    if _wide_text(reader) != DOCUMENT_NAME:
        raise ValueError("Unrecognized device document name")
    return reader


def parse_wnd_device(archive: bytes, family: str):
    """Return only devices whose record boundaries and owning relationships were verified."""
    reader = _device_document(archive, family)
    if archive[reader.pos:] == EMPTY_LIST:
        return []
    if family == "Stu":
        if archive.startswith(SERIAL_PARENT_TAG, reader.pos):
            node, _ = _stu_serial_parent(reader)
            return [node]
        if archive.startswith(ETHERNET_PARENT_TAG, reader.pos):
            return [_stu_ethernet_parent(reader)]
    else:
        if archive.startswith(SERIAL_PARENT_TAG, reader.pos):
            serial_position = reader.pos
            _pro_serial_identity(reader)
            child_list_offset = reader.pos + len(PRO_SERIAL_BEFORE_CHILDREN)
            if archive.startswith(PRO_XD_CHILD_TAG, child_list_offset):
                node, _, _ = _pro_serial_with_xd(archive)
            else:
                reader.pos = serial_position
                node, _ = _pro_empty_serial_parent(reader)
            return [node]
        if len(archive) == PRO_SIMULATOR_BYTES and hashlib.sha256(archive).hexdigest() in PRO_SIMULATOR_SHA256:
            return [_pro_oem_simulator(reader)]
    raise ValueError(f"Unrecognized {family} populated device archive")


def _canonical_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


@contextmanager
def new_device_output(output, suffix):
    """Reserve a new output directory and clear it only if it stays empty on failure."""
    output = Path(output).absolute()
    directory = output.parent
    if output.suffix.lower() != suffix or not directory.parent.is_dir():
        raise ValueError(f"A new {suffix} file in a new output directory with an existing parent is required")
    for ancestor in output.parents:
        try:
            entry = ancestor.lstat()
        except FileNotFoundError:
            if ancestor != directory:
                raise
            continue
        if stat.S_ISLNK(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Linked device output paths are unsupported")
    if directory.exists():
        raise FileExistsError("Device output directory must be new")
    directory.mkdir()
    try:
        yield output
    except BaseException:
        try:
            directory.rmdir()
        except OSError:
            pass
        raise


def wnd_device_table_sha256(table):
    """Hash complete schema and rows, preserving row multiplicity and field order."""
    canonical = dict(table, rows=sorted(table["rows"], key=_canonical_json))
    if "indexes" in canonical:
        canonical["indexes"] = sorted(canonical["indexes"], key=_canonical_json)
    return hashlib.sha256(_canonical_json(canonical).encode("ascii")).hexdigest()


def _serial_baud_replacement(old_blob, family):
    plain = native.archive(old_blob)
    parse_parent = _stu_serial_parent if family == "Stu" else _pro_empty_serial_parent
    parent, baud_offset = parse_parent(_device_document(plain, family))
    next_rate, next_code = next((rate, code) for code, rate in SERIAL_BAUD_RATES.items()
                               if rate != parent["properties"]["baud_rate"])
    new_plain = plain[:baud_offset] + struct.pack("<I", next_code) + plain[baud_offset + 4:]
    new_blob = native.wrap_like(old_blob, new_plain)
    if native.archive(new_blob) != new_plain:
        raise ValueError("Serial baud archive wrapping did not roundtrip")
    return parent, next_rate, new_blob


def stage_stu_serial_baud_rate(data, operation, family):
    """Change only the one proved baud field in an in-memory candidate."""
    if family != "Stu":
        raise ValueError("Stu serial baud editing requires a Stu project")
    required = {"wnd_device_table_sha256", "window_id", "device_path", "before", "after"}
    if not isinstance(operation, dict) or operation.keys() != required:
        raise ValueError("Stu serial baud edit requires wnd_device_table_sha256, window_id, device_path, before and after")
    requested_sha = operation["wnd_device_table_sha256"]
    rates = SERIAL_BAUD_RATES.values()
    before, after = operation["before"], operation["after"]
    if (not isinstance(requested_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", requested_sha)
            or type(operation["window_id"]) is not int or operation["window_id"] != 1
            or type(before) is not int or type(after) is not int or before not in rates or after not in rates or before == after):
        raise ValueError("Stu serial baud edit requires a table SHA-256, window ID 1 and a 9600/19200 change")
    table = data.get("WndDevice")
    if table is None or wnd_device_table_sha256(table) != requested_sha.lower():
        raise ValueError("WndDevice table SHA256 mismatch")
    rows = table["rows"]
    if len(rows) != 1 or rows[0]["iWndDevID"] != operation["window_id"] or rows[0]["iDeleteFlag"] not in (None, 0):
        raise ValueError("Stu serial baud edit requires the sole current native device window")
    for name in ("DDEConnection", "DDEConnectionPoint"):
        if name not in data or data[name]["rows"]:
            raise ValueError("Stu serial baud edit requires empty original DDE tables")
    row, = rows
    old_blob = row["lbObjects"]
    parent, next_rate, new_blob = _serial_baud_replacement(old_blob, family)
    if parent["path"] != operation["device_path"] or parent["properties"]["baud_rate"] != before or next_rate != after:
        raise ValueError("Stu serial parent path or baud preimage differs")
    row["lbObjects"] = new_blob
    return {
        "window_id": row["iWndDevID"],
        "window_name": row["strWndDevName"],
        "device_path": parent["path"],
        "before": before,
        "after": after,
        "before_table_sha256": requested_sha.lower(),
        "after_table_sha256": wnd_device_table_sha256(table),
        "before_blob_sha256": hashlib.sha256(native.binary(old_blob)).hexdigest(),
        "after_blob_sha256": hashlib.sha256(native.binary(new_blob)).hexdigest(),
    }


def _pro_default_serial_archive(old_blob):
    plain = native.archive(old_blob)
    reader = _device_document(plain, "Pro")
    if plain[reader.pos:] != EMPTY_LIST:
        raise ValueError("Pro default serial addition requires a verified empty device archive")
    new_plain = (plain[:reader.pos] + SERIAL_PARENT_TAG + write_cstring(PRO_DEFAULT_SERIAL_NAME)
                 + write_cstring(PRO_SERIAL_DRIVER_KEY) + PRO_EMPTY_SERIAL_BEFORE_BAUD
                 + struct.pack("<2I", 6, 1) + SERIAL_PARENT_TRAILER)
    new_blob = native.wrap_like(old_blob, new_plain)
    if native.archive(new_blob) != new_plain:
        raise ValueError("Pro serial archive wrapping did not roundtrip")
    parent, = parse_wnd_device(new_plain, "Pro")
    return parent, new_blob


def _pro_xd_default_archive(old_blob, donor_blob):
    donor_archive = native.archive(donor_blob)
    parent, stripped, _ = _pro_serial_with_xd(donor_archive, require_stock=True)
    if native.archive(old_blob) != stripped:
        raise ValueError("Pro XD donor differs from the current parent beyond the verified child insertion")
    new_blob = native.wrap_like(old_blob, donor_archive)
    if native.archive(new_blob) != donor_archive:
        raise ValueError("Pro XD archive wrapping did not roundtrip")
    return parent, new_blob


def _pro_xd_channel_archive(old_blob, raw_csv, objdata):
    plain = native.archive(old_blob)
    parent, _, (start, end) = _pro_serial_with_xd(plain)
    child, = parent["children"]
    identities = [(row["id"], row["name"], row["kind"]) for row in native.variables(native.archive(objdata))]
    _verify_channel_bindings(child, set(identities))
    if child["channels_status"] != "recognized":
        raise ValueError("Current Pro XD channels or bindings cannot be proven before import")
    new_tables, count = serialize_oem_channels(plain[start:end], raw_csv, child, identities)
    new_plain = plain[:start] + new_tables + plain[end:]
    if new_plain == plain:
        raise ValueError("Pro XD channel import would not change the device archive")
    new_blob = native.wrap_like(old_blob, new_plain)
    if native.archive(new_blob) != new_plain:
        raise ValueError("Pro XD channels did not roundtrip through the archive envelope")
    updated_parent, _, _ = _pro_serial_with_xd(new_plain)
    updated_child, = updated_parent["children"]
    _verify_channel_bindings(updated_child, set(identities))
    if updated_child["channels_status"] != "recognized" or updated_child["channel_count"] != count:
        raise ValueError("Pro XD channel postimage does not preserve the verified binding contract")
    return updated_child, new_blob


def stage_pro_serial_parent(data, operation, family, version, *, donor_blob=None, csv_payload=None):
    """Stage the observed default or baud change without touching other records."""
    if family != "Pro" or version != PRO_SERIAL_FACTORY_VERSION:
        raise ValueError(f"Pro serial editing requires the verified {PRO_SERIAL_FACTORY_VERSION} archive profile")
    required = {"wnd_device_table_sha256", "window_id", "device_path", "operation"}
    if not isinstance(operation, dict):
        raise ValueError("Pro serial edit requires a standalone operation")
    action = operation.get("operation")
    if action == "set-baud":
        required |= {"before", "after"}
    elif action == "add-xd-default":
        required.add("donor")
    elif action == "import-xd-channels":
        required.add("csv")
    if operation.keys() != required or action not in ("add-default", "set-baud", "add-xd-default", "import-xd-channels"):
        raise ValueError("Pro device edit requires a verified operation, wnd_device_table_sha256, window_id and device_path")
    requested_sha = operation["wnd_device_table_sha256"]
    path = operation["device_path"]
    if (not isinstance(requested_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", requested_sha)
            or type(operation["window_id"]) is not int or operation["window_id"] != 1
            or not isinstance(path, list) or len(path) != (2 if action == "import-xd-channels" else 1)
            or not all(isinstance(part, str) for part in path)
            or (action == "add-default" and path != [PRO_DEFAULT_SERIAL_NAME])):
        raise ValueError("Pro serial editing requires table SHA-256, window ID 1 and the verified device path")
    table = data.get("WndDevice")
    if table is None or wnd_device_table_sha256(table) != requested_sha.lower():
        raise ValueError("WndDevice table SHA256 mismatch")
    rows = table["rows"]
    if (len(rows) != 1 or rows[0]["iWndDevID"] != operation["window_id"]
            or rows[0]["iDeleteFlag"] not in (None, 0) or rows[0]["iCompileFlag"] != 1):
        raise ValueError("Pro serial editing requires the sole current compiled device window")
    for name in ("DDEConnection", "DDEConnectionPoint"):
        if name not in data or data[name]["rows"]:
            raise ValueError("Pro serial editing requires empty original DDE tables")
    row, = rows
    old_blob = row["lbObjects"]
    change = {}
    if action == "add-default":
        parent, new_blob = _pro_default_serial_archive(old_blob)
    elif action == "add-xd-default":
        if donor_blob is None:
            raise ValueError("Pro XD default addition requires an independently validated native donor")
        parent, new_blob = _pro_xd_default_archive(old_blob, donor_blob)
        if parent["path"] != path:
            raise ValueError("Pro serial parent path differs")
    elif action == "import-xd-channels":
        if csv_payload is None:
            raise ValueError("Pro XD import requires an independently validated OEM CSV")
        objdata, = (entry["lbContext"] for entry in data["System"]["rows"] if entry["strName"] == "ObjData")
        parent, new_blob = _pro_xd_channel_archive(old_blob, csv_payload, objdata)
        if parent["path"] != path:
            raise ValueError("Pro XD child path differs")
        change = {"channel_count": parent["channel_count"], "csv_sha256": hashlib.sha256(csv_payload).hexdigest()}
    else:
        before, after = operation["before"], operation["after"]
        parent, next_rate, new_blob = _serial_baud_replacement(old_blob, family)
        if (type(before) is not int or type(after) is not int or before != parent["properties"]["baud_rate"]
                or after != next_rate or path != parent["path"]):
            raise ValueError("Pro serial parent path or baud preimage differs; only 9600/19200 transitions are verified")
        change = {"before": before, "after": after}
    row["lbObjects"] = new_blob
    return {
        "operation": action,
        "window_id": row["iWndDevID"],
        "window_name": row["strWndDevName"],
        "device_path": parent["path"],
        "before_table_sha256": requested_sha.lower(),
        "after_table_sha256": wnd_device_table_sha256(table),
        "before_blob_sha256": hashlib.sha256(native.binary(old_blob)).hexdigest(),
        "after_blob_sha256": hashlib.sha256(native.binary(new_blob)).hexdigest(),
        **change,
    }


def _walk_devices(devices):
    for device in devices:
        yield device
        yield from _walk_devices(device["children"])


def _device_variable_identities(data):
    try:
        row, = (row for row in data["System"]["rows"] if row["strName"] == "ObjData")
        variables = native.variables(native.archive(row["lbContext"]))
        return {(row["id"], row["name"], row["kind"]) for row in variables}
    except (ValueError, TypeError, KeyError, struct.error):
        return set()


def _verify_channel_bindings(device, identities):
    channels = []
    for channel in device["channels"]:
        identity = (channel["variable_id"], channel["variable_name"], channel["native_variable_type"])
        if channel["variable_id"] is None or identity in identities:
            channels.append(channel)
        else:
            device.setdefault("unsupported_channels", []).append({
                "channel_index": channel["channel_index"], "reason": "XD binding identity differs from current ObjData",
            })
    device["channels"] = channels
    if device.get("unsupported_channels"):
        device["channels_status"] = "partial" if channels else "unsupported"


def inspect_devices(data, family):
    """Inventory live WndDevice rows. Unknown archives and channel data remain explicit."""
    windows = []
    unsupported_windows = []
    unsupported_channels = []
    table = data.get("WndDevice")
    identities = None
    for index, row in enumerate(table["rows"] if table is not None else []):
        window = {
            "row_index": index,
            "window_id": row.get("iWndDevID"),
            "window_name": row.get("strWndDevName"),
            "archive_sha256": None,
            "blob_sha256": None,
            "devices": [],
        }
        try:
            blob = native.binary(row.get("lbObjects"))
            window["blob_sha256"] = hashlib.sha256(blob).hexdigest()
            archive = native.archive(row["lbObjects"])
            window["archive_sha256"] = hashlib.sha256(archive).hexdigest()
            if row.get("iDeleteFlag") not in (None, 0):
                raise ValueError("Device window is marked deleted")
            window["devices"] = parse_wnd_device(archive, family)
        except (ValueError, TypeError, KeyError, struct.error) as error:
            window["status"] = "unsupported"
            unsupported_windows.append({"row_index": index, "window_id": window["window_id"], "reason": str(error)})
        else:
            incomplete = False
            for device in _walk_devices(window["devices"]):
                if any(channel["variable_id"] is not None for channel in device["channels"]):
                    if identities is None:
                        identities = _device_variable_identities(data)
                    _verify_channel_bindings(device, identities)
                if device["channels_status"] != "recognized":
                    incomplete = True
                    unread = {"row_index": index, "window_id": window["window_id"], "device_path": device["path"]}
                    if device.get("unsupported_channels"):
                        unread["channels"] = device["unsupported_channels"]
                    unsupported_channels.append(unread)
            window["status"] = "partial" if incomplete else "recognized" if window["devices"] else "empty"
        windows.append(window)
    return {
        "table_present": table is not None,
        "wnd_device_table_sha256": wnd_device_table_sha256(table) if table is not None else None,
        "windows": windows,
        "unsupported_windows": unsupported_windows,
        "unsupported_channels": unsupported_channels,
        "complete": table is not None and not (unsupported_windows or unsupported_channels),
    }


def _csv_cell(value):
    if isinstance(value, str) and (value.startswith(("\t", "\r", "\n"))
                                  or value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))):
        return "'" + value
    return value


def export_device_channels(report, output):
    """Write a new spreadsheet-safe CSV of recognized channels, with unknowns in the JSON report."""
    output = Path(output)
    rows = []
    for window in report["windows"]:
        for device in _walk_devices(window["devices"]):
            if device["channels_status"] not in ("recognized", "partial"):
                continue
            for channel in device["channels"]:
                row = {field: channel.get(field) for field in CSV_FIELDS}
                row.update({"window_id": window["window_id"],
                            "parent_path": json.dumps(device["parent_path"], ensure_ascii=False),
                            "device_path": json.dumps(device["path"], ensure_ascii=False),
                            "driver_key": device["driver_key"], "driver_path": device["driver_path"]})
                rows.append({name: _csv_cell(value) for name, value in row.items()})
    with TemporaryDirectory(prefix=".mcgs-device-export-", dir=output.parent) as directory:
        candidate = Path(directory) / output.name
        with candidate.open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, quoting=csv.QUOTE_ALL)
            writer.writeheader()
            writer.writerows(rows)
        if os.name == "nt":
            candidate.rename(output)
        else:
            os.link(candidate, output)
    return {"path": str(output), "channel_rows": len(rows), "complete": report["complete"]}


if __name__ == "__main__":
    # Private database worker handshake. Input BLOBs are sent over stdin.
    request = json.load(sys.stdin)
    action = request["action"]
    if action == "replace-stu-serial-baud":
        _, _, expected = _serial_baud_replacement(request["before"], "Stu")
    elif action == "add-pro-default-serial":
        _, expected = _pro_default_serial_archive(request["before"])
    elif action == "replace-pro-serial-baud":
        _, _, expected = _serial_baud_replacement(request["before"], "Pro")
    elif action == "add-pro-default-xd":
        _, expected = _pro_xd_default_archive(request["before"], request["after"])
    elif action == "replace-pro-xd-channels":
        _, expected = _pro_xd_channel_archive(request["before"], native.binary(request["csv"]), request["objdata"])
    else:
        raise ValueError("Unsupported guarded device database action")
    if native.binary(expected) != native.binary(request["after"]):
        raise ValueError("Device database update is outside the verified archive transition")
    print(f"verified-{action}")
