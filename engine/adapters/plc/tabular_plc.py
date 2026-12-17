"""Offline tag lists. Read cached cell values only, never evaluate Excel code.

Modbus input is one-based unless plc_filter.modbus_zero_based is true. Output
references are always one-based. Offsets are zero-based bytes within an area.
Vendor-specific paths without a known memory layout retain their spelling
and have no fabricated offsets. X/Y are octal on FX/iQ-F and Xinje, hex on Q.
"""
from __future__ import annotations

import csv
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
import re
from unicodedata import normalize
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

from engine.core.comments import normalize_comment
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, SyncPlan
from .base import IPlcSourceAdapter, PlcCapabilities
from .variable_comments import comment_languages, localized_comment


_XLSX = (".xlsx", ".xlsm")
_TABLE_EXTENSIONS = (".csv", ".tsv", ".txt", *_XLSX)


def guard_address_changes(plan: SyncPlan, baseline_tags: Iterable[CanonicalTagIR]) -> SyncPlan:
    """Protect compound relocations after build_plan for both generic adapters.

    A move combined with a different type or large order change can miss the
    rename threshold when no HMI snapshot exists. Keep the engine's DELETE and
    ADD actions but require review of both. Never modify the input plan.
    """
    prior = {(t.platform, t.symbolic_path.casefold()): t for t in baseline_tags
             if t.platform in {"tabular_plc", "codesys_plcopen"} and t.symbolic_path}
    moves = {}
    for item in plan.items:
        new = item.new_tag
        if not new or item.action not in (DiffAction.ADD, DiffAction.RENAME_CANDIDATE, DiffAction.CONFLICT_HMI_DRIFT):
            continue
        old = prior.get((new.platform, new.symbolic_path.casefold()))
        if old and (old.logical_address or new.logical_address) and old.normalized_key != new.normalized_key:
            reason = (f"同名点位的地址或寻址参数变更，需核对 "
                      f"{old.logical_address or old.symbolic_path} → {new.logical_address or new.symbolic_path}")
            moves[old.normalized_key] = moves[new.normalized_key] = reason
    items = []
    for item in plan.items:
        tag = item.new_tag or item.old_tag
        if tag and tag.normalized_key in moves and item.execution_tier == "auto_apply":
            item = replace(item, execution_tier="require_confirm", reason=moves[tag.normalized_key])
        items.append(item)
    return replace(plan, items=items)


def source_stamp(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat().replace("+00:00", "Z")


def read_xml(data: bytes) -> ET.Element:
    # Include UTF-16 encodings. Neither format requires DTDs or entity declarations.
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", data.replace(b"\0", b""), re.I):
        raise ValueError("XML DTD/entity declarations are not supported")
    try:
        return ET.fromstring(data)
    except (LookupError, ET.ParseError) as exc:
        raise ValueError(f"Invalid XML: {exc}") from exc


def _token(value: str) -> str:
    return re.sub(r"[\s_/\\\-.:()+&]+", "", normalize("NFKC", value).strip().casefold())


_TYPES = {
    "Bool": "BOOL BOOLEAN BIT BOOL1 BIT1 COIL 1BIT 布尔 布尔型 布尔量 开关 开关量 二进制 位 位变量 位型 逻辑型",
    "Int8": "SINT INT8 INT8_T SBYTE I8 S8 8位有符号 有符号字节",
    "UInt8": "USINT UINT8 UINT8_T U8 8位无符号 无符号字节",
    "Int16": ("INT INT16 INT16_T SHORT INTEGER SIGNED SIGNEDINT SHORTINT I16 S16 16BITSIGNED "
              "整数 整型 有符号整数 有符号 短整型 16位整型 16位整数 16位有符号 有符号16位 有符号短整型"),
    "UInt16": ("UINT UINT16 UINT16_T USHORT UNSIGNED UNSIGNEDINT UNSIGNEDSHORT U16 16BITUNSIGNED "
               "无符号整数 无符号 无符号整型 16位无符号 无符号16位 无符号短整型"),
    "Int32": ("DINT INT32 INT32_T LONG LONGINT SIGNEDLONG I32 S32 32BITSIGNED "
              "长整数 长整型 长整 32位整型 32位整数 32位有符号 有符号32位"),
    "UInt32": ("UDINT UINT32 UINT32_T ULONG UNSIGNEDLONG U32 32BITUNSIGNED 无符号长整数 "
               "无符号长整型 32位无符号 无符号32位"),
    "Int64": "LINT INT64 INT64_T LONGLONG I64 S64 64位整数 64位有符号 有符号64位",
    "UInt64": "ULINT UINT64 UINT64_T LWORD ULONGLONG U64 64位无符号 无符号64位 长字",
    "Float32": ("REAL REAL32 FLOAT FLOAT32 SINGLE IEEE754 IEEE754FLOAT F32 FP32 FLOATINGPOINT 32BITFLOAT "
                "浮点 浮点数 浮点型 单精度 单精度浮点数 单精度浮点 32位浮点 32位浮点数 32位浮点型 实数"),
    "Float64": ("LREAL REAL64 DOUBLE DOUBLEPRECISION FLOAT64 F64 FP64 64BITFLOAT 64BITDOUBLE "
                "双精度 双精度浮点数 双精度浮点 64位浮点 64位浮点数 64位浮点型"),
    "Byte": "BYTE 字节", "Word": "WORD WORD16 字 字型", "DWord": "DWORD WORD32 双字 双字型",
    "Time": "TIME LTIME TOD TIME_OF_DAY LTOD LTIME_OF_DAY",
    "Date": "DATE LDATE", "DateTime": "DATE_AND_TIME DATETIME DT DTL LDT LDATE_AND_TIME",
}
_TYPE_MAP = {_token(a): canonical for canonical, aliases in _TYPES.items() for a in aliases.split()}
for _bits in (8, 16, 32, 64):
    for _sign, _kind in (("signed", "Int"), ("unsigned", "UInt")):
        for _alias in (f"{_sign}{_bits}bit", f"{_bits}bit{_sign}", f"{_sign}int{_bits}"):
            _TYPE_MAP[_alias] = _kind + str(_bits)
            _TYPE_MAP[_alias + "integer"] = _kind + str(_bits)
            _TYPE_MAP[_alias + "int"] = _kind + str(_bits)


def type_info(text: str) -> tuple[str, int | None, int | None]:
    """Return canonical type, MCGS kind and declared string capacity."""
    name = re.sub(r"\s+", "", normalize("NFKC", text).upper())
    string = re.fullmatch(r"(W?STRING|W?CHAR|W?STR|ASCII|TEXT|VARCHAR|NVARCHAR|字符串型?|宽字符串|文本|字符)"
                          r"(?:\[(\d+)\]|\((\d+)\))?", name)
    if string:
        base, square, paren = string.groups()
        size = int(square or paren) if square or paren else (1 if base in ("CHAR", "WCHAR", "字符") else None)
        if size is not None and not 1 <= size <= 2**31 - 1:
            return "Unknown", None, None
        return ("WString" if base.startswith(("W", "宽", "NVARCHAR")) else "String"), 3, size
    key = re.sub(r"((?:无|有)符号\d+位|\d+位(?:无|有)符号)(?:整型|整数|数|整)?$", r"\1", _token(name))
    if width := re.fullmatch(r"(u?int|float|real)(8|16|32|64)(?:bits?|位)", key):
        key = width[1] + width[2]
    kind = _TYPE_MAP.get(key)
    if kind is None:
        return "Unknown", None, None
    return kind, 1 if kind == "Bool" else 2, None


def access_mode(value: str | int, default: str = "RW") -> str:
    """Use the IEC symbol access bit mask (read=1, write=2) for numeric exports."""
    if re.fullmatch(r"-\d+", str(value).strip()):
        raise ValueError(f"Invalid access: {value!r}")
    key = _token("" if value is None else str(value)).replace("|", "")
    if not key:
        return default
    if mask := re.fullmatch(r"(?:0x)?0*([0-3])", str(value).strip(), re.I):
        return ("NONE", "RO", "WO", "RW")[int(mask[1])]
    for mode, aliases in (
        ("RW", ("rw", "wr", "readwrite", "readandwrite", "writeread", "public", "all", "full",
                "fullaccess", "fullcontrol", "allaccess", "readwriteaccess", "readwriterw", "rwreadwrite",
                "读写", "读写rw", "rw读写", "可读写", "可读可写", "读写均可", "全权限", "完全访问", "双向")),
        ("RO", ("ro", "r", "read", "readonly", "readaccess", "readonlyro", "只读", "读", "仅读", "仅读",
                "可读", "只读型", "只读r", "只读ro", "ro只读")),
        ("WO", ("wo", "w", "write", "writeonly", "writeaccess", "writeonlywo", "只写", "写", "仅写",
                "可写", "只写型", "只写w", "只写wo", "wo只写")),
        ("NONE", ("none", "noaccess", "denied", "private", "disabled", "禁止", "不可访问", "无", "不可读写")),
    ):
        if key in aliases:
            return mode
    raise ValueError(f"Invalid access: {value!r}")


_BRANDS = {
    "siemens": ("siemens", "西门子", "simatic", "s7200", "s7300", "s7400", "s71200", "s71500",
                "200smart", "smart200", "1200", "1500"),
    "mitsubishi": ("mitsubishi", "三菱", "fx", "iqr", "iqf", "melsec"),
    "xinje": ("xinje", "信捷"),
    "modbus": ("modbus", "莫德巴斯"),
    "codesys": ("codesys", "iec61131", "plcopen"),
    "omron": ("omron", "欧姆龙", "欧母龙"),
    "delta": ("delta", "台达", "dvp"),
    "inovance": ("inovance", "汇川", "h5u", "h3u", "easy", "am600", "ac800"),
    "ab": ("allenbradley", "rockwell", "罗克韦尔", "controllogix", "compactlogix", "abplc",
           "abcompactlogix", "abcontrollogix", "abmicro", "micrologix", "micro800", "studio5000"),
    "panasonic": ("panasonic", "松下", "nais"),
    "schneider": ("schneider", "施耐德", "modicon", "莫迪康"),
}


def _vendor(value: str) -> str:
    key = _token(value)
    if not key:
        return ""
    for family, names in _BRANDS.items():
        if key.startswith(names):
            return family
    if key in ("s7", "smart", "200", "300", "400") or re.match(r"(?:cpu)?(?:12|15)\d\d", key):
        return "siemens"
    if key in ("q", "q系列") or re.match(r"q\d|[rl]\d+(?:en|p|sf|pc|h)?cpu", key):
        return "mitsubishi"
    if re.match(r"x[cdlseh](?:[ehmsf]?\d|系列|$)", key):
        return "xinje"
    if re.match(r"(?:cj[12]|cs1|cp[12]|nx1|nx7|nj[135]|c200h)", key):
        return "omron"
    if re.match(r"fp(?:[0127]|x|sigma)", key):
        return "panasonic"
    if re.match(r"(?:ab)?(?:1756|1769|5069|2080)", key):
        return "ab"
    if re.match(r"t?m(?:221|241|251|262|340|580)", key):
        return "schneider"
    if key in ("rtu", "ascii"):
        return "modbus"
    if key == "iec":
        return "codesys"
    # A private brand stays distinct in canonical keys and vendor filters.
    return key


def _values(filters: dict, *names: str) -> tuple[str, ...]:
    for name in names:
        if name not in filters:
            continue
        values = filters[name]
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (list, tuple, set)) or any(not isinstance(v, str) for v in values):
            raise ValueError(f"Invalid filter: {name}")
        return tuple(v.strip().casefold() for v in values if v.strip())
    return ()


def matches_filter(filters: dict, container: str, path: str, vendor: str = "", *,
                   qualified_container: str = "") -> bool:
    if vendor:
        allowed = _values(filters, "include_vendors", "vendors", "vendor")
        denied = _values(filters, "exclude_vendors")
        if (allowed and vendor not in map(_vendor, allowed)) or vendor in map(_vendor, denied):
            return False
    group, name = container.casefold(), path.casefold()
    allowed = _values(filters, "include_containers", "include_groups", "groups", "group")
    groups = {group, qualified_container.casefold()} if qualified_container else {group}
    if ((allowed and groups.isdisjoint(allowed))
            or not groups.isdisjoint(_values(filters, "exclude_containers", "exclude_groups"))):
        return False
    paths = [name, name.rsplit(".", 1)[-1]]
    if group and group + "." in name:
        paths.append(name.split(group + ".", 1)[1])
    prefixes = _values(filters, "include_prefixes", "prefixes", "prefix")
    excluded = _values(filters, "exclude_prefixes")
    return (not prefixes or any(p.startswith(prefixes) for p in paths)) and not any(
        p.startswith(excluded) for p in paths
    )


def _address_text(value: str) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", value).upper())


def _infer(address: str) -> str:
    # Keep the common S7 forms (notably %MW) byte addressed unless IEC was
    # requested. Hierarchical locations, however, have no flat S7 equivalent.
    if re.match(r"%[IQM](?:[BWDL]\d+\.|X?\d+\.\d+\.|X\d+$)", address):
        return "codesys"
    if re.fullmatch(r"(?:[IEQAMV]|SM)X?\d+\.\d+(?::P)?", address) or re.match(
            r"(?:%|DB\d+\.|(?:[IEQAMV]|SM|A[IQ]|P[IEQA])[BWDL]\d)", address):
        return "siemens"
    if _MODBUS_PREFIX.match(address) or address[:1].isdigit():
        return "modbus"
    for family, pattern in _DEVICE_PATTERN.items():
        match = pattern.fullmatch(address)
        # A prefix alone can also be a symbolic path. In particular, FD/TD/CD
        # must not be parsed as hexadecimal suffixes on decimal F/T/C devices.
        if match and (match[2].isdecimal() or match[1] in _HEX_DEVICES):
            return family
    return "generic"


def _number(digits: str, base: int = 10, limit: int = 2**31 - 1) -> int:
    number = int(digits, base)
    if not 0 <= number <= limit:
        raise ValueError(f"Address component outside range: {digits}")
    return number


def _siemens(value: str) -> dict:
    db = re.fullmatch(r"%?DB(\d+)\.DB([XBWDL])(\d+)(?:\.(\d+))?", value)
    if db:
        number, size, offset, bit = db.groups()
        number = _number(number, limit=65535)
        if not number or (size == "X") != (bit is not None):
            raise ValueError(f"Invalid DB address: {value}")
        area, register = "DB", "DB" + size
        prefix = f"DB{number}.{register}"
    else:
        match = re.fullmatch(r"%?(SM|AI|AQ|P[IEQA]|[IEQAMV])([XBWDL]?)(\d+)(?:\.(\d+))?(:P)?", value)
        if not match:
            raise ValueError(f"Invalid S7 address: {value}")
        area, size, offset, bit, peripheral = match.groups()
        if (size in ("", "X")) != (bit is not None):
            raise ValueError(f"Invalid S7 bit address: {value}")
        area = {"E": "I", "A": "Q", "PE": "PI", "PA": "PQ"}.get(area, area)
        if peripheral and area in ("I", "Q"):
            area = "P" + area
        number = None
        register = area + (size or "X")
        prefix = "%" + area if bit is not None else register
    byte = _number(offset)
    sub = None if bit is None else _number(bit, limit=7)
    logical = prefix + str(byte) + ("" if sub is None else f".{sub}")
    return dict(logical_address=logical, db_number=number, address_area=area, byte_offset=byte,
                bit_offset=sub, db_bit_offset=byte * 8 + (sub or 0) if db else None,
                register_type=register, byte_order="big")


def _iec_address(value: str) -> dict:
    match = re.fullmatch(r"%([IQM])([XBWDL]?)(\d+(?:\.\d+)*)", value)
    if not match:
        raise ValueError(f"Invalid IEC location: {value}")
    area, width, location = match.groups()
    levels = [_number(n) for n in location.split(".")]
    if not width:
        width = "X" if len(levels) > 1 else "B"
    if len(levels) > 2 or (width != "X" and len(levels) > 1):
        # Rack/slot/channel addressing depends on the PLC's hardware mapping.
        # Preserve the complete route instead of guessing a linear RAM offset.
        address = f"%{area}{width}" + ".".join(map(str, levels))
        byte = sub = None
    elif width == "X":
        byte, sub = divmod(levels[0], 8) if len(levels) == 1 else (levels[0], _number(str(levels[1]), limit=7))
        address = f"%{area}X{byte}.{sub}"
    else:
        byte = levels[0] * {"B": 1, "W": 2, "D": 4, "L": 8}[width]
        sub = None
        address = f"%{area}{width}{levels[0]}"
    return dict(logical_address=address, address_area=area, register_type=area + width,
                byte_offset=byte, bit_offset=sub, byte_order=None)


_BIT_DEVICES = {
    "mitsubishi": {"X", "Y", "M", "L", "B", "SM", "SB", "F", "V", "S", "TS", "TC", "CS", "CC", "STS", "STC"},
    "xinje": {"X", "Y", "M", "HM", "SM", "S", "T", "C", "HS", "HT", "HC", "SEM"},
}
_WORD_DEVICES = {
    "mitsubishi": {"D", "W", "R", "ZR", "SD", "SW", "T", "C", "TN", "CN", "STN", "Z"},
    "xinje": {"D", "HD", "SD", "FD", "TD", "CD", "HTD", "HCD", "TV", "CV", "ID", "QD", "FS", "SFD"},
}
_HEX_DEVICES = {"X", "Y", "B", "W", "SB", "SW"}
_DEVICE_PATTERN = {
    family: re.compile(r"(" + "|".join(sorted(bits | _WORD_DEVICES[family], key=len, reverse=True))
                       + r")([0-9A-F]+)(?:\.([0-9A-F]+))?")
    for family, bits in _BIT_DEVICES.items()
}


def _device(value: str, vendor: str, model: str) -> dict:
    match = _DEVICE_PATTERN[vendor].fullmatch(value)
    if not match:
        raise ValueError(f"Invalid {vendor} address: {value}")
    area, digits, suffix = match.groups()
    if area in ("X", "Y"):
        fx = re.search(r"fx|iqf", _token(model))
        base = 8 if vendor == "xinje" or fx else 16
    else:
        base = 16 if area in _HEX_DEVICES else 10
    index = _number(digits, base)
    logical = area + format(index, {8: "o", 10: "d", 16: "X"}[base])
    if area in _BIT_DEVICES[vendor]:
        if suffix is not None:
            raise ValueError(f"Bit device cannot have a suffix: {value}")
        byte, bit = divmod(index, 8)
    else:
        byte, bit = index * 2, None
        if suffix is not None:
            bit = _number(suffix, 16 if re.search("[A-F]", suffix) else 10, 15)
            logical += f".{bit}"
    return dict(logical_address=logical, address_area=area, register_type=area,
                byte_offset=byte, bit_offset=bit, byte_order="little")


_MODBUS = {"0": "Coil", "1": "DiscreteInput", "3": "InputRegister", "4": "HoldingRegister"}
_MODBUS_CODES = {"HR": "4", "IR": "3", "DI": "1", "CO": "0", "DO": "0",
                 "保持寄存器": "4", "输入寄存器": "3", "离散输入": "1", "线圈": "0",
                 **{name.upper(): code for code, name in _MODBUS.items()}}
_MODBUS_PREFIX = re.compile(r"(?:" + "|".join(_MODBUS_CODES) + r")[:+-]?\d")


def _modbus(value: str, zero_based: bool) -> dict:
    reference, dot, suffix = value.partition(".")
    if (match := re.fullmatch(r"([^\d:]+):?(\d+)", reference)) and match[1] in _MODBUS_CODES:
        code, digits = _MODBUS_CODES[match[1]], match[2]
    elif match := re.fullmatch(r"([0134])X:?(\d{1,5})", reference):
        code, digits = match.groups()
    elif re.fullmatch(r"[0134]\d{4,5}", reference):
        code, digits = reference[0], reference[1:]
    elif re.fullmatch(r"\d{1,4}", reference):  # Numeric spreadsheet cells lose leading zeroes.
        code, digits = "0", reference
    else:
        raise ValueError(f"Invalid Modbus reference: {value}")
    index = _number(digits, limit=65536) - (0 if zero_based else 1)
    if not 0 <= index < 65536:
        raise ValueError(f"Modbus reference outside selected base: {value}")
    logical = f"{code}{index + 1:04d}"
    byte, bit = divmod(index, 8) if code in "01" else (index * 2, None)
    if dot:
        if code in "01" or not suffix.isdigit():
            raise ValueError(f"Invalid register bit: {value}")
        bit = _number(suffix, limit=15)
        logical += f".{bit}"
    return dict(logical_address=logical, address_area=code + "x", register_type=_MODBUS[code],
                byte_offset=byte, bit_offset=bit, byte_order="big")


def parse_address(text: str, vendor: str = "", *, modbus_zero_based: bool = False,
                  zero_based: bool | None = None) -> dict:
    """Normalize a location to keyword arguments for CanonicalTagIR.

    Preserve opaque paths for unsupported protocols. None offsets are intentional.
    """
    value = _address_text(text)
    if not value or "\0" in text:
        raise ValueError(f"Invalid address: {text!r}")
    family = _vendor(vendor) or _infer(value)
    if family == "siemens":
        return _siemens(value)
    if family == "codesys":
        return _iec_address(value)
    if family == "modbus":
        return _modbus(value, modbus_zero_based if zero_based is None else zero_based)
    if family in _BIT_DEVICES:
        return _device(value, family, vendor)
    return dict(logical_address=text.strip(), address_area=None, register_type=None,
                byte_offset=None, bit_offset=None, byte_order=None)


_HEADERS = {
    "cpu": ("CPU", "CPU名", "CPU名称", "CPU name", "PLC", "PLC名", "PLC名称", "PLC name",
            "控制器", "控制器名", "控制器名称", "controller", "controller name", "设备", "设备名", "设备名称",
            "device", "device name", "CPU ID", "PLC ID", "Station", "Station name", "站名", "站点",
            "机台", "机台名称", "所属设备", "所属PLC", "CPU标识", "设备编号", "站点名称", "控制站",
            "CPU/PLC", "PLC/CPU", "控制器编号", "所属控制器", "所属CPU", "PLC站名", "PLC站点", "Controller ID"),
    "name": ("变量名", "变量名称", "名称", "点名", "符号", "符号名", "标签", "标签名", "name",
             "tag", "tag name", "variable", "variable name", "symbol", "symbolic name", "symbol name",
             "symbolic path", "tag id", "var name", "point", "point name", "signal", "signal name",
             "标识符", "符号名称", "点位", "点位名", "点位名称", "标签名称", "测点名", "信号名", "信号名称",
             "PLC变量", "PLC变量名", "通道名称", "通道名", "Tag名称", "标记名称", "数据点名称", "点位编号",
             "I/O点名", "变量标识", "变量标识符", "数据项名称", "PLC变量名称", "PLC标签名", "变量符号",
             "data point", "data point name", "PLC tag", "PLC tag name", "tag symbol", "tagname", "item name"),
    "type": ("数据类型", "变量类型", "类型", "datatype", "type", "iec_type", "tag type", "data format",
             "var type", "variable type", "value type", "format", "PLC数据类型", "数值类型", "数据格式", "点类型",
             "点位类型", "标签类型", "寄存器数据类型", "数据型别", "变量数据类型", "PLC type", "IEC data type"),
    "address": ("地址", "变量地址", "逻辑地址", "寄存器地址", "绝对地址", "地址偏移", "address",
                "logicaladdress", "absolute address", "plc address", "addr", "register", "register address",
                "tag address", "device address", "PLC addr", "offset", "location", "memory address", "I/O address",
                "PLC地址", "PLC变量地址", "设备地址", "点位地址", "点地址", "通道地址", "软元件", "软元件地址",
                "寄存器", "寄存器编号", "寄存器号", "通信地址", "通讯地址", "物理地址", "起始地址", "Modbus地址",
                "寄存器位置", "寄存器起始地址", "PLC寄存器", "软元件名称", "软元件号", "内存地址", "存储地址",
                "I/O地址", "PLC点位地址", "元件地址", "数据地址", "读写地址", "地址编号", "绝对偏移地址",
                "device addr", "register no", "register number", "modbus address", "start address", "PLC register",
                "variable address", "symbol address", "memory location", "point address", "IEC address"),
    "access": ("读写", "读写属性", "读写权限", "访问权限", "权限", "access", "access mode", "read/write", "rw",
               "读写方式", "读写方向", "访问", "访问方式", "可读写", "方向", "access rights", "permission",
               "permissions", "read write access", "direction", "rw dir", "access level", "access type",
               "读写模式", "读写类型", "访问模式", "访问类型", "读写标志", "读写特性", "读写权限设置"),
    "comment": ("注释", "变量注释", "描述", "说明", "备注", "comment", "comments", "description", "remark",
                "remarks", "notes", "note", "desc", "documentation", "symbol comment", "变量说明", "变量描述",
                "符号注释", "中文注释", "中文描述", "中文说明", "点位描述", "功能描述", "功能说明", "地址说明",
                "注解", "功能注释", "点位说明", "信号描述", "信号说明", "标签注释", "说明文字", "寄存器说明",
                "tag comment", "tag description", "point description", "variable comment", "variable description"),
    "group": ("分组", "所属分组", "组名", "组", "变量组", "块", "数据块", "group", "group name", "db", "container",
              "目录", "区域", "分组名称", "变量表", "表名", "标签组", "块名", "tag group", "tag table", "folder", "area"),
    "vendor": ("PLC厂商", "厂商", "厂家", "品牌", "PLC品牌", "vendor", "PLC vendor", "manufacturer", "brand",
               "PLC brand", "制造商", "设备品牌", "生产厂家", "PLC厂家", "设备厂商", "控制器品牌",
               "PLC制造商", "PLC品牌型号", "品牌型号", "device vendor", "PLC manufacturer", "make"),
    "model": ("PLC型号", "设备型号", "CPU型号", "型号", "系列", "PLC系列", "model", "PLC model", "CPU model", "series",
              "控制器型号", "型号规格", "PLC机型", "机型", "device model", "controller model", "model number"),
    "byte_order": ("字节序", "字节顺序", "字序", "字节次序", "大小端", "byte order", "word order", "endianness", "endian",
                   "数据字节序", "高低字节", "字节排列", "字节格式", "data byte order", "byte sequence"),
    "length": ("长度", "字符串长度", "字符长度", "length", "string length", "size", "capacity"),
    "modbus_base": ("地址基数", "起始基数", "地址基准", "address base", "modbus base"),
}
_HEADER_NAMES = {}
for _key, _aliases in _HEADERS.items():
    for _rank, _alias in enumerate(_aliases):
        _HEADER_NAMES.setdefault(_token(_alias), (_key, _rank))


def _header(text):
    """Recognize bilingual labels without interpreting 'PLC Address' as a CPU column."""
    label = normalize("NFKC", text or "").strip()
    if match := _HEADER_NAMES.get(_token(label)):
        return match
    if locale := re.fullmatch(r"(.+?)(?:\s*[\[(]\s*|\s+)([a-zA-Z]{2,3}(?:[-_][\w]+)*)\s*[\])]?", label):
        match = _HEADER_NAMES.get(_token(locale[1]))
        if match and match[0] == "comment":
            return f"comment:{locale[2]}", match[1]
    # Keep mixed terms such as "PLC 地址" intact when a translation is in brackets.
    for separator in (r"[\[\]()|\n]+|\s+/\s+", r"(?<=[一-龥])[\s/]*(?=[a-zA-Z])|(?<=[a-zA-Z])[\s/]*(?=[一-龥])"):
        parts = re.split(separator, label)
        if len(parts) > 1:
            matches = [_HEADER_NAMES.get(_token(s)) for s in parts if s.strip()]
            if len(matches) > 1 and all(matches) and len({key for key, _ in matches}) == 1:
                return min(matches)
    return None


def _text_runs(node: ET.Element) -> str:
    # Ignore phonetic guides, but retain text split over rich-text runs.
    return "".join(t.text or "" for t in node.findall("{*}t") + node.findall("{*}r/{*}t"))


def _part_name(target: str) -> str:
    """Resolve a workbook relationship inside the ZIP namespace only."""
    uri = urlsplit(unquote(target).replace("\\", "/"))
    if uri.scheme or uri.netloc or uri.query or uri.fragment or not uri.path:
        raise ValueError("Invalid workbook relationship")
    parts = [] if uri.path.startswith("/") else ["xl"]
    for component in uri.path.split("/"):
        if component == "..":
            if not parts:
                raise ValueError("Workbook relationship leaves archive")
            parts.pop()
        elif component not in ("", "."):
            parts.append(component)
    return "/".join(parts).casefold()


def _workbook(parts, document):
    """Follow the declared workbook order. A bare worksheet export has no manifest."""
    if "xl/workbook.xml" not in parts:
        return [(Path(part).stem, part) for part in parts
                if re.fullmatch(r"xl/worksheets/[^/]+\.xml", part)], "xl/sharedstrings.xml"
    relationships = {}
    shared = "xl/sharedstrings.xml"
    for rel in document("xl/_rels/workbook.xml.rels").findall("{*}Relationship"):
        key = rel.get("Id")
        if not key or key in relationships:
            raise ValueError("Missing or duplicate workbook relationship ID")
        kind = rel.get("Type", "").rsplit("/", 1)[-1].casefold()
        if kind and kind not in {"worksheet", "sharedstrings"}:
            continue
        if rel.get("TargetMode", "").casefold() == "external":
            continue
        target = _part_name(rel.get("Target", ""))
        if kind == "sharedstrings":
            shared = target
        else:
            relationships[key] = target
    sheets = []
    for sheet in document("xl/workbook.xml").findall("{*}sheets/{*}sheet"):
        key = next((v for k, v in sheet.items() if k.rsplit("}", 1)[-1] == "id"), "")
        if key in relationships:
            part = relationships[key]
            sheets.append((sheet.get("name") or Path(part).stem, part))
    return sheets, shared


def _cell_position(ref: str) -> tuple[int, int]:
    match = re.fullmatch(r"\$?([A-Z]{1,3})\$?([1-9]\d*)", ref.upper())
    if not match:
        raise ValueError(f"Invalid XLSX cell reference {ref!r}")
    column = 0
    for ch in match[1]:
        column = column * 26 + ord(ch) - 64
    return int(match[2]), column


def _cell_text(cell, shared):
    kind = cell.get("t", "n")
    value = cell.findtext("{*}v") or ""
    formula = cell.find("{*}f") is not None
    if kind == "e" or (formula and (not value.strip() or kind == "inlineStr")):
        return None  # Report only if the column is actually consumed.
    if kind == "s":
        if not value.isdecimal() or int(value) >= len(shared):
            raise ValueError("Invalid shared string index")
        text = shared[int(value)]
        return None if formula and not text.strip() else text
    if kind == "inlineStr":
        inline = cell.find("{*}is")
        return "" if inline is None else _text_runs(inline)
    if kind == "n" and re.fullmatch(r"\d+\.0+", value):
        return value.partition(".")[0]
    return value


def _xlsx_rows(sheet, shared):
    # Store ranges, never expand a sparse merge into a dense matrix.
    spans = {}
    formulas = []
    for merge in sheet.findall("{*}mergeCells/{*}mergeCell"):
        start, colon, end = merge.get("ref", "").partition(":")
        if colon:
            top, col = _cell_position(start)
            bottom, last = _cell_position(end)
            if bottom < top or last < col or col in spans.get(top, {}):
                raise ValueError(f"Invalid XLSX merge range {merge.get('ref')}")
            spans.setdefault(top, {})[col] = (bottom, last)
    previous = 0
    for row in sheet.iterfind("{*}sheetData/{*}row"):
        ref = row.get("r")
        explicit = next((c.get("r") for c in row if c.get("r")), None)
        row_no = int(ref) if ref else _cell_position(explicit)[0] if explicit else previous + 1
        if row_no <= previous:
            raise ValueError(f"Unordered XLSX row {row_no}")
        previous = row_no
        formulas = [span for span in formulas if span[0] >= row_no]
        cells, column = {}, 0
        for cell in row.findall("{*}c"):
            if cell.get("r"):
                cell_row, column = _cell_position(cell.get("r"))
                if cell_row != row_no:
                    raise ValueError(f"Invalid XLSX cell reference in row {row_no}")
            else:
                column += 1
            if column in cells:
                raise ValueError(f"Duplicate XLSX cell in row {row_no}, column {column}")
            # An array/shared formula can have only one <f>. A missing cell
            # inside its extent cannot fall back to a binding or vendor default.
            formula = cell.find("{*}f")
            if formula is not None and formula.get("ref") is not None:
                start, colon, end = formula.get("ref").partition(":")
                top, first = _cell_position(start)
                bottom, last = _cell_position(end if colon else start)
                if (top, first) != (row_no, column) or bottom < top or last < first:
                    raise ValueError(f"Invalid XLSX formula range in row {row_no}, column {column}")
                formulas.append((bottom, first, last))
            if cell.get("t") == "inlineStr" and any(first <= column <= last for _, first, last in formulas):
                cells[column] = None  # Inline text is not a cached formula result.
            else:
                cells[column] = _cell_text(cell, shared)
        yield row_no, cells, spans.get(row_no, {}), formulas


def _sheets(path: Path, report: dict, filters: dict, keep_filtered: bool):
    if path.suffix.casefold() not in _XLSX:
        yield "", _text_rows(path.read_bytes(), path.suffix.casefold(), report, filters), False
        return
    report["encoding"] = "OOXML"
    with ZipFile(path) as archive:
        parts = {}
        for item in archive.infolist():
            name = item.filename.replace("\\", "/").casefold().lstrip("/")
            if name in parts:
                raise ValueError(f"Duplicate OOXML part: {name}")
            parts[name] = item

        def document(name):
            if name not in parts:
                raise ValueError(f"Missing OOXML part: {name}")
            # Guard against compressed XML expanding beyond available memory.
            limit = int(filters.get("max_part_bytes", 256 * 1024 * 1024))
            if limit > 0 and parts[name].file_size > limit:
                raise ValueError(f"OOXML part exceeds max_part_bytes: {name}")
            return read_xml(archive.read(parts[name]))

        sheets, shared_part = _workbook(parts, document)
        shared = ([_text_runs(si) for si in document(shared_part).findall("{*}si")]
                  if shared_part in parts else [])
        include = _values(filters, "include_sheets", "sheets", "sheet", "sheet_name")
        exclude = _values(filters, "exclude_sheets")
        for name, part in sheets:
            excluded = (bool(include) and name.casefold() not in include) or name.casefold() in exclude
            if not excluded or keep_filtered:
                yield name, _xlsx_rows(document(part), shared), excluded
            else:
                report.setdefault("filtered_sheets", []).append(name)


def _decode_text(data: bytes, encoding: str = "") -> tuple[str, str]:
    if encoding:
        if not isinstance(encoding, str):
            raise ValueError("Expected a text encoding name")
        try:
            return data.decode(encoding).removeprefix("\ufeff"), encoding
        except LookupError as exc:
            raise ValueError(f"Unknown table encoding: {encoding}") from exc
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16"), "utf-16"
    # For BOM-less UTF-16 use separators and line breaks, also in Chinese headers.
    if b"\0" in data:
        for order in ("le", "be"):
            try:
                text = data.decode(f"utf-16-{order}")
            except UnicodeDecodeError:
                continue
            if "\0" not in text and any(c in text for c in "\n\r"):
                return text, f"utf-16-{order}"
        raise ValueError("NUL in input table")
    try:
        return data.decode("utf-8-sig"), "utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8"
    except UnicodeDecodeError:
        pass
    # Many accented words also decode as GBK (e.g. a high byte consumes
    # the next ASCII letter). Prefer Western text for isolated accents,
    # but keep valid GB18030 four-byte sequences and dense GBK pairs.
    if not re.search(rb"[\x80-\xff]{2}|[\x81-\xfe]\d[\x81-\xfe]\d", data):
        try:
            return data.decode("cp1252"), "cp1252"
        except UnicodeDecodeError:
            pass
    try:
        return data.decode("gbk"), "gbk"
    except UnicodeDecodeError:
        try:
            return data.decode("gb18030"), "gb18030"
        except UnicodeDecodeError:
            return data.decode("cp1252"), "cp1252"


def _headers(cells: dict) -> dict:
    columns = defaultdict(list)
    for column, text in cells.items():
        lookup = _header(text)
        if lookup:
            field, rank = lookup
            columns[field].append((rank, column))
    return {key: [c for _, c in sorted(options)] for key, options in columns.items()}


def _delimiter(content: str, suffix: str) -> str:
    # A title block, comments and quoted text can easily fool frequency sniffers.
    # Match the actual column names instead, even far down the input.
    preferred = "\t" if suffix == ".tsv" else ","
    for line in StringIO(content):
        if line.strip().casefold() in {"sep=;", "sep=,"}:
            return line.strip()[-1]
        for delim in (",", "\t", ";"):
            if delim not in line:
                continue
            fields = next(csv.reader([line], delimiter=delim))
            if "address" in _headers(dict(enumerate(fields))):
                return delim
    return preferred


def _text_rows(data: bytes, suffix: str, report: dict, filters: dict):
    content, report["encoding"] = _decode_text(data, filters.get("encoding", ""))
    if "\0" in content:
        raise ValueError("NUL in input table")
    delimiter = filters.get("delimiter") or _delimiter(content, suffix)
    if delimiter == r"\t":
        delimiter = "\t"
    if not isinstance(delimiter, str) or len(delimiter) != 1:
        raise ValueError("Expected a single delimiter character")
    report["delimiter"] = delimiter
    reader = csv.reader(StringIO(content, newline=""), delimiter=delimiter)
    for row in reader:
        yield reader.line_num, dict(enumerate(row)), {}, ()


def _fields(cells, columns, number, sheet, report, languages):
    fields = {"_sheet": sheet}
    translations = {}
    for key, indexes in columns.items():
        is_comment = key == "comment" or key.startswith("comment:")
        values = list(dict.fromkeys((cells[i] or "").strip() for i in indexes
                                    if i in cells and (cells[i] or "").strip()))
        if any(i in cells and cells[i] is None for i in indexes):
            # Every recognized non-comment column can change routing, identity,
            # type or permissions. A second alias or a filter cannot stand in
            # for an unavailable calculation.
            if not is_comment:
                fields.setdefault("_error", f"No usable cached value for {key}")
            elif not values:
                report["diagnostics"].append(dict(code="uncached_cell", sheet=sheet, row=number,
                                                  severity="warning", message=f"Missing cached value for {key}"))
                continue  # An unavailable formula result is not a request to erase a comment.
        if is_comment:
            text = "\n".join(values)
            if sheet:
                # Decode Excel escapes once, leaving _x005F_x000D_ literal.
                text = re.sub(r"_x(000D|000A|005F)_", lambda m: chr(int(m[1], 16)), text, flags=re.I)
            if key == "comment":
                fields[key] = text
            else:
                translations[key.partition(":")[2]] = text
        else:
            fields[key] = values[0] if values else ""
            if key == "address" and len(values) > 1:
                fields["_other_addresses"] = values[1:]
            if key == "cpu" and len({v.casefold() for v in values}) > 1:
                fields["_error"] = "Conflicting CPU identifiers in the same row"
    if translations:
        preferred, fields["comments_by_locale"] = localized_comment(translations, languages)
        fields["comment"] = preferred or fields.get("comment", "")
    return fields


def _table(path: Path, receipt: dict, filters: dict, keep_filtered=False):
    receipt.setdefault("diagnostics", [])
    receipt["header_rows"] = {}
    languages = comment_languages(filters)
    for sheet, rows, excluded in _sheets(path, receipt, filters, keep_filtered):
        columns = {}
        merged = {}
        cpu, cpu_end = "", 0
        for number, cells, spans, formulas in rows:
            if not any((v or "").strip() or v is None for v in cells.values()):
                continue
            if not columns or any(_header(cells.get(i)) for i in columns["address"]):
                candidate = _headers(cells)
                if "address" in candidate and (not columns or len(candidate) > 1 or len(columns) == 1):
                    columns = candidate
                    merged.clear()
                    receipt.setdefault("header_row", number)
                    receipt["header_rows"].setdefault(sheet, number)
                    cpu, cpu_end = "", 0
                    continue
            if not columns:
                continue
            if formulas:
                for indexes in columns.values():
                    for column in indexes:
                        if not (cells.get(column) or "").strip() and any(
                                first <= column <= last for _, first, last in formulas):
                            cells[column] = None
            # Resolve the top-left setting before CPU filtering. A wider
            # rectangle may cover notes, but cannot stand for another field.
            if spans or merged:
                for first, (bottom, last) in spans.items():
                    if last > first and any(first < index <= last
                                            for key, indexes in columns.items()
                                            if key != "comment" and not key.startswith("comment:")
                                            for index in indexes):
                        raise ValueError(f"Ambiguous merged columns in row {number}: {first}-{last}")
                for column, (end, value) in list(merged.items()):
                    if number > end:
                        del merged[column]
                    elif column not in spans and cells.get(column, "") in ("", value):
                        cells[column] = value
                    else:
                        raise ValueError(f"Conflicting merged cells in row {number}, column {column}")
                for key, indexes in columns.items():
                    for column in indexes:
                        end = spans.get(column, (0, 0))[0]
                        value = cells.get(column, "")
                        if end > number and (value is None or key in ("modbus_base", "byte_order", "access",
                                                                      "model", "vendor", "type", "length")):
                            merged[column] = (end, value)
            fields = _fields(cells, columns, number, sheet, receipt, languages)
            fields["_sheet_excluded"] = excluded
            address = fields["address"]
            span = max((spans[i][0] for i in columns.get("cpu", ())
                        if i in spans and spans[i][0] > number), default=0)
            if span and fields.get("cpu"):
                # A merged CPU label can start on a section title above the first tag.
                cpu, cpu_end = fields["cpu"], span
            if not fields.get("_error"):
                if not address and not fields.get("type"):
                    # Notes, section titles and spacer rows often populate only column A.
                    continue
                if (not fields.get("type") and not fields.get("name")
                        and re.match(r"(?:#|//|【|\[|说明[:：]|备注[:：]|小计|合计|notes?[:：])", address, re.I)):
                    continue
            if fields.get("cpu"):
                cpu, cpu_end = fields["cpu"], span
            elif cpu and (number <= cpu_end or (not cpu_end and filters.get("fill_down_cpu", True))):
                fields["cpu"] = cpu
            if sheet and filters.get("sheet_as_group") and not fields.get("group"):
                fields["group"] = sheet
            yield number, fields
        if sheet and not columns:
            receipt["diagnostics"].append(dict(code="sheet_without_header", severity="warning", sheet=sheet,
                                              message="Skipped worksheet without an address header"))
    if not receipt["header_rows"]:
        raise ValueError("Missing address header")


def choose_cpu(requested: str, names: Iterable[str], fallback: str) -> str:
    """An export without a controller field is a single logical target."""
    choices = {name.casefold(): name for name in names if name}
    requested = requested.strip()
    if not choices:
        return requested or fallback
    if requested.casefold() in choices:
        return choices[requested.casefold()]
    if not requested and len(choices) == 1:
        return next(iter(choices.values()))
    reason = f"未找到 CPU「{requested}」" if requested else "检测到多个 CPU"
    raise ValueError(f"{reason}，请指定 CPU 名称，可选项为 " + "、".join(choices.values()))


def _input_file(source: Path) -> Path:
    def supported(path):
        return path.suffix.casefold() in _TABLE_EXTENSIONS and not path.name.startswith("~$")

    source = source.resolve()
    if source.is_dir():
        files = [p for p in source.iterdir() if supported(p) and p.is_file() and p.resolve().is_relative_to(source)]
        if len(files) != 1:
            raise ValueError("Expected exactly one tabular input in the directory")
        source = files[0].resolve()
    if not supported(source):
        raise ValueError("Expected a table file " + " / ".join(_TABLE_EXTENSIONS))
    return source


def _row_model(row, filters):
    brand, model = row.get("vendor", ""), row.get("model", "")
    if model and (not brand or _vendor(model) == _vendor(brand) or _vendor(model) in _BRANDS):
        return model
    if brand:
        return brand
    if filters.get("default_vendor"):
        return filters["default_vendor"]
    # A singular vendor filter can disambiguate X/Y/M/D and SD/SM, not other families.
    hint = filters.get("vendor")
    if isinstance(hint, str) and _vendor(hint) in _DEVICE_PATTERN:
        if _DEVICE_PATTERN[_vendor(hint)].fullmatch(_address_text(row["address"])):
            return hint
    return ""


def _zero_based(row: dict, filters: dict) -> bool:
    base = row.get("modbus_base") or filters.get("modbus_base", filters.get("modbus_address_base",
                                                                         filters.get("address_base")))
    if base is not None:
        key = str(base).strip().casefold().replace("-based", "based")
        if key in {"0", "0基", "零基", "0based", "zerobased"}:
            return True
        if key in {"1", "1基", "一基", "1based", "onebased"}:
            return False
        raise ValueError(f"Invalid Modbus address base: {base!r}")
    value = filters.get("modbus_zero_based", filters.get("zero_based", False))
    if isinstance(value, bool):
        return value
    key = str(value).strip().casefold()
    if key in ("true", "1", "yes"):
        return True
    if key in ("false", "0", "no"):
        return False
    raise ValueError(f"Invalid modbus_zero_based: {value!r}")


def _resolve_location(row, model, vendor, filters):
    if row.get("_error"):
        raise ValueError(row["_error"])
    zero = vendor == "modbus" and _zero_based(row, filters)
    where = parse_address(row["address"], model, modbus_zero_based=zero)
    for other in row.get("_other_addresses", ()):
        if parse_address(other, model, modbus_zero_based=zero) != where:
            raise ValueError("Conflicting addresses in the same row")
    return where


def _cpu_selected(cpu: str, filters: dict) -> bool:
    include = _values(filters, "include_cpus", "cpus", "cpu")
    key = cpu.casefold()
    return (not include or key in include) and key not in _values(filters, "exclude_cpus")


def _matches(row, filters, vendor, symbol):
    group = row.get("group", "")
    path = f"{group}.{symbol}" if group else symbol
    return matches_filter(filters, group or vendor, path, vendor)


def inspect_tabular_cpus(project: Path, *, plc_filter: dict | None = None) -> list[dict]:
    """Read the table once without creating IR objects or opening Excel."""
    path = _input_file(Path(project))
    plc_filter = plc_filter or {}
    if not isinstance(plc_filter.get("default_vendor", ""), str):
        raise ValueError("Invalid default_vendor")
    stamp = source_stamp(path)
    targets = {}
    try:
        for _, row in _table(path, {}, plc_filter):
            cpu = row.get("cpu", "")
            if not _cpu_selected(cpu or path.stem, plc_filter):
                continue
            key = cpu.casefold()
            if key not in targets:
                targets[key] = dict(name=cpu, vendors=set(), groups=set(), dbs=set(), count=0)
            target = targets[key]
            model = _row_model(row, plc_filter)
            vendor = _vendor(model) or _infer(_address_text(row["address"]))
            if row.get("name") and not _matches(row, plc_filter, vendor, row["name"]):
                continue
            where = _resolve_location(row, model, vendor, plc_filter)
            group = row.get("group", "")
            symbol = row.get("name") or where["logical_address"]
            if not _matches(row, plc_filter, vendor, symbol):
                continue
            if plc_filter.get("eligible_only", plc_filter.get("only_eligible")):
                if _metadata(row, where)["eligibility"] != "eligible":
                    continue
            target["vendors"].add(vendor)
            target["groups"].add(group or vendor)
            if where.get("db_number") is not None:
                target["dbs"].add(where["db_number"])
            target["count"] += 1
    except (csv.Error, BadZipFile) as exc:
        raise ValueError(f"Invalid table: {exc}") from exc
    if not targets:
        raise ValueError("No input rows after header")
    if source_stamp(path) != stamp:
        raise ValueError("Source changed while reading")
    if "" in targets and len(targets) > 1:
        raise ValueError("表格包含未指定 CPU 的行，请补全 CPU 列")
    cpus = []
    for target in targets.values():
        vendors = "、".join(sorted(target["vendors"]))
        groups = sorted(target["groups"])
        summary = (f"{vendors} · " if vendors else "") + f"{target['count']} 个标签 · {len(groups)} 个分组"
        if groups:
            summary += "（" + "、".join(groups[:6]) + ("…" if len(groups) > 6 else "") + "）"
        cpus.append(dict(name=target["name"] or path.stem, db_count=len(target["dbs"]),
                         tag_table_count=len(groups), udt_count=0, summary=summary))
    return cpus


_REGISTERS = set().union(*_WORD_DEVICES.values())


def _bit_location(where: dict) -> bool:
    return where["bit_offset"] is not None or where["register_type"] in {"IX", "QX", "MX"}


def _default_type(where: dict) -> str:
    if _bit_location(where):
        return "BOOL"
    register = where["register_type"]
    if register is None:
        return "Unknown"
    if register in {"HoldingRegister", "InputRegister"} or register == where["address_area"] and register in _REGISTERS:
        return "WORD"
    return {"B": "BYTE", "W": "WORD", "D": "DWORD", "L": "LWORD"}.get(register[-1], "WORD")


def _byte_order(value: str) -> str:
    order = _token(value)
    if order in {"big", "be", "bigendian", "bigendianmsb", "msb", "msbfirst", "highfirst", "ab",
                 "大端", "大端序", "大端模式", "高位在前", "高字节在前", "高低", "网络字节序"}:
        return "big"
    if order in {"little", "le", "littleendian", "lsb", "lsbfirst", "lowfirst", "ba",
                 "小端", "小端序", "小端模式", "低位在前", "低字节在前", "低高"}:
        return "little"
    if order in {"abcd", "badc", "cdab", "dcba", "abcdefgh", "badcfehg", "ghefcdab", "hgfedcba"}:
        return order.upper()
    for key, aliases in {
        "ABCD": {"1234", "0123", "bigendianabcd", "大端abcd", "大端序abcd", "abcd大端"},
        "BADC": {"2143", "1032", "byteswap", "swapbytes", "字节交换", "交换字节", "字节交换badc"},
        "CDAB": {"3412", "2301", "wordswap", "swapwords", "交换字", "字交换", "高低字交换", "字交换cdab"},
        "DCBA": {"4321", "3210", "littleendiandcba", "reverse", "全交换", "小端dcba", "小端序dcba", "dcba小端"},
    }.items():
        if order in aliases:
            return key
    raise ValueError(f"Invalid byte order: {value!r}")


def _metadata(row, where, note=None):
    if row.get("byte_order"):
        where["byte_order"] = _byte_order(row["byte_order"])
    read_only = where["address_area"] in ("I", "AI", "PI", "X") or where["register_type"] in (
        "DiscreteInput", "InputRegister")
    access = access_mode(row.get("access", ""), "RO" if read_only else "RW")
    if read_only and access in ("WO", "RW"):
        if note:
            note("read_only_input", "Input access limited to RO", "warning")
        access = "RO"
    iec_type = row.get("type") or _default_type(where)
    canonical, kind, length = type_info(iec_type)
    if row.get("length") and kind == 3:
        capacity = int(row["length"])
        if not 1 <= capacity <= 2**31 - 1 or length not in (None, capacity):
            raise ValueError("Invalid or conflicting string length")
        length = capacity
    visible = access != "NONE"
    reasons = [] if visible else ["access_denied"]
    if canonical == "Unknown":
        reasons.append("unknown_type")
        if note:
            note("unknown_type", f"Unrecognized type {iec_type}", "warning")
    elif _bit_location(where) and canonical != "Bool":
        reasons.append("bit_type_mismatch")
        if note:
            note("bit_type_mismatch", f"Bit address with {iec_type}", "warning")
    return dict(iec_type=iec_type, canonical_type=canonical, mcgs_kind=kind, string_length=length,
                access=access if visible else "RO", external_accessible=visible, external_visible=visible,
                external_writable=access in ("WO", "RW"), comment=normalize_comment(row.get("comment")),
                comment_available="comment" in row, comments_by_locale=row.get("comments_by_locale", {}),
                exclusion_reasons=reasons,
                eligibility="excluded" if not visible else "pending_validation" if reasons else "eligible")


class TabularPlcAdapter(IPlcSourceAdapter):
    """Collect an entire file. Reject incomplete input rather than planning false deletions.

    Set strict=False only to review valid rows alongside last_receipt diagnostics.
    Use plc_filter.default_vendor for ambiguous X/Y/M/D or FX addressing.
    """
    platform = "tabular_plc"
    capabilities = PlcCapabilities(platform, _TABLE_EXTENSIONS, ("absolute", "hybrid"),
                                   "", "CSV / TSV / TXT / XLSX / XLSM", False)

    def __init__(self, *, strict: bool = True, retain_filtered: bool = False):
        self.strict = strict
        self.retain_filtered = retain_filtered
        self.last_receipt = {"ok": False, "complete": False}

    def collect(self, binding: BindingConfig, *, raw_root: str | Path | None = None,
                force_full: bool = False) -> list[CanonicalTagIR]:
        path = Path(raw_root or binding.plc_project_path)
        filters = binding.plc_filter
        report = self.last_receipt = {
            "ok": False, "complete": False, "platform": self.platform, "source_file": str(path), "diagnostics": [],
            "tag_count": 0, "row_count": 0, "invalid_count": 0, "duplicate_count": 0, "filtered_count": 0,
        }
        try:
            path = _input_file(path)
            report["source_file"] = str(path)
            stamp = source_stamp(path)
            rows = self._collect_rows(path, stamp, filters, report, binding.plc_cpu)
            if report["row_count"] == 0:
                raise ValueError("No input rows after header")
            if source_stamp(path) != stamp:
                raise ValueError("Source changed while reading")
        except (OSError, ValueError, csv.Error, BadZipFile, RuntimeError) as exc:
            report.update(error_code="invalid_source", error=str(exc))
            report["diagnostics"].append({"code": "invalid_source", "message": str(exc), "severity": "error"})
            raise ValueError(f"{path}: {exc}") from exc
        errors = report["invalid_count"] + report["duplicate_count"]
        reasons = []
        if errors:
            reasons.append("invalid_rows")
        if report["filtered_count"] or report.get("filtered_sheets"):
            reasons.append("binding_filter")
        if not rows:
            reasons.append("empty_source")
        report.update(complete=not reasons, incomplete_reasons=reasons)
        report.update(ok=not errors, tag_count=len(rows),
                      eligible_count=sum(t.eligibility == "eligible" for t in rows))
        if errors:
            first = next(d for d in report["diagnostics"] if d["severity"] == "error")
            message = f"{errors} invalid or duplicate rows, first at row {first['row']}: {first['message']}"
            report.update(error_code=first["code"], error=message)
            if self.strict:
                raise ValueError(message)
        return rows

    def _cpu_rows(self, path: Path, filters: dict, report: dict, requested: str):
        default_vendor = filters.get("default_vendor", "")
        only_eligible = filters.get("eligible_only", filters.get("only_eligible", False))
        if not isinstance(only_eligible, bool) or not isinstance(default_vendor, str):
            raise ValueError("Invalid eligible_only or default_vendor")
        cpus = {}
        chosen = requested.strip().casefold()
        deferred = []
        for row_no, row in _table(path, report, filters, self.retain_filtered):
            cpu = row.get("cpu", "")
            if not _cpu_selected(cpu or path.stem, filters):
                continue
            if row["_sheet_excluded"]:
                deferred.append((row_no, row))
                continue
            cpus.setdefault(cpu.casefold(), cpu)
            if cpu and chosen and cpu.casefold() != chosen:
                continue
            yield row_no, row
        report["resolved_cpu"] = choose_cpu(requested, cpus.values(), path.stem)
        if "" in cpus and len(cpus) > 1:
            raise ValueError("表格包含未指定 CPU 的行，请补全 CPU 列")
        for row_no, row in deferred:
            cpu = row.get("cpu", "").casefold()
            if cpu in cpus and (not cpu or cpu == report["resolved_cpu"].casefold()):
                yield row_no, row

    def _collect_rows(self, path: Path, stamp: str, filters: dict, report: dict, requested: str):
        selected, seen, duplicates = {}, {}, set()
        orders, counts = Counter(), Counter()
        only_eligible = filters.get("eligible_only", filters.get("only_eligible", False))
        for row_no, row in self._cpu_rows(path, filters, report, requested):
            report["row_count"] += 1
            address, name = row["address"], row.get("name", "")
            model = _row_model(row, filters)
            group = row.get("group", "")

            def note(code, message, severity="error"):
                report["diagnostics"].append(dict(code=code, row=row_no, sheet=row["_sheet"], name=name, address=address,
                                                  severity=severity, message=message))

            vendor = _vendor(model) or _infer(_address_text(address))
            if name and not _matches(row, filters, vendor, name) and not self.retain_filtered:
                report["filtered_count"] += 1
                continue
            try:
                where = _resolve_location(row, model, vendor, filters)
            except ValueError as exc:
                if row["_sheet_excluded"] or not _matches(row, filters, vendor, name or address):
                    report["filtered_count"] += 1
                    note("filtered_invalid_address", str(exc), "warning")
                    continue
                report["invalid_count"] += 1
                note("invalid_address", str(exc))
                continue
            logical = where["logical_address"]
            if not model and vendor == "mitsubishi" and where["address_area"] in {"X", "Y", "D", "M"}:
                note("ambiguous_vendor", "Assumed Mitsubishi. Set Vendor or default_vendor to disambiguate.", "warning")
            symbol = name or logical
            container = group or vendor
            parts = [group, symbol] if group else [symbol]
            symbolic = ".".join(parts)
            excluded = row["_sheet_excluded"] or not matches_filter(filters, container, symbolic, vendor)
            if excluded:
                report["filtered_count"] += 1
                if not self.retain_filtered:
                    continue
            identity = symbolic.casefold()
            if identity in seen and excluded:
                continue
            if identity in seen:
                note("duplicate_name", f"Duplicate {symbolic!r}, first at row {seen[identity]}")
                report["duplicate_count"] += 1
                duplicates.add(identity)
                continue
            seen[identity] = f"{row['_sheet']}!{row_no}" if row["_sheet"] else row_no
            order = orders[container.casefold()]
            orders[container.casefold()] += 1
            counts[vendor] += 1
            try:
                metadata = _metadata(row, where, note)
            except ValueError as exc:
                note("invalid_metadata", str(exc))
                report["invalid_count"] += 1
                continue
            if excluded:
                metadata["exclusion_reasons"].append("binding_filter")
                if metadata["eligibility"] == "eligible":
                    metadata["eligibility"] = "excluded"
            if only_eligible and metadata["eligibility"] != "eligible" and not excluded:
                report["filtered_count"] += 1
                if not self.retain_filtered:
                    continue
            # Diff compares identities and symbol paths, not logical_address. Include the
            # normalized route in identity so a move can be paired as a guarded rename.
            route = f"{logical}:{where['byte_order'] or ''}"
            if vendor == "mitsubishi" and where["address_area"] in {"X", "Y"}:
                route += f":{where['byte_offset']}.{where['bit_offset']}"
            selected[identity] = CanonicalTagIR(
                platform=self.platform, canonical_key=f"{self.platform}::{vendor}::{symbolic}@{route}",
                addressing_mode="hybrid" if name else "absolute", symbolic_path=symbolic, symbol_parts=parts,
                container_name=container, container_kind=f"{vendor}_table", member_order=order,
                source_file=str(path), source_modified_utc=stamp, **metadata, **where)
        report["vendor_counts"] = dict(counts)
        return [tag for key, tag in selected.items() if key not in duplicates]
