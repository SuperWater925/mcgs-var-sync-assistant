"""Offline absolute-address lists. No Excel runtime, macros, formulas or network I/O.

Modbus reference numbers (including HR) are one-based. Offsets are zero-based
and relative to the address area, in bytes. X/Y use octal for FX and Xinje,
hex for Q/iQ-R and generic Mitsubishi. W is hex. Device-specific word order
can be given in a ByteOrder column. No implicit swap of adjacent words.
"""
from __future__ import annotations

import csv
from collections import Counter
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timezone
from io import BytesIO, StringIO
from pathlib import Path
import re
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

from engine.core.comments import normalize_comment
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, SyncPlan
from .base import IPlcSourceAdapter, PlcCapabilities


_MAX_FILE = 64 * 1024 * 1024
_MAX_ROWS = 200_000
_MAX_COLUMNS = 1024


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
    if len(data) > _MAX_FILE:
        raise ValueError("XML exceeds 64 MiB")
    # Include UTF-16 encodings. Neither format requires DTDs or entity declarations.
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", data.replace(b"\0", b""), re.I):
        raise ValueError("XML DTD/entity declarations are not supported")
    try:
        return ET.fromstring(data)
    except (LookupError, ET.ParseError) as exc:
        raise ValueError(f"Invalid XML: {exc}") from exc


def _token(value: str) -> str:
    return re.sub(r"[\s_/\\\-.:：()（）]+", "", value.strip().casefold())


_TYPES = {
    "Bool": "BOOL BOOLEAN BIT 布尔 布尔型 开关量 位",
    "Int8": "SINT INT8", "UInt8": "USINT UINT8",
    "Int16": "INT INT16 SHORT INTEGER 整数 整型 有符号整数",
    "UInt16": "UINT UINT16 USHORT 无符号整数",
    "Int32": "DINT INT32 LONG 长整数 长整型", "UInt32": "UDINT UINT32 ULONG",
    "Int64": "LINT INT64", "UInt64": "ULINT UINT64 LWORD",
    "Float32": "REAL FLOAT FLOAT32 SINGLE 浮点 浮点数 单精度 单精度浮点数 实数",
    "Float64": "LREAL DOUBLE FLOAT64 双精度 双精度浮点数",
    "Byte": "BYTE 字节", "Word": "WORD 字", "DWord": "DWORD 双字",
    "Time": "TIME LTIME TOD TIME_OF_DAY LTOD LTIME_OF_DAY",
    "Date": "DATE LDATE", "DateTime": "DATE_AND_TIME DATETIME DT DTL LDT LDATE_AND_TIME",
}
_TYPE_MAP = {_token(a): canonical for canonical, aliases in _TYPES.items() for a in aliases.split()}


def type_info(text: str) -> tuple[str, int | None, int | None]:
    """Return canonical type, MCGS kind and declared string capacity."""
    name = text.strip().upper().replace(" ", "")
    string = re.fullmatch(r"(W?STRING|W?CHAR|字符串|宽字符串)(?:\[(\d+)\]|\((\d+)\))?", name)
    if string:
        base, square, paren = string.groups()
        size = int(square or paren) if square or paren else (1 if base.endswith("CHAR") else None)
        if size is not None and not 1 <= size <= 2**31 - 1:
            return "Unknown", None, None
        return ("WString" if base.startswith(("W", "宽")) else "String"), 3, size
    kind = _TYPE_MAP.get(_token(name))
    if kind is None:
        return "Unknown", None, None
    return kind, 1 if kind == "Bool" else 2, None


def access_mode(value: str, default: str = "RW") -> str:
    key = _token(value or "")
    if not key:
        return default
    for mode, aliases in (
        ("RW", ("rw", "wr", "readwrite", "读写", "可读写", "可读可写")),
        ("RO", ("ro", "r", "read", "readonly", "只读", "读", "仅读", "可读")),
        ("WO", ("wo", "w", "write", "writeonly", "只写", "写", "仅写", "可写")),
        ("NONE", ("none", "noaccess", "denied", "禁止", "不可访问", "无")),
    ):
        if key in aliases:
            return mode
    raise ValueError(f"Invalid access: {value!r}")


def _vendor(value: str) -> str:
    key = _token(value)
    if not key:
        return ""
    if key.startswith(("siemens", "西门子", "s7200", "s7300", "s7400", "s71200", "s71500")) or key in {"s7", "smart"}:
        return "siemens"
    if key.startswith(("mitsubishi", "三菱", "fx", "iqr", "melsec")) or key in {"q", "q系列"}:
        return "mitsubishi"
    if key.startswith(("xinje", "信捷")) or key in {"xc", "xd", "xl"}:
        return "xinje"
    if key.startswith("modbus") or key in {"rtu", "莫迪康", "莫德巴斯"}:
        return "modbus"
    if key in {"codesys", "codesysplcopen", "iec", "plcopen"}:
        return "codesys"
    raise ValueError(f"Unknown PLC vendor: {value!r}")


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


def matches_filter(filters: dict, container: str, path: str, vendor: str = "") -> bool:
    if vendor:
        allowed = _values(filters, "include_vendors", "vendors", "vendor")
        denied = _values(filters, "exclude_vendors")
        if (allowed and vendor not in map(_vendor, allowed)) or vendor in map(_vendor, denied):
            return False
    group, name = container.casefold(), path.casefold()
    allowed = _values(filters, "include_containers", "include_groups", "groups", "group")
    if (allowed and group not in allowed) or group in _values(filters, "exclude_containers", "exclude_groups"):
        return False
    paths = [name, name.rsplit(".", 1)[-1]]
    if group and group + "." in name:
        paths.append(name.split(group + ".", 1)[1])
    prefixes = _values(filters, "include_prefixes", "prefixes", "prefix")
    excluded = _values(filters, "exclude_prefixes")
    return (not prefixes or any(p.startswith(prefixes) for p in paths)) and not any(
        p.startswith(excluded) for p in paths
    )


def _infer(address: str) -> str:
    if re.fullmatch(r"[IQM]X?\d+\.\d+", address) or address.startswith(
            ("DB", "%", "V", "MB", "MW", "MD", "IB", "IW", "ID", "QB", "QW", "QD")):
        return "siemens"
    if address.startswith(("HD", "HM", "SD")):
        return "xinje"
    if re.fullmatch(r"[XYMDWL][0-9A-F]+(?:\.[0-9A-F]+)?", address):
        return "mitsubishi"
    if address.startswith("HR") or address[:1].isdigit():
        return "modbus"
    raise ValueError(f"Unknown address: {address!r}")


def _number(digits: str, base: int = 10, limit: int = 2**31 - 1) -> int:
    number = int(digits, base)
    if not 0 <= number <= limit:
        raise ValueError(f"Address component outside range: {digits}")
    return number


def _siemens(value: str) -> dict:
    db = re.fullmatch(r"%?DB(\d+)\.DB([XBWD])(\d+)(?:\.(\d+))?", value)
    if db:
        number, size, offset, bit = db.groups()
        number = _number(number, limit=65535)
        if not number or (size == "X") != (bit is not None):
            raise ValueError(f"Invalid DB address: {value}")
        area, register = "DB", "DB" + size
        prefix = f"DB{number}.{register}"
    else:
        match = re.fullmatch(r"%?([IQMV])([XBWD]?)(\d+)(?:\.(\d+))?", value)
        if not match:
            raise ValueError(f"Invalid S7 address: {value}")
        area, size, offset, bit = match.groups()
        if (size in ("", "X")) != (bit is not None):
            raise ValueError(f"Invalid S7 bit address: {value}")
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
    match = re.fullmatch(r"%([IQM])([XBWDL]?)(\d+)(?:\.(\d+))?", value)
    if not match:
        raise ValueError(f"Invalid IEC location: {value}")
    area, width, offset, bit = match.groups()
    if not width:
        width = "X" if bit is not None else "B"
    if width != "X" and bit is not None:
        raise ValueError(f"Invalid IEC bit address: {value}")
    index = _number(offset)
    if width == "X" and bit is None:
        byte, sub = divmod(index, 8)
    else:
        byte = index * {"X": 1, "B": 1, "W": 2, "D": 4, "L": 8}[width]
        sub = None if bit is None else _number(bit, limit=7)
    address = f"%{area}{width}{index}" if sub is None else f"%{area}X{byte}.{sub}"
    return dict(logical_address=address, address_area=area, register_type=area + width,
                byte_offset=byte, bit_offset=sub, byte_order=None)


def _device(value: str, vendor: str, model: str) -> dict:
    match = re.fullmatch(r"(HD|SD|HM|[XYMDWL])([0-9A-F]+)(?:\.([0-9A-F]+))?", value)
    if not match:
        raise ValueError(f"Invalid {vendor} address: {value}")
    area, digits, suffix = match.groups()
    mitsubishi = vendor == "mitsubishi"
    if area not in ({"X", "Y", "M", "D", "L", "W"} if mitsubishi else {"X", "Y", "M", "HM", "D", "HD", "SD"}):
        raise ValueError(f"Invalid {vendor} device: {area}")
    base = 10
    if area in ("X", "Y"):
        base = 8 if not mitsubishi or "fx" in _token(model) else 16
    elif area == "W":
        base = 16
    index = _number(digits, base)
    logical = area + (format(index, "X") if base == 16 else format(index, "o") if base == 8 else str(index))
    if area in {"M", "HM", "X", "Y", "L"}:
        if suffix is not None:
            raise ValueError(f"Bit device cannot have a suffix: {value}")
        byte, bit = divmod(index, 8)
    else:
        byte = index * 2
        bit = None
        if suffix is not None:
            bit = _number(suffix, 16 if re.search("[A-F]", suffix) else 10, 15)
            logical += f".{bit}"
    return dict(logical_address=logical, address_area=area, register_type=area,
                byte_offset=byte, bit_offset=bit, byte_order="little")


_MODBUS = {"0": "Coil", "1": "DiscreteInput", "3": "InputRegister", "4": "HoldingRegister"}


def _modbus(value: str) -> dict:
    if value.startswith("HR") and value[2:].isdigit():
        code, digits = "4", value[2:]
    elif match := re.fullmatch(r"([0134])X(\d{1,5})", value):
        code, digits = match.groups()
    elif re.fullmatch(r"[0134]\d{4,5}", value):
        code, digits = value[0], value[1:]
    elif re.fullmatch(r"\d{1,4}", value):  # Numeric spreadsheet cells lose leading zeroes.
        code, digits = "0", value
    else:
        raise ValueError(f"Invalid Modbus reference: {value}")
    number = _number(digits, limit=65536)
    if not number:
        raise ValueError("Modbus reference numbers start at 1")
    index = number - 1
    byte, bit = divmod(index, 8) if code in "01" else (index * 2, None)
    return dict(logical_address=f"{code}{number:04d}", address_area=code + "x",
                register_type=_MODBUS[code], byte_offset=byte, bit_offset=bit, byte_order="big")


def parse_address(text: str, vendor: str = "") -> dict:
    """Normalize a location to keyword arguments for CanonicalTagIR."""
    value = text.strip().upper()
    if not value or len(value) > 80 or not value.isascii():
        raise ValueError(f"Invalid address: {text!r}")
    family = _vendor(vendor) or _infer(value)
    if family == "siemens":
        return _siemens(value)
    if family == "codesys":
        return _iec_address(value)
    if family == "modbus":
        return _modbus(value)
    return _device(value, family, vendor)


_HEADERS = {
    "cpu": ("CPU", "CPU名", "CPU名称", "CPU name", "PLC", "PLC名", "PLC名称", "PLC name",
            "控制器", "控制器名", "控制器名称", "controller", "controller name", "设备", "设备名", "设备名称",
            "device", "device name"),
    "name": ("变量名", "变量名称", "名称", "点名", "符号", "符号名", "标签", "标签名", "name",
             "tag", "tag name", "variable", "variable name", "symbol", "symbolic name"),
    "type": ("数据类型", "变量类型", "类型", "datatype", "type", "iec_type"),
    "address": ("地址", "变量地址", "逻辑地址", "寄存器地址", "绝对地址", "地址偏移", "address",
                "logicaladdress", "absolute address", "plc address", "addr"),
    "access": ("读写", "读写属性", "读写权限", "访问权限", "权限", "access", "access mode", "read/write", "rw"),
    "comment": ("注释", "变量注释", "描述", "说明", "备注", "comment", "comments", "description", "remark"),
    "group": ("分组", "所属分组", "组名", "组", "变量组", "块", "数据块", "group", "group name", "db", "container"),
    "vendor": ("PLC厂商", "厂商", "厂家", "品牌", "PLC品牌", "vendor", "PLC vendor", "manufacturer", "brand"),
    "byte_order": ("字节序", "字节顺序", "byte order", "endianness"),
    "length": ("长度", "字符串长度", "length", "string length"),
}
_HEADER_NAMES = {_token(alias): key for key, aliases in _HEADERS.items() for alias in aliases}


def _text_runs(node: ET.Element) -> str:
    # Ignore phonetic guides, but retain text split over rich-text runs.
    return "".join(t.text or "" for t in node.findall("{*}t") + node.findall("{*}r/{*}t"))


def _xlsx_rows(data: bytes):
    with ZipFile(BytesIO(data)) as archive:
        names = archive.namelist()

        def document(name: str) -> ET.Element:
            if names.count(name) != 1:
                raise ValueError(f"Missing or duplicate OOXML part: {name}")
            if archive.getinfo(name).file_size > _MAX_FILE:
                raise ValueError(f"OOXML part too large: {name}")
            return read_xml(archive.read(name))

        shared = []
        if "xl/sharedStrings.xml" in names:
            shared = [_text_runs(si) for si in document("xl/sharedStrings.xml").findall("{*}si")]
        sheet = document("xl/worksheets/sheet1.xml")
        sheet_data = sheet.find("{*}sheetData")
        if sheet_data is None:
            raise ValueError("Missing sheetData")
        for ordinal, row in enumerate(sheet_data.findall("{*}row"), start=1):
            row_no = int(row.get("r", ordinal))
            cells = {}
            column = 0
            for cell in row.findall("{*}c"):
                if "r" in cell.attrib:
                    match = re.fullmatch(r"([A-Z]{1,3})([1-9]\d*)", cell.get("r", "").upper())
                    if not match or int(match[2]) != row_no:
                        raise ValueError(f"Invalid XLSX cell reference in row {row_no}")
                    column = 0
                    for ch in match[1]:
                        column = column * 26 + ord(ch) - 64
                else:
                    column += 1
                if column in cells or column > _MAX_COLUMNS:
                    raise ValueError(f"Duplicate or excessive XLSX column in row {row_no}")
                kind = cell.get("t", "n")
                value = cell.findtext("{*}v") or ""
                if cell.find("{*}f") is not None or kind == "e":
                    raise ValueError(f"Formula/error cell in row {row_no}, column {column}")
                if kind == "s":
                    if not value.isdigit() or int(value) >= len(shared):
                        raise ValueError(f"Invalid shared string index in row {row_no}")
                    value = shared[int(value)]
                elif kind == "inlineStr":
                    inline = cell.find("{*}is")
                    value = "" if inline is None else _text_runs(inline)
                elif kind == "n" and re.fullmatch(r"\d+\.0+", value):
                    value = value.partition(".")[0]
                cells[column] = value
            yield row_no, [cells.get(i, "") for i in range(1, max(cells, default=0) + 1)]


def _rows(path: Path, receipt: dict):
    with path.open("rb") as stream:
        data = stream.read(_MAX_FILE + 1)
    if len(data) > _MAX_FILE:
        raise ValueError("Input exceeds 64 MiB")
    if path.suffix.lower() == ".xlsx":
        receipt["encoding"] = "OOXML"
        yield from _xlsx_rows(data)
        return
    try:
        content = data.decode("utf-8-sig")
        receipt["encoding"] = "utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8"
    except UnicodeDecodeError:
        content = data.decode("gbk")
        receipt["encoding"] = "gbk"
    if "\0" in content:
        raise ValueError("NUL in input table")
    delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
    reader = csv.reader(StringIO(content, newline=""), delimiter=delimiter, strict=True)
    for row in reader:
        yield reader.line_num, row


def _table(path: Path, receipt: dict):
    headers = {}
    for ordinal, (number, row) in enumerate(_rows(path, receipt), 1):
        if ordinal > _MAX_ROWS or len(row) > _MAX_COLUMNS:
            raise ValueError("Table exceeds row or column limit")
        if not any(s.strip() for s in row):
            continue
        if not headers:
            names = [_HEADER_NAMES.get(_token(s)) for s in row]
            if "address" not in names:
                if ordinal >= 32:
                    raise ValueError("Missing address header")
                continue
            for column, name in enumerate(names):
                if name is not None:
                    if name in headers:
                        raise ValueError(f"Duplicate header: {name}")
                    headers[name] = column
            receipt["header_row"] = number
            continue
        fields = {key: row[i].strip() if i < len(row) else "" for key, i in headers.items()}
        if "comment" in fields and path.suffix.lower() == ".xlsx":
            # Excel can escape CR in an otherwise literal CRLF. Decode only
            # once so an escaped underscore in "_x005F_x000D_" stays literal.
            fields["comment"] = re.sub(r"_x(000D|000A|005F)_", lambda m: chr(int(m[1], 16)),
                                       fields["comment"], flags=re.I)
        if any(fields.values()):
            yield number, fields
    if not headers:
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


def _row_model(row, filters):
    model = row.get("vendor") or filters.get("default_vendor", "")
    # A singular vendor filter can disambiguate X/Y/M/D, not other families.
    if not model and isinstance(filters.get("vendor"), str) and re.fullmatch(
            r"(?:[XY][0-9A-F]+|M\d+|D\d+(?:\.[0-9A-F]+)?)", row["address"].upper()):
        hint = filters["vendor"]
        if _vendor(hint) in {"mitsubishi", "xinje"}:
            model = hint
    return model


def inspect_tabular_cpus(project: Path, *, plc_filter: dict) -> list[dict]:
    """Read the table once without creating IR objects or opening Excel."""
    path = Path(project)
    if path.suffix.lower() not in TabularPlcAdapter.capabilities.project_extensions:
        raise ValueError("Expected .csv, .tsv or .xlsx")
    if not isinstance(plc_filter.get("default_vendor", ""), str):
        raise ValueError("Invalid default_vendor")
    stamp = source_stamp(path)
    targets = {}
    try:
        for _, row in _table(path, {}):
            cpu = row.get("cpu", "")
            key = cpu.casefold()
            if key not in targets:
                targets[key] = dict(name=cpu, vendors=set(), groups=set(), dbs=set(), count=0)
            target = targets[key]
            model = _row_model(row, plc_filter)
            vendor = _vendor(model) or _infer(row["address"].upper())
            where = parse_address(row["address"], model)
            group = row.get("group", "")
            symbol = row.get("name") or where["logical_address"]
            target["vendors"].add(vendor)
            symbolic = f"{group}.{symbol}" if group else symbol
            if not matches_filter(plc_filter, group or vendor, symbolic, vendor):
                continue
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
        summary = f"{vendors} · {target['count']} 个标签 · {len(groups)} 个分组"
        if groups:
            summary += "（" + "、".join(groups[:6]) + ("…" if len(groups) > 6 else "") + "）"
        cpus.append(dict(name=target["name"] or path.stem, db_count=len(target["dbs"]),
                         tag_table_count=len(groups), udt_count=0, summary=summary))
    return cpus


def _default_type(where: dict) -> str:
    if where["bit_offset"] is not None:
        return "BOOL"
    register = where["register_type"]
    if register in {"HoldingRegister", "InputRegister", "D", "W", "HD", "SD"}:
        return "WORD"
    return {"B": "BYTE", "W": "WORD", "D": "DWORD", "L": "LWORD"}.get(register[-1], "WORD")


def _byte_order(value: str) -> str:
    order = _token(value)
    if order in {"big", "be", "bigendian", "大端"}:
        return "big"
    if order in {"little", "le", "littleendian", "小端"}:
        return "little"
    if order in {"abcd", "badc", "cdab", "dcba"}:
        return order.upper()
    raise ValueError(f"Invalid byte order: {value!r}")


class TabularPlcAdapter(IPlcSourceAdapter):
    """Collect an entire file. Reject incomplete input rather than planning false deletions.

    Set strict=False only to review valid rows alongside last_receipt diagnostics.
    Use plc_filter.default_vendor for ambiguous X/Y/M/D or FX addressing.
    """
    platform = "tabular_plc"
    capabilities = PlcCapabilities(platform, (".csv", ".tsv", ".xlsx"), ("absolute", "hybrid"),
                                   "", "CSV / TSV / Excel sheet1", False)

    def __init__(self, *, strict: bool = True, retain_filtered: bool = False):
        self.strict = strict
        self.retain_filtered = retain_filtered
        self.last_receipt = {}

    def collect(self, binding: BindingConfig, *, raw_root: str | Path | None = None,
                force_full: bool = False) -> list[CanonicalTagIR]:
        path = Path(raw_root or binding.plc_project_path)
        filters = binding.plc_filter
        report = self.last_receipt = {
            "ok": False, "platform": self.platform, "source_file": str(path), "diagnostics": [],
            "tag_count": 0, "row_count": 0, "invalid_count": 0, "duplicate_count": 0, "filtered_count": 0,
        }
        try:
            path = path.resolve()
            report["source_file"] = str(path)
            if raw_root is not None and path.is_dir():
                files = [f for f in path.iterdir() if f.is_file() and f.suffix.lower() in self.capabilities.project_extensions]
                if len(files) != 1:
                    raise ValueError("Expected exactly one tabular input")
                path = files[0]
                report["source_file"] = str(path)
            if path.suffix.lower() not in self.capabilities.project_extensions:
                raise ValueError("Expected .csv, .tsv or .xlsx")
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
        report.update(ok=not errors, tag_count=len(rows),
                      eligible_count=sum(t.eligibility == "eligible" for t in rows))
        if errors:
            first = next(d for d in report["diagnostics"] if d["severity"] == "error")
            message = f"{errors} invalid or duplicate rows, first at row {first['row']}: {first['message']}"
            report.update(error_code=first["code"], error=message)
            if self.strict:
                raise ValueError(message)
        return rows

    def _collect_rows(self, path: Path, stamp: str, filters: dict, report: dict, requested: str):
        selected, seen, duplicates = {}, {}, set()
        orders, counts = Counter(), Counter()
        default_vendor = filters.get("default_vendor", "")
        only_eligible = filters.get("eligible_only", filters.get("only_eligible", False))
        if not isinstance(only_eligible, bool) or not isinstance(default_vendor, str):
            raise ValueError("Invalid eligible_only or default_vendor")
        cpus = {}
        chosen = requested.strip().casefold()
        for row_no, row in _table(path, report):
            cpu = row.get("cpu", "")
            cpus.setdefault(cpu.casefold(), cpu)
            if cpu and chosen and cpu.casefold() != chosen:
                continue
            report["row_count"] += 1
            address, name = row["address"], row.get("name", "")
            model = _row_model(row, filters)
            group = row.get("group", "")

            def note(code, message, severity="error"):
                report["diagnostics"].append(dict(code=code, row=row_no, name=name, address=address,
                                                  severity=severity, message=message))

            try:
                vendor = _vendor(model) or _infer(address.upper())
                where = parse_address(address, model)
            except ValueError as exc:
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
            identity = symbolic.casefold()
            if identity in seen:
                note("duplicate_name", f"Duplicate {symbolic!r}, first at row {seen[identity]}")
                report["duplicate_count"] += 1
                duplicates.add(identity)
                continue
            seen[identity] = row_no
            order = orders[container.casefold()]
            orders[container.casefold()] += 1
            counts[vendor] += 1
            excluded = not matches_filter(filters, container, symbolic, vendor)
            if excluded:
                report["filtered_count"] += 1
                if not self.retain_filtered:
                    continue
            read_only = where["address_area"] in ("I", "X") or where["register_type"] in ("DiscreteInput", "InputRegister")
            try:
                if row.get("byte_order"):
                    where["byte_order"] = _byte_order(row["byte_order"])
                access = access_mode(row.get("access", ""), "RO" if read_only else "RW")
                if read_only and access == "WO":
                    raise ValueError("A read-only input cannot be write-only")
                if read_only and access == "RW":
                    note("read_only_input", "Input access limited to RO", "warning")
                    access = "RO"
                iec_type = row.get("type") or _default_type(where)
                canonical, kind, length = type_info(iec_type)
                if row.get("length") and kind == 3:
                    capacity = int(row["length"])
                    if not 1 <= capacity <= 2**31 - 1 or length not in (None, capacity):
                        raise ValueError("Invalid or conflicting string length")
                    length = capacity
            except ValueError as exc:
                note("invalid_metadata", str(exc))
                report["invalid_count"] += 1
                continue

            visible = access != "NONE"
            reasons = []
            if not visible:
                reasons.append("access_denied")
            if canonical == "Unknown":
                reasons.append("unknown_type")
                note("unknown_type", f"Unrecognized type {iec_type}", "warning")
            elif where["bit_offset"] is not None and canonical != "Bool":
                reasons.append("bit_type_mismatch")
                note("bit_type_mismatch", f"Bit address with {iec_type}", "warning")
            eligibility = "excluded" if not visible else "pending_validation" if reasons else "eligible"
            if excluded:
                reasons.append("binding_filter")
                if eligibility == "eligible":
                    eligibility = "excluded"
            if only_eligible and eligibility != "eligible" and not self.retain_filtered:
                report["filtered_count"] += 1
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
                iec_type=iec_type, canonical_type=canonical, mcgs_kind=kind, string_length=length,
                access=access if visible else "RO", external_accessible=visible, external_visible=visible,
                external_writable=access in ("WO", "RW"), comment=normalize_comment(row.get("comment")),
                comment_available="comment" in row,
                eligibility=eligibility, exclusion_reasons=reasons, source_file=str(path),
                source_modified_utc=stamp, **where)
        report["resolved_cpu"] = choose_cpu(requested, cpus.values(), path.stem)
        if "" in cpus and len(cpus) > 1:
            raise ValueError("表格包含未指定 CPU 的行，请补全 CPU 列")
        report["vendor_counts"] = dict(counts)
        return [tag for key, tag in selected.items() if key not in duplicates]
