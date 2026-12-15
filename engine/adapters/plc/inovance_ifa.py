"""Inovance FreeTag source. Only the installed read-only exporter talks to iFA.

Compiled projects and PLCopen XML are exported by plc_export_tags.py. Existing
flat manifests and FreeTag Symbolconfiguration XML can be replayed offline.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from functools import lru_cache
import gzip
import hashlib
from io import BytesIO, StringIO
from itertools import product
import json
import math
import ntpath
import os
from pathlib import Path
import re
import runpy
import stat
import struct
import subprocess
import sys
import tempfile
from time import monotonic
from uuid import uuid4
import xml.etree.ElementTree as ET
import zlib

from engine.bridge_paths import bridge_root
from engine.core.comments import normalize_comment
from engine.ir.models import BindingConfig, CanonicalTagIR
from .base import IPlcSourceAdapter, PlcCapabilities
from .variable_comments import localized_comment, plcopen_comment


_IEC = {
    "BOOL": "Bool", "BIT": "Bool", "BYTE": "Byte", "WORD": "Word", "DWORD": "DWord",
    "SINT": "Int8", "USINT": "UInt8", "INT": "Int16", "UINT": "UInt16",
    "DINT": "Int32", "UDINT": "UInt32", "LINT": "Int64", "ULINT": "UInt64", "LWORD": "UInt64",
    "REAL": "Float32", "LREAL": "Float64", "TIME": "Time", "LTIME": "Time", "STIME": "Time", "DATE": "Date",
    "DT": "DateTime", "DATEANDTIME": "DateTime", "TOD": "Time", "TIMEOFDAY": "Time",
}
_CIP = dict(enumerate(("BOOL", "SINT", "INT", "DINT", "LINT", "USINT", "UINT", "UDINT",
                       "ULINT", "REAL", "LREAL", "STIME", "DATE", "TIME_OF_DAY", "DATE_AND_TIME",
                       "STRING", "BYTE", "WORD", "DWORD", "LWORD"), 0xC1))
_ACCESS = {
    "ro": "RO", "r": "RO", "read": "RO", "readonly": "RO", "0": "RO",
    "wo": "WO", "w": "WO", "write": "WO", "writeonly": "WO", "1": "WO",
    "rw": "RW", "readwrite": "RW", "public": "RW", "2": "RW",
}
_MANIFEST = "plc_tags_manifest.json"
_SYMBOLS = "plc_symbols.xml"
_ADDRESS = "http://127.0.0.1:9000"
# -I drops the script directory too. Restore only the trusted sibling imports
# needed by plc_export_tags, never the working directory or the PLC project.
_BOOTSTRAP = (
    "import pathlib,runpy,sys;sys.argv.pop(0);"
    "sys.path.insert(0,str(pathlib.Path(sys.argv[0]).parent));"
    "runpy.run_path(sys.argv[0],run_name='__main__')"
)
_LIVE_BOOTSTRAP = (
    "import pathlib,sys;sys.argv.pop(0);"
    "sys.path.insert(0,sys.argv.pop(0));"
    "from engine.adapters.plc.inovance_ifa import _export_live;"
    "sys.path.insert(0,str(pathlib.Path(sys.argv[0]).parent));"
    "import plc_export_tags;raise SystemExit(_export_live(plc_export_tags,sys.argv[1:]))"
)


def normalize_iec(iec_type: str | int) -> tuple[str, int | None, int | None]:
    """Map IEC, T_* and CIP atomic types to canonical type, HMI kind and string length."""
    name = str(iec_type).strip().upper().removeprefix("T_").removeprefix("CIP_")
    if re.fullmatch(r"0X[0-9A-F]{2}|\d{3}", name):
        name = _CIP.get(int(name, 16 if name.startswith("0X") else 10), "")
    string = re.fullmatch(r"(W?STRING)\s*(?:\(\s*(\d+)\s*\)|\[\s*(\d+)\s*\]|(\d+))?", name)
    if string:
        length = int(string[2] or string[3] or string[4] or 80)
        return ("WString" if string[1] == "WSTRING" else "String", 3, length)
    canonical = _IEC.get(name.replace("_", ""))
    if not canonical:
        return "Unknown", None, None
    return canonical, 1 if canonical == "Bool" else 2, None


def _digest(file: Path) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _parts(symbol):
    parts = []
    for part in symbol.split("."):
        name, _, dimensions = part.partition("[")
        if not name or "]" in name:
            raise ValueError(f"无效的 FreeTag 路径 {symbol!r}")
        parts.append(name)
        for group in dimensions.split("[") if "[" in part else ():
            if not re.fullmatch(r"-?\d+(?:,\s*-?\d+)*\]", group):
                raise ValueError(f"数组下标格式错误 {symbol}")
            parts.append([int(value) for value in group[:-1].split(",")])
    return parts


def _bounds(rows):
    """Infer array bounds from the complete unfiltered leaf inventory."""
    limits = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("plc_tag"), str):
            raise ValueError("FreeTag 清单必须包含有效的 plc_tag")
        row["symbol_parts"] = _parts(row["plc_tag"])
        prefix = []
        dims = []
        for index, segment in enumerate(row["symbol_parts"]):
            if isinstance(segment, list):
                bounds = limits.setdefault(tuple(prefix), [[n, n] for n in segment])
                if len(bounds) != len(segment):
                    raise ValueError("同一 FreeTag 数组的维数不一致")
                for pair, value in zip(bounds, segment):
                    pair[:] = [min(pair[0], value), max(pair[1], value)]
                dims.append({"part_index": index, "bounds": bounds})
                prefix.append(None)
            else:
                prefix.append(segment)
        row.setdefault("array_dimensions", dims)


def _filters(options):
    def values(key):
        items = options.get(key, [])
        if isinstance(items, str):
            items = [items]
        if not isinstance(items, list) or not all(isinstance(item, str) and item for item in items):
            raise ValueError(f"plc_filter.{key} 须为非空字符串或字符串数组")
        return tuple(item.casefold() for item in items)

    included = values("include_gvls") + values("include_containers")
    excluded = values("exclude_gvls") + values("exclude_containers")
    prefixes, rejected = values("include_prefixes"), values("exclude_prefixes")

    def select(gvl, path):
        group, name = gvl.casefold(), path.casefold()
        return ((not included or group in included) and group not in excluded and
                (not prefixes or name.startswith(prefixes)) and not name.startswith(rejected))
    return select


def _tags(manifest, source, options, baseline):
    rows = manifest.get("tags")
    if not isinstance(rows, list) or not rows:
        raise ValueError("FreeTag 清单为空或缺少 tags，不能据此推断全部变量已删除")
    if manifest.get("summary", {}).get("flat_tag_count", len(rows)) != len(rows):
        raise ValueError("FreeTag 清单的平铺数量与实际标签数不符")
    _bounds(rows)
    select = _filters(options)
    tags, seen, order = [], set(), Counter()
    stamp = datetime.fromtimestamp(source.stat().st_mtime, timezone.utc).isoformat()
    for row in rows:
        symbol, parts = row["plc_tag"], row["symbol_parts"]
        group = row.get("gvl") or (parts[1] if len(parts) >= 3 else parts[0])
        if not isinstance(group, str) or not group or symbol.casefold() in seen:
            raise ValueError(f"FreeTag 路径重复或容器无效: {symbol}")
        if len(parts) >= 3 and str(parts[1]).casefold() != group.casefold():
            raise ValueError(f"FreeTag 容器与标签路径不符: {symbol}")
        seen.add(symbol.casefold())
        order[group] += 1
        iec = str(row.get("iec_type") or row.get("typeclass") or row.get("cip_type") or "")
        canonical, kind, length = normalize_iec(iec)
        if kind == 3 and row.get("string_length") is not None:
            explicit = row["string_length"]
            if type(explicit) is not int or explicit < 1 or (re.search(r"STRING.*\d", iec.upper())
                                                             and explicit != length):
                raise ValueError(f"FreeTag 字符串长度不一致: {symbol}")
            length = explicit
        access = _ACCESS.get(re.sub(r"[\s_-]", "", str(row.get("access", "")).lower()))
        status, reasons = "eligible", []
        accessible, visible = row.get("external_accessible", True), row.get("external_visible", True)
        if accessible is False or visible is False:
            status, reasons = "excluded", ["external_access_denied" if not accessible else "external_visibility_denied"]
        elif kind is None or length == 0 or iec.upper().removeprefix("T_") in (
                "BIT", "LTIME", "STIME", "DATE", "TOD", "TIME_OF_DAY"):
            status, reasons = "pending_validation", ["unsupported_iec_type"]
        elif row.get("mcgs_kind") not in (None, kind):
            status, reasons = "pending_validation", ["mcgs_kind_mismatch"]
        elif not access or accessible is not True or visible is not True:
            status, reasons = "pending_validation", ["unresolved_external_access"]
        elif row.get("external_writable") is False and access == "RW":
            access = "RO"
        elif row.get("external_writable") is False and access == "WO":
            status, reasons = "excluded", ["external_access_denied"]
        writable = access in ("RW", "WO") and row.get("external_writable") is not False
        if not select(group, symbol):
            status, reasons = "excluded", [*reasons, "binding_filter"]
        values = row.get("comments_by_locale") or row.get("comments") or {}
        localized, comments = localized_comment(values if isinstance(values, dict) else {})
        raw_comment = row.get("comment")
        available = raw_comment is not None or bool(comments)
        comment = localized if raw_comment is None else normalize_comment(raw_comment)
        # Compiled exports can omit documentation. Missing is not a request to clear it.
        previous = baseline.get(("ifa::" + symbol).casefold())
        if previous and not available:
            comment, comments = previous.comment, previous.comments_by_locale.copy()
        tags.append(CanonicalTagIR(
            platform="inovance_ifa", addressing_mode="symbolic", canonical_key="ifa::" + symbol,
            symbolic_path=symbol, symbol_parts=parts, container_name=group,
            container_kind=(row.get("container_kind") or "GVL").casefold(), member_order=order[group],
            iec_type=iec, canonical_type=canonical, mcgs_kind=kind, string_length=length,
            array_dimensions=row["array_dimensions"], access=access or "RO", external_accessible=accessible,
            external_visible=visible, external_writable=writable, eligibility=status,
            exclusion_reasons=reasons, comment=comment, comments_by_locale=comments,
            comment_available=available,
            source_file=str(source), source_modified_utc=stamp,
        ))
    return tags


def _xml(path):
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"无效的汇川 XML: {exc}") from exc
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    return root


def _symbol_manifest(xml):
    """Flatten native FreeTag XML when the supplied export has no JSON sidecar."""
    root = _xml(xml)
    if root.tag != "Symbolconfiguration":
        raise ValueError("需要 FreeTag Symbolconfiguration XML")
    definitions = {node.attrib["name"]: node for node in root.findall("./TypeList/*")}
    rows = []

    def walk(node, prefix="", access="public", stack=(), comment=None):
        if len(stack) > 64 or len(rows) >= 200_000:
            raise ValueError("FreeTag 展开超出限制")
        name = node.get("iecname") or node.get("name")
        if node.tag in ("Node", "UserDefElement"):
            declared = plcopen_comment(node)
            if declared is not None:
                comment = declared
            prefix = f"{prefix}.{name}" if prefix else name
            if node.get("access", "public").casefold() != "public":
                access = node.get("access")
            if node.findall("Node"):
                for child in node.findall("Node"):
                    walk(child, prefix, access, stack)
                return
            key = node.get("type")
            if key not in definitions or key in stack:
                raise ValueError(f"未知或递归的 FreeTag 类型 {key}")
            walk(definitions[key], prefix, access, (*stack, key), comment)
        elif node.tag == "TypeSimple":
            _, kind, _ = normalize_iec(name)
            parts = prefix.split(".")
            group = parts[1] if len(parts) >= 3 else parts[0]
            rows.append(dict(plc_tag=prefix, iec_type=name, access=access, mcgs_kind=kind,
                             gvl=group, container_kind="GVL", comment=comment))
        elif node.tag == "TypeUserDef":
            for child in node.findall("UserDefElement"):
                walk(child, prefix, access, stack, comment)
        elif node.tag == "TypeArray":
            base = node.get("basetype")
            ranges = [range(int(d.attrib["minrange"]), int(d.attrib["maxrange"]) + 1)
                      for d in node.findall("ArrayDim")]
            if (not ranges or base not in definitions or base in stack or
                    not 0 < math.prod(map(len, ranges)) <= 200_000):
                raise ValueError(f"无效的 FreeTag 数组 {name}")
            for point in product(*ranges):
                walk(definitions[base], f"{prefix}[{','.join(map(str, point))}]", access, (*stack, base), comment)
        else:
            raise ValueError(f"不支持的 FreeTag 类型 {node.tag}")

    for node in root.findall("./NodeList/Node"):
        walk(node)
    device = root.find("./Header/ProjectInfo")
    return {"source": f"freetag:{xml.name}", "summary": {"flat_tag_count": len(rows)}, "tags": rows,
            "project": {"device_name": device.get("devicename") if device is not None else None}}


def _plcopen_comments(source, data):
    # The native exporter preserves symbols and offsets but omits documentation.
    root = _xml(source)
    definitions = {node.get("name", "").casefold(): node.find("baseType")
                   for node in root.findall("./types/dataTypes/dataType")}
    groups = {}
    for group in root.findall("./addData/data/globalVars") + root.findall("./types/pous/pou"):
        name = group.get("name", "").casefold()
        if group.get("pouType", "").casefold() == "functionblock":
            definitions[name] = group.find("interface")
        else:
            groups[name] = group

    @lru_cache(maxsize=None)
    def declarations(container):
        fields = {}
        for variable in container.iter("variable"):
            fields.setdefault(variable.get("name", "").casefold(), variable)
        return fields

    @lru_cache(maxsize=None)
    def member_type(variable):
        node = variable.find("type")
        seen = set()
        while node is not None and len(node) and node not in seen:
            seen.add(node)
            if node.tag == "interface":
                return node
            base = node[0]
            if base.tag in ("struct", "union"):
                return base
            if base.tag == "array":
                node = base.find("baseType")
            elif base.tag == "derived":
                node = definitions.get(base.get("name", "").casefold())
            else:
                break
        return None

    @lru_cache(maxsize=None)
    def annotation(group, path):
        container = groups.get(group)
        comment = None
        for part in path:
            if container is None:
                break
            variable = declarations(container).get(part)
            if variable is None:
                break
            specific = plcopen_comment(variable)
            if specific is not None:
                comment = specific
            container = member_type(variable)
        return comment

    for row in data["tags"]:
        parts = tuple(p.split("[", 1)[0].casefold() for p in row["plc_tag"].split(".")[2:])
        comment = annotation(row.get("gvl", "").casefold(), parts)
        if comment is not None:
            row.setdefault("comment", comment)


def _export_live(exporter, args):
    """Inside the isolated export process, reuse the exact read-only RPC response.

    The installed exporter flattens the symbol model without documentation.
    Capture its input in memory only. A second RPC could return another revision.
    """
    manifest = Path(args[args.index("--manifest-out") + 1])
    if manifest != Path.cwd() / _MANIFEST:
        raise ValueError("汇川实时导出须使用本次隔离目录")
    parse = exporter.load_model_from_plcopen_xml
    source = None

    def retain(xml_text, **kwargs):
        nonlocal source
        if source is not None:
            raise ValueError("汇川实时导出返回多个工程快照")
        source = xml_text
        return parse(xml_text, **kwargs)

    exporter.load_model_from_plcopen_xml = retain
    try:
        result = exporter.main(args)
    finally:
        exporter.load_model_from_plcopen_xml = parse
    if not result and source is not None:
        data = json.loads(manifest.read_text("utf-8-sig"))
        _plcopen_comments(StringIO(source.lstrip("\ufeff")), data)
        manifest.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    return result


def _local_path(path, *, allow_missing=False):
    """Reject network/device names before stat and check each component before descending."""
    path = Path(path)
    drive, tail = ntpath.splitdrive(str(path))
    if (drive.startswith(("\\", "/")) or (drive and not tail.startswith(("\\", "/")))
            or ":" in tail or ".." in path.parts
            or getattr(ntpath, "isreserved", lambda _: False)(str(path))):
        raise ValueError("汇川探测仅支持本机工程路径")
    path = path.absolute()
    if os.name == "nt":
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 4:
            raise ValueError("汇川探测不支持网络驱动器")
    for part in (*reversed(path.parents), path):
        try:
            _local_stat(part)
        except FileNotFoundError:
            if allow_missing:
                break
            raise
    return path


def _local_stat(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"汇川工程禁止符号链接或重解析点: {path.name}")
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise ValueError("汇川工程仅允许普通文件或目录")
    return info


def _local_file(path):
    try:
        return _local_path(path).is_file()
    except FileNotFoundError:
        return False


def _fields(data):
    """Decode only the four primitive protobuf wire types used in iFA solutions."""
    pos = 0

    def integer():
        nonlocal pos
        value = 0
        for shift in range(0, 70, 7):
            byte = data[pos]
            pos += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError("无效的 .fasln 变长整数")

    while pos < len(data):
        number, wire = divmod(integer(), 8)
        if not number or wire not in (0, 1, 2, 5):
            raise ValueError("无效的 .fasln 字段")
        if wire == 0:
            integer()
            continue
        size = integer() if wire == 2 else (8 if wire == 1 else 4)
        if pos + size > len(data):
            raise ValueError("不完整的 .fasln 字段")
        if wire == 2:
            yield number, data[pos:pos + size]
        pos += size


def _solution_devices(solution):
    # Field 2 is a repeated device entry. Treat its embedded paths as IDs,
    # never as filenames: the solution also stores the original absolute path.
    devices = {}
    with solution.open("rb") as stream:
        data = stream.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError(".fasln 文件过大")
    try:
        for key, entry in _fields(data):
            if key != 2:
                continue
            for field, record in _fields(entry):
                if field != 2:
                    continue
                props = dict(_fields(record))
                match = re.fullmatch(rb"PLC[\\/]([a-zA-Z0-9_-]+)", props.get(3, b""), re.I)
                if not match:
                    continue
                ident = match[1].decode("ascii").casefold()
                name = props.get(4, b"").decode("utf-8").strip()
                if not name or ident in devices or name.casefold() in {n.casefold() for n in devices.values()}:
                    raise ValueError(".fasln 中存在空名称或重复的控制器")
                devices[ident] = name
                if len(devices) > 128:
                    raise ValueError("汇川控制器过多，请直接选择 .inoapp")
    except (IndexError, UnicodeError) as exc:
        raise ValueError("汇川 .fasln 设备清单损坏") from exc
    return devices


_BUILD = re.compile(r"plc\.(.+)\.[0-9a-f]{8}\.[0-9a-f]{8}", re.I)


def _compiled_data(path):
    # Bound both the disk image and the gzip expansion before calling the
    # installed parser. Pass the same immutable image to the parser.
    limit = 64 * 1024 * 1024
    _local_path(path)
    with path.open("rb") as stream:
        payload = stream.read(limit + 1)
    if len(payload) > limit:
        raise ValueError(".inoapp 文件过大")
    try:
        with gzip.open(BytesIO(payload), "rb") as archive:
            raw = archive.read(limit + 1)
    except (OSError, EOFError, zlib.error) as exc:
        raise ValueError(f"汇川编译文件损坏: {path.name}") from exc
    if len(raw) > limit:
        raise ValueError(".inoapp 解压后过大")
    return payload, raw


def _controllers(source: Path) -> tuple[dict[str, Path | None], bool]:
    """Index builds per application. An application GUID is not the PLC device GUID."""
    source = _local_path(source)
    direct = source.is_file() and source.suffix.casefold() == ".inoapp"
    folder = source if source.is_dir() else source.parent
    if not direct and source.is_file() and source.suffix.casefold() != ".fasln":
        raise ValueError("请指定汇川 .fasln、.inoapp 或工程目录")
    solutions = [source] if not direct and source.is_file() else []
    builds = {}
    remaining = 4096
    # --project lets the exporter search recursively. Use it only for a
    # single checked file in the standard PLC tree, otherwise pin --inoapp.
    single_project = False
    build_count = 0

    def entries(root):
        nonlocal remaining
        with os.scandir(root) as listing:
            for entry in listing:
                remaining -= 1
                if remaining < 0:
                    raise ValueError("汇川工程目录条目过多，请直接选择 .inoapp")
                yield Path(entry.path)

    def add(path):
        nonlocal build_count
        build_count += 1
        info = _local_stat(path)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("无效的汇川编译文件")
        match = _BUILD.fullmatch(path.stem)
        key = path.parent, (match[1] if match else path.stem).casefold()
        builds[key] = max(builds.get(key, ()), (info.st_mtime_ns, path))

    if direct:
        add(source)
    else:
        plc = folder / "PLC"
        try:
            nested = stat.S_ISDIR(_local_stat(plc).st_mode)
        except FileNotFoundError:
            nested = False
        single_project = nested
        if source.is_dir():
            for path in entries(folder):
                if path.suffix.casefold() == ".fasln" and stat.S_ISREG(_local_stat(path).st_mode):
                    solutions.append(path)
            if len(solutions) > 1:
                raise ValueError("目录内有多个汇川解决方案，请直接选择 .fasln")
        for path in entries(plc if nested else folder):
            if path.suffix.casefold() == ".inoapp":
                add(path)
            elif (nested or folder.name.casefold() == "plc") and stat.S_ISDIR(_local_stat(path).st_mode):
                for child in entries(path):
                    if child.suffix.casefold() == ".inoapp":
                        add(child)
                    elif stat.S_ISDIR(_local_stat(child).st_mode):
                        single_project = False
    if len(builds) > 128:
        raise ValueError("汇川控制器过多，请直接选择 .inoapp")
    devices = _solution_devices(solutions[0]) if solutions else {}
    result = dict.fromkeys(devices.values())
    per_directory = Counter(parent for parent, _ in builds)
    for (parent, app), (_, path) in sorted(builds.items()):
        name = devices.get(parent.name.casefold())
        if not name and len(devices) == len(builds) == 1:
            name = next(iter(devices.values()))
        if not name and devices:
            # Compiled message_guid attributes refer to solution device IDs.
            raw = _compiled_data(path)[1].lower()
            names = [n for key, n in devices.items() if len(key) == 36 and key.encode() in raw]
            if len(names) != 1:
                raise ValueError(f"无法唯一匹配控制器 {'、'.join(devices.values())} 与 {path.name}，请直接选择 .inoapp")
            name = names[0]
        if not name:
            if (parent.parent.name.casefold() == "plc" and per_directory[parent] == 1
                    and not re.fullmatch(r"[0-9a-fA-F-]{36}", parent.name)):
                name = parent.name
            elif _BUILD.fullmatch(path.stem):
                name = "PLC_1" if len(builds) == 1 else app
            else:
                name = path.stem
        if result.get(name) is not None or name.casefold() in {n.casefold() for n in result if n != name}:
            raise ValueError(f"控制器 {name} 对应多个应用，请直接选择 .inoapp")
        result[name] = path
    if not result:
        raise FileNotFoundError("汇川工程未找到 .inoapp，请先在 iFA 中编译")
    return result, single_project and build_count == len(result) == 1


def _select_cpu(names, requested):
    selected = requested.strip().casefold()
    if not selected and len(names) == 1:
        return next(iter(names))
    for name in names:
        if selected == name.casefold():
            return name
    reason = f"未找到控制器 {requested}" if selected else "检测到多个汇川控制器"
    raise ValueError(f"{reason}，请指定 plc_cpu，可选 CPU：{'、'.join(names)}")


def _resolve_build(source, requested):
    controllers, single = _controllers(source)
    cpu = _select_cpu(controllers, requested)
    if controllers[cpu] is None:
        raise FileNotFoundError(f"汇川控制器 {cpu} 未找到 .inoapp，请先在 iFA 中编译")
    return controllers, cpu, single


def _inoapp_loader():
    return _load_inoapp(bridge_root())


@lru_cache(maxsize=1)
def _load_inoapp(root):
    # run_path does not invoke main or cache a .pyc next to the source.
    script = _local_path(root / "scripts/plc_export_tags.py")
    return runpy.run_path(str(script), run_name=f"_ifa_{uuid4().hex}")["load_model_from_inoapp"]


def _cpu_summary(name, path):
    if path is None:
        return dict(name=name, db_count=0, tag_table_count=0, udt_count=0, summary="未找到对应的 .inoapp，请先编译")
    payload, _ = _compiled_data(path)
    try:
        model = _inoapp_loader()(BytesIO(payload), device_name=name)
        # Count leaves algebraically. Never allocate a list for every array index.
        @lru_cache(maxsize=None)
        def members(key):
            return sum(count(member.type_ref) for member in model.user_types[key].members)

        def count(ref):
            if ref[0] == "userdef":
                return members(ref[1])
            if ref[0] == "array":
                return math.prod(hi - lo + 1 for lo, hi in ref[1]) * count(ref[2])
            return 1

        tags = sum(count(v.type_ref) for c in model.containers for v in c.variables)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError, RecursionError, struct.error) as exc:
        raise ValueError(f"无法解析汇川编译文件 {path.name}") from exc
    kinds = Counter(c.kind for c in model.containers)
    udt = len(model.user_types)
    return dict(name=name, db_count=0, tag_table_count=kinds["GVL"], udt_count=udt,
                summary=f"{tags} 个标签 · {kinds['PRG']} 个 PRG · {kinds['GVL']} 个 GVL · {udt} 个用户类型")


def inspect_ifa_cpus(project: Path, *, plc_filter: dict) -> list[dict]:
    """Read only the selected local project. Never follow paths supplied by filters."""
    if not isinstance(plc_filter, dict) or plc_filter.get("ifa_mode", "offline") != "offline":
        raise ValueError("汇川控制器探测仅支持离线工程")
    cpus, _ = _controllers(project)
    return [_cpu_summary(name, path) for name, path in cpus.items()]


def _source(binding, raw_root):
    if raw_root is None:
        mode = binding.plc_filter.get("ifa_mode", "offline")
        if mode == "openapi":
            return "openapi", None
        if mode != "offline":
            raise ValueError("ifa_mode 只能为 offline 或 openapi")
        if not binding.plc_project_path:
            raise ValueError("请填写汇川工程路径")
        source = _local_path(binding.plc_project_path, allow_missing=True)
    else:
        source = _local_path(raw_root)
        if source.is_dir():
            for name in (_MANIFEST, "manifest.json", _SYMBOLS, "plcopen.xml", "raw/" + _MANIFEST):
                if _local_file(source / name):
                    source = source / name
                    break
            else:
                entries = list(source.glob("*.xml")) + list(source.glob("*.json"))
                if not entries:
                    return "project", source
                if len(entries) != 1:
                    raise ValueError("raw_root 中未找到唯一的汇川清单或符号 XML")
                source = _local_path(entries[0])
    suffix = source.suffix.lower()
    if source.is_dir() or suffix == ".fasln" or not suffix:
        return "project", source
    if suffix == ".inoapp":
        return "inoapp", source
    if suffix == ".json":
        return "manifest", source
    if suffix == ".xml":
        tag = _xml(source).tag
        if tag == "Symbolconfiguration":
            return "freetag", source
        if tag == "project":
            return "plcopen", source
        raise ValueError(f"未知汇川 XML 格式 {tag}")
    raise NotImplementedError("汇川采集仅支持工程目录、.fasln、.inoapp、PLCopen/FreeTag XML 或清单 JSON")


class InovanceIfaAdapter(IPlcSourceAdapter):
    capabilities = PlcCapabilities(
        platform="inovance_ifa", project_extensions=(".fasln", ".inoapp"),
        addressing_modes=("symbolic",), live_source=f"iFA OpenApi {_ADDRESS}",
        offline_source="plc_export_tags.py / PLCopen / FreeTag", incremental=False, implemented=True,
    )

    def __init__(self, db=None, cache_root=None, *, skill_root=None, ifa_tool=None, runner=subprocess.run):
        self.db, self.runner = db, runner
        self.root = _local_path(cache_root, allow_missing=True) if cache_root is not None else None
        # Unconfigured discovery instances stay inactive until the first successful scan.
        self.capabilities = replace(self.capabilities, implemented=any(
            option is not None for option in (db, cache_root, skill_root, ifa_tool)))
        self.script = bridge_root(skill_root) / "scripts/plc_export_tags.py"
        self.ifa_tool = ifa_tool
        self.last_receipt = {}
        self._cached = {}
        self._temp = None

    def build_command(self, binding: BindingConfig, out_dir: str | Path, *, raw_root=None) -> list[str]:
        """Build a read-only CLI invocation without writing anything or contacting iFA."""
        mode, source = _source(binding, raw_root)
        if mode == "project":
            controllers, cpu, single = _resolve_build(source, binding.plc_cpu)
            if not single:
                mode, source = "inoapp", controllers[cpu]
        out = Path(out_dir).resolve()
        entry = [_LIVE_BOOTSTRAP, str(Path(__file__).resolve().parents[3])] if mode == "openapi" else [_BOOTSTRAP]
        command = [sys.executable, "-I", "-B", "-X", "utf8", "-c", *entry, str(self.script),
                   "--driver", "inovance-freetag", "--out-dir", str(out),
                   "--xml-out", str(out / _SYMBOLS), "--manifest-out", str(out / _MANIFEST),
                   "--device-prefix", binding.hmi_device]
        if mode in ("project", "inoapp", "plcopen"):
            return [*command, "--" + mode, str(source)]
        if mode != "openapi":
            raise ValueError("已有 FreeTag 清单或符号表无需调用导出器")
        options = binding.plc_filter
        addr = options.get("ifa_addr", _ADDRESS)
        if addr not in (_ADDRESS, "http://localhost:9000"):
            raise ValueError("iFA OpenApi 必须使用本机 127.0.0.1:9000")
        tool = self.ifa_tool or os.environ.get("MCGS_IFA_TOOL")
        if not tool:
            raise ValueError("请指定 ifa_tool 或 MCGS_IFA_TOOL")
        command.extend(["--addr", addr, "--ifa-tool", str(tool)])
        if options.get("ifa_device_id"):
            command.extend(["--device-id", str(options["ifa_device_id"])])
        if type(options.get("no_inoapp", True)) is not bool:
            raise ValueError("no_inoapp 必须是布尔值")
        if options.get("no_inoapp", True):
            command.append("--no-inoapp")
        return command

    def _cache_folder(self, binding):
        folder = _local_path(self.root / binding.binding_id, allow_missing=True)
        if folder.parent != self.root:
            raise ValueError("无效的汇川缓存路径")
        folder.mkdir(parents=True, exist_ok=True)
        return _local_path(folder)

    def _output(self, binding):
        if self.root is None:
            parent = Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "PlcMcgsSync-M4-iFA"
            _local_path(parent, allow_missing=True)
            parent.mkdir(parents=True, exist_ok=True)
            self._temp = tempfile.TemporaryDirectory(dir=parent)
            self.root = Path(self._temp.name)
        out = self._cache_folder(binding) / uuid4().hex
        out.mkdir()
        return out

    def collect(self, binding: BindingConfig, *, raw_root: str | Path | None = None,
                force_full: bool = False, baseline_tags=()) -> list[CanonicalTagIR]:
        start = monotonic()
        self.last_receipt = {}
        if binding.plc_platform != "inovance_ifa":
            raise ValueError("需要汇川 iFA 绑定")
        mode, source = _source(binding, raw_root)
        if source and not source.exists():
            raise FileNotFoundError(f"汇川数据源不存在: {source}")
        resolved_cpu = ""
        actual = source
        export_root = raw_root
        if mode in ("project", "inoapp"):
            controllers, resolved_cpu, single_project = _resolve_build(source, binding.plc_cpu)
            actual = controllers[resolved_cpu]
            if not single_project:
                export_root = actual
        fingerprint = _digest(actual) if actual else None
        key = (binding.binding_id, mode, actual, fingerprint, binding.hmi_device, resolved_cpu)
        cached = self._cached.get(binding.binding_id)
        hit = (not force_full and actual is not None and cached is not None and cached[0] == key and
               all(_local_file(path) and _digest(path) == digest for path, digest in cached[1].items()))
        if hit:
            manifest, xml = cached[2:]
        elif mode == "manifest":
            manifest = source
            xml = source.with_name(_SYMBOLS)
            if not _local_file(xml):
                candidates = list(source.parent.glob("generated_plc.*.xml"))
                xml = candidates[0] if len(candidates) == 1 else None
        elif mode == "freetag":
            out = self._output(binding)
            xml, manifest = out / _SYMBOLS, out / _MANIFEST
            xml.write_bytes(source.read_bytes())
            manifest.write_text(json.dumps(_symbol_manifest(xml), ensure_ascii=False), "utf-8")
        else:
            out = self._output(binding)
            command = self.build_command(binding, out, raw_root=export_root)
            result = self.runner(command, cwd=out, capture_output=True, encoding="utf-8", errors="replace",
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if result.returncode:
                raise RuntimeError(f"汇川导出失败 (exit={result.returncode}): "
                                   f"{(result.stderr or result.stdout or '')[-1000:]}")
            manifest, xml = out / _MANIFEST, out / _SYMBOLS
            if not _local_file(manifest) or not _local_file(xml):
                raise ValueError("汇川导出结果缺少清单或符号 XML")
            if mode == "plcopen":
                data = json.loads(manifest.read_text("utf-8-sig"))
                _plcopen_comments(source, data)
                manifest.write_text(json.dumps(data, ensure_ascii=False), "utf-8")

        if xml and _xml(_local_path(xml)).tag != "Symbolconfiguration":
            raise ValueError("汇川导出 XML 格式错误")
        data = json.loads(manifest.read_text("utf-8-sig"))
        if (not isinstance(data, dict) or not isinstance(data.get("summary", {}), dict)
                or not isinstance(data.get("project", {}), dict)):
            raise ValueError("无效的汇川标签清单")
        warnings = data.get("summary", {}).get("warnings", [])
        if warnings:
            raise ValueError(f"汇川导出存在未解析或遗漏的变量，不能作为完整基线: {warnings[:3]}")
        device_id = None
        if mode == "openapi":
            addr = binding.plc_filter.get("ifa_addr", _ADDRESS)
            identity = re.fullmatch(r"live-ifa:" + re.escape(addr) +
                                    r" \(device=(.+)/([^/)]+)\)(?: \+ inoapp:.+)?", data.get("source", ""))
            pinned = str(binding.plc_filter.get("ifa_device_id") or "")
            if (not identity or (pinned and identity[2].casefold() != pinned.casefold())
                    or (binding.plc_cpu and binding.plc_cpu.casefold() != identity[1].casefold())
                    or data.get("project", {}).get("device_name") != identity[1]):
                raise ValueError("iFA OpenApi 设备或地址与采集请求不符")
            device_id = identity[2]
            resolved_cpu = identity[1]
        elif not resolved_cpu:
            device = data.get("project", {}).get("device_name") or "PLC_1"
            if not isinstance(device, str) or not device.strip():
                raise ValueError("无效的汇川设备名称")
            resolved_cpu = _select_cpu([device.strip()], binding.plc_cpu)
        baseline = {t.canonical_key.casefold(): t for t in baseline_tags}
        tags = _tags(data, actual or manifest, binding.plc_filter, baseline)
        digests = {path: _digest(path) for path in (manifest, xml) if path}
        if actual and ((mode == "project" and _controllers(source)[0] != controllers)
                       or _digest(_local_path(actual)) != fingerprint):
            raise ValueError("采集期间汇川工程发生变化，请重新扫描")
        if self.db is not None:
            self.db.replace_blocks(binding.binding_id, [dict(
                collection="ifa", block_name="FreeTag", modified_utc=tags[0].source_modified_utc,
                xml_rel_path=(xml or manifest).name, xml_sha256=digests[xml or manifest],
            )])
        receipt = dict(
            ok=True, source=data.get("source", mode), source_path=str(actual) if actual else None,
            binding_id=binding.binding_id, raw_root=str(manifest.parent), resolved_cpu=resolved_cpu,
            source_sha256=fingerprint, xml_path=str(xml) if xml else None, xml_sha256=digests.get(xml),
            manifest_path=str(manifest), manifest_sha256=digests[manifest], read_only=True,
            access_mode="openapi" if mode == "openapi" else "replay" if mode in ("freetag", "manifest") else "offline",
            exported_count=int(not hit), reused_count=int(hit), xml_cache_hits=int(hit), removed_count=0,
            support_counts=dict(Counter(t.eligibility for t in tags)),
            warnings=warnings, ifa_device_id=device_id, elapsed_ms=round((monotonic() - start) * 1000),
        )
        # Never emit sidecars next to an input manifest or inside the installed skill.
        if self.root is not None:
            folder = self._cache_folder(binding)
            receipt["receipt_path"] = str(folder / "ifa_receipt.json")
            staging = folder / (uuid4().hex + ".tmp")
            try:
                staging.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(staging, receipt["receipt_path"])
            finally:
                staging.unlink(missing_ok=True)
        self._cached[binding.binding_id] = (key, digests, manifest, xml)
        self.capabilities = replace(self.capabilities, implemented=True)
        self.last_receipt = receipt
        return tags
