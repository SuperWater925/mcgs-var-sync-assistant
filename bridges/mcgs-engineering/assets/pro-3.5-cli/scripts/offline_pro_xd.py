"""Read the Pro XD serial channel tables observed in original saved fixtures."""
from __future__ import annotations

import csv
from hashlib import sha256
from io import StringIO
from pathlib import PureWindowsPath
import re
from struct import pack, unpack

from mcs_window_archive import Reader, write_cstring


_STATUS_PREFIX_SHA256 = "9bc6eba01cdddfb477ec897177d455a139bf531fa4aaa532fc000b70aec5e159"
_DRIVER_PREFIX_SHA256 = "724a854621383c50c2089724efe437275afc59301fbd182ca3c6e46d49dbbdea"
_DRIVER_SUFFIX = bytes.fromhex("7800000078000000780000007800")
_STOCK_CHANNELS_SHA256 = "0daa9ed236282bc2129055ba569367baf866bbbfe837c40821db671625adffe9"
_UNBOUND = 0xffffffff
# XD 7.009 documents decimal M and D addresses through 20479. A 32-bit
# D value needs the following register as well.
_MD_ADDRESSES = range(20480)
_D_32BIT_STARTS = range(20479)
# Original CSV labels paired with the complete fields following the address.
_CHANNEL_PROFILES = {
    (0, 0, 20, 0, 0, 0, 1): ("M继电器", "NULL", "INTEGER", {0: _MD_ADDRESSES, 2: _MD_ADDRESSES}),
    (0, 0, 20, 0, 0, 2, 1): ("Y继电器", "NULL", "INTEGER", {2: (27,)}),
    (2, 0, 0, 0, 0, 14, 2): ("D寄存器", "通道的第00位", "INTEGER", {2: _MD_ADDRESSES}),
    (2, 0, 84, 0, 0, 14, 2): ("D寄存器", "16位 有符号二进制", "SINGLE", {2: _MD_ADDRESSES}),
    (2, 0, 89, 0, 0, 14, 2): ("D寄存器", "32位 浮点数", "SINGLE", {2: _D_32BIT_STARTS}),
    (2, 0, 87, 0, 0, 14, 2): ("D寄存器", "32位 有符号二进制", "SINGLE", {2: _D_32BIT_STARTS}),
}
# Y27 uses a separate native address. Only the original pair is verified.
_Y_ADDRESS = (24599, 27)
_OEM_COLUMNS = (
    "通道号", "变量名", "变量类型", "通道名称", "读写类型", "寄存器名称", "数据类型",
    "寄存器地址", "地址偏移", "通道采集频次", "通道处理",
)


def _binding(reader):
    values = [reader.cstring() for _ in range(4)]
    if any(not wide or "\0" in value for value, _, wide in values):
        raise ValueError("Unrecognized XD binding archive text")
    channel_name, variable_name, extra_name, extra_text = [str(value[0]) for value in values]
    variable_id, variable_type, reserved, flag = unpack("<4I", reader.take(16))
    if (not channel_name or extra_name or extra_text or reserved != _UNBOUND or flag != 1 or reader.u8() != 0
            or (variable_id == _UNBOUND) != (not variable_name)):
        raise ValueError("Unrecognized XD channel binding fields")
    return channel_name, variable_name, variable_id, variable_type


def _driver_descriptor(reader):
    words = unpack("<7I", reader.take(28))
    name_length = reader.u32()
    channel_name = reader.take(name_length).decode("gbk")
    address_flags, mirrored_address = unpack("<2I", reader.take(8))
    if not channel_name.strip() or "\0" in channel_name:
        raise ValueError("XD driver channel name is invalid")
    return channel_name, words, address_flags, mirrored_address


def _channel_table_parts(reader):
    status_prefix = reader.take(50)
    if sha256(status_prefix).hexdigest() != _STATUS_PREFIX_SHA256:
        raise ValueError("Unrecognized XD communication-status archive prefix")
    binding_count = reader.count_extent(reader.u32(), 33, "XD binding")
    bindings = [_binding(reader) for _ in range(binding_count)]
    payload, _ = reader.byte_array()
    return status_prefix, bindings, payload


def read_channel_tables(reader):
    """Read bounded register and binding records. Preserve unsupported rows separately."""
    start = reader.pos
    _, bindings, payload = _channel_table_parts(reader)
    stock = sha256(reader.data[start:reader.pos]).hexdigest() == _STOCK_CHANNELS_SHA256
    driver = Reader(payload)
    if sha256(driver.take(64)).hexdigest() != _DRIVER_PREFIX_SHA256:
        raise ValueError("Unrecognized XD driver data header")
    driver_count = driver.count_extent(driver.u32(), 41, "XD driver channel")
    descriptors = [_driver_descriptor(driver) for _ in range(driver_count)]
    if driver.take(len(_DRIVER_SUFFIX)) != _DRIVER_SUFFIX or driver.pos != len(payload):
        raise ValueError("Unrecognized XD driver data tail")
    if stock and not bindings:
        bindings = [(name, "", _UNBOUND, 1) for name, _, _, _ in descriptors]
    if len(bindings) != driver_count:
        raise ValueError("XD archived binding and driver channel counts differ")
    channels, unsupported = [], []
    for index, (descriptor, binding) in enumerate(zip(descriptors, bindings, strict=True)):
        label, words, address_flags, displayed_address = descriptor
        bound_label, variable, variable_id, variable_type = binding
        access, register, address, data_type, interval, offset, reserved = words
        if label != bound_label:
            raise ValueError("XD channel identity differs between binding and driver tables")
        profile = _CHANNEL_PROFILES.get((register, data_type, interval, offset, reserved, address_flags, variable_type))
        if profile is None or access not in profile[3]:
            unsupported.append({"channel_index": index, "reason": "Unrecognized XD channel register, type or access layout"})
            continue
        register_name, data_type_text, variable_type_text, allowed_addresses = profile
        if register_name == "Y继电器":
            if (address, displayed_address) != _Y_ADDRESS:
                unsupported.append({"channel_index": index, "reason": "Unverified XD Y relay address pair"})
                continue
        elif address != displayed_address:
            raise ValueError("XD driver mirrored address differs")
        elif displayed_address not in allowed_addresses[access]:
            unsupported.append({"channel_index": index, "reason": "XD channel address is outside the verified range"})
            continue
        channels.append({
            "channel_index": index, "channel_name": label, "variable_name": variable,
            "variable_id": None if variable_id == _UNBOUND else variable_id,
            "variable_type": variable_type_text, "native_variable_type": variable_type,
            "access": "只读" if access == 0 else "读写", "register_name": register_name,
            "address": str(displayed_address), "data_type": data_type_text, "channel_processing": "",
        })
    return driver_count, channels, unsupported, stock


def _oem_channel_rows(raw, device):
    try:
        rows = list(csv.reader(StringIO(raw.decode("gbk"), newline=""), strict=True))
    except (UnicodeError, csv.Error) as error:
        raise ValueError("Malformed original XD GBK CSV") from error
    if len(rows) < 6 or any(len(line) != 1 or ":" not in line[0] for line in rows[:4]):
        raise ValueError("Expected original XD device CSV with four metadata rows")
    metadata = dict(row[0].split(":", 1) for row in rows[:4])
    if (metadata.keys() != {"组态设备名称", "驱动库文件路径", "驱动构件名称", "驱动构件版本"}
            or metadata["组态设备名称"] != device["name"] or metadata["驱动构件名称"] != device["driver_key"]
            or PureWindowsPath(metadata["驱动库文件路径"]) != PureWindowsPath(device["driver_path"])
            or metadata["驱动构件版本"] != "7.009" or tuple(rows[4]) != _OEM_COLUMNS):
        raise ValueError("XD device CSV identity, driver version or column schema differs")
    return rows[5:]


def serialize_oem_channels(current, raw_csv, device, identities):
    """Rebuild the two known channel record lists from original XD CSV fields."""
    rows = _oem_channel_rows(raw_csv, device)
    status_prefix, _, old_payload = _channel_table_parts(Reader(current))
    driver_prefix = old_payload[:64]
    if sha256(driver_prefix).hexdigest() != _DRIVER_PREFIX_SHA256:
        raise ValueError("Unrecognized XD driver data header")
    variables = {}
    for variable_id, name, kind in identities:
        variables.setdefault(name, []).append((variable_id, kind))
    bindings = bytearray()
    descriptors = bytearray()
    used_names = set()
    used_addresses = set()
    for index, row in enumerate(rows):
        if len(row) != len(_OEM_COLUMNS) or row[0] != str(index):
            raise ValueError(f"XD device CSV row {index} has unexpected columns or order")
        _, variable_name, variable_type, channel_name, access_text, register_name, data_type, address_text, offset, frequency, processing = row
        if not channel_name.strip() or any("\0" in value or "\r" in value or "\n" in value for value in row):
            raise ValueError(f"XD device CSV row {index} contains invalid archive text")
        access = {"只读": 0, "读写": 2}.get(access_text)
        matches = [(signature, labels[3][access]) for signature, labels in _CHANNEL_PROFILES.items()
                   if labels[:3] == (register_name, data_type, variable_type) and access in labels[3]]
        if len(matches) != 1 or offset or frequency != "1" or processing:
            raise ValueError(f"XD device CSV row {index} uses an unverified register, type, access or processing layout")
        if not re.fullmatch(r"0|[1-9][0-9]{0,9}", address_text) or int(address_text) > 0xffffffff:
            raise ValueError(f"XD device CSV row {index} has an invalid native address")
        signature, verified_addresses = matches[0]
        address = int(address_text)
        if address not in verified_addresses:
            raise ValueError(f"XD device CSV row {index} uses an unverified address for this register, type and access")
        name_key = channel_name.casefold()
        address_key = (register_name, data_type, address)
        if name_key in used_names or address_key in used_addresses:
            raise ValueError(f"XD device CSV row {index} duplicates a channel name or address")
        used_names.add(name_key)
        used_addresses.add(address_key)
        register, data_code, interval, driver_offset, reserved, address_flags, native_variable_type = signature
        if variable_name:
            selected = variables.get(variable_name, [])
            if len(selected) != 1 or selected[0][1] != native_variable_type:
                raise ValueError(f"XD device CSV row {index} binding is absent, ambiguous or has a different type in ObjData")
            variable_id = selected[0][0]
            if not 0 <= variable_id < _UNBOUND:
                raise ValueError(f"XD device CSV row {index} binding ID is outside the native representation")
        elif native_variable_type == 1:
            variable_id = _UNBOUND
        else:
            raise ValueError(f"XD device CSV row {index} has an unverified unbound channel type")
        wire_address = _Y_ADDRESS[0] if register_name == "Y继电器" else address
        bindings.extend(write_cstring(channel_name) + write_cstring(variable_name) + write_cstring("") + write_cstring(""))
        bindings.extend(pack("<4IB", variable_id, native_variable_type, _UNBOUND, 1, 0))
        encoded_name = channel_name.encode("gbk")
        descriptors.extend(pack("<8I", access, register, wire_address, data_code, interval, driver_offset, reserved, len(encoded_name)))
        descriptors.extend(encoded_name + pack("<2I", address_flags, address))
    driver_payload = driver_prefix + pack("<I", len(rows)) + descriptors + _DRIVER_SUFFIX
    if len(driver_payload) >= 0xffff:
        raise ValueError("XD device CSV exceeds the verified 16-bit driver table envelope")
    return status_prefix + pack("<I", len(rows)) + bindings + pack("<H", len(driver_payload)) + driver_payload, len(rows)
