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
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
import zlib

from engine.bridge_paths import bridge_root
from engine.core.comments import normalize_comment
from engine.core.ifa_watcher import discover_ifa_files
from engine.ir.models import BindingConfig, CanonicalTagIR
from .base import IPlcSourceAdapter, PlcCapabilities
from .variable_comments import localized_comment, plcopen_comment


_IEC = {
    "BOOL": "Bool", "BIT": "Bool", "BYTE": "Byte", "WORD": "Word", "DWORD": "DWord",
    "SINT": "Int8", "USINT": "UInt8", "INT": "Int16", "UINT": "UInt16",
    "DINT": "Int32", "UDINT": "UInt32", "LINT": "Int64", "ULINT": "UInt64", "LWORD": "UInt64",
    "CHAR": "UInt8", "WCHAR": "UInt16",
    "REAL": "Float32", "LREAL": "Float64", "TIME": "Time", "LTIME": "Time", "STIME": "Time", "DATE": "Date",
    "DT": "DateTime", "DATEANDTIME": "DateTime", "TOD": "Time", "TIMEOFDAY": "Time",
}
_CIP = dict(enumerate(("BOOL", "SINT", "INT", "DINT", "LINT", "USINT", "UINT", "UDINT",
                       "ULINT", "REAL", "LREAL", "STIME", "DATE", "TIME_OF_DAY", "DATE_AND_TIME",
                       "STRING", "BYTE", "WORD", "DWORD", "LWORD"), 0xC1))
_ACCESS = {
    "ro": "RO", "r": "RO", "read": "RO", "readonly": "RO", "0": "RO",
    "wo": "WO", "w": "WO", "write": "WO", "writeonly": "WO", "1": "WO",
    "rw": "RW", "readwrite": "RW", "public": "RW", "2": "RW", "3": "RW",
    "full": "RW", "fullaccess": "RW", "read/write": "RW",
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
    "from engine.adapters.plc.inovance_ifa import _export_live,_live_root;"
    "sys.path.insert(0,str(_live_root()/'scripts'));"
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
            items = [items] if items else []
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


def _group(row, project):
    if group := row.get("gvl") or row.get("container_name"):
        return group
    # A raw manifest may omit the application entirely. Retain the first
    # actual container, even for a single scalar or an array of structures.
    symbol = row["plc_tag"]
    app = project.get("app_name")
    if app and symbol.casefold().startswith(app.casefold() + "."):
        symbol = symbol[len(app) + 1:]
    return symbol.split(".", 1)[0].split("[", 1)[0]


def _tags(manifest, source, options, baseline):
    rows = manifest.get("tags")
    if not isinstance(rows, list):
        raise ValueError("FreeTag 清单缺少 tags 数组")
    count = manifest.get("summary", {}).get("flat_tag_count", len(rows))
    if type(count) is not int or count != len(rows):
        raise ValueError("FreeTag 清单的平铺数量与实际标签数不符")
    _bounds(rows)
    select = _filters(options)
    tags, seen, order = [], set(), Counter()
    stamp = datetime.fromtimestamp(source.stat().st_mtime, timezone.utc).isoformat()
    for row in rows:
        symbol, parts = row["plc_tag"], row["symbol_parts"]
        group = _group(row, manifest.get("project", {}))
        if not isinstance(group, str) or not group or symbol.casefold() in seen:
            raise ValueError(f"FreeTag 路径重复或容器无效: {symbol}")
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
        access = _ACCESS.get(re.sub(r"[\s_-]", "", str(row.get("access", row.get("rw_dir", ""))).lower()))
        status, reasons = "eligible", []
        accessible, visible = row.get("external_accessible", True), row.get("external_visible", True)
        if accessible is False or visible is False:
            status, reasons = "excluded", ["external_access_denied" if not accessible else "external_visibility_denied"]
        elif kind is None or length == 0:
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
            symbolic_path=symbol, symbol_parts=parts, container_name=group, logical_address=row.get("logical_address"),
            container_kind=(row.get("container_kind") or "GVL").casefold(), member_order=order[group],
            iec_type=iec, canonical_type=canonical, mcgs_kind=kind, string_length=length,
            array_dimensions=row["array_dimensions"], access=access or "RO", external_accessible=accessible,
            external_visible=visible, external_writable=writable, eligibility=status,
            exclusion_reasons=reasons, comment=comment, comments_by_locale=comments,
            comment_available=available,
            source_file=str(source), source_modified_utc=stamp,
        ))
    return tags


class _SymbolTree(ET.TreeBuilder):
    incomplete = False

    def comment(self, text):
        if text.strip() == 'plc-export complete="false"':
            self.incomplete = True


def _xml(path, *, target=None):
    try:
        root = ET.parse(path, parser=ET.XMLParser(target=target)).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"无效的汇川 XML: {exc}") from exc
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    return root


def _check_symbol_identity(symbols, cpu="", project=None):
    """Check the actual XML header before handing any symbols to FreeTag."""
    if symbols.tag != "Symbolconfiguration":
        raise ValueError("汇川导出 XML 格式错误")
    headers = symbols.findall("Header/ProjectInfo")
    if len(headers) > 1:
        raise ValueError("FreeTag 符号 XML 包含多个工程标识")
    info = {}
    for key, value in (headers[0].items() if headers else ()):
        if key.casefold() in info:
            raise ValueError("FreeTag 符号 XML 包含重复工程标识")
        info[key.casefold()] = value.strip()
    device = info.get("devicename", "")
    project = project or {}
    for expected in (cpu, project.get("device_name")):
        if expected and (not isinstance(expected, str) or expected.strip().casefold() != device.casefold()):
            raise ValueError("FreeTag 符号 XML 与绑定或导出清单的控制器不一致")
    for field, key in (("name", "name"), ("app_name", "appname"), ("identity", "identity"),
                       ("code_id", "codeid"), ("data_id", "dataid")):
        value = project.get(field)
        if value and info.get(key) and str(value).strip().casefold() != info[key].casefold():
            raise ValueError(f"FreeTag 符号 XML 与清单的工程标识不一致: {field}")
    return device


def _symbol_manifest(xml, options=None):
    """Expand native FreeTag definitions independently of their display names."""
    options = options or {}
    max_elements = int(options.get("max_elements", 1_000_000))
    max_depth = int(options.get("max_depth", 128))
    if min(max_elements, max_depth) <= 0:
        raise ValueError("FreeTag 展开上限必须为正整数")
    tree = _SymbolTree()
    root = _xml(xml, target=tree)
    if root.tag != "Symbolconfiguration":
        raise ValueError("需要 FreeTag Symbolconfiguration XML")
    definitions = {node.get("name", "").casefold(): node for node in root.findall("./TypeList/*")
                   if node.get("name")}
    rows, warnings = [], []
    if tree.incomplete:
        warnings.append("FreeTag 符号 XML 已标记为不完整导出")
    device = root.find("./Header/ProjectInfo")
    info = {k.casefold(): v for k, v in device.attrib.items()} if device is not None else {}

    def leaf(prefix, group, name, access, comment):
        if len(rows) >= max_elements:
            raise ValueError("FreeTag 展开超出 max_elements，请调高上限")
        _, kind, _ = normalize_iec(name)
        if kind is None:
            warnings.append(f"未知的 FreeTag 类型 {name}: {prefix}")
        # Symbolconfiguration has no PRG/GVL discriminator. _tags keeps the
        # legacy GVL display default, but it is not proof of a GVL on replay.
        rows.append(dict(plc_tag=prefix, iec_type=name, access=access, mcgs_kind=kind,
                         gvl=group, comment=comment))

    def walk_type(key, prefix, group, access, stack, comment):
        key = key.strip()
        ref = key.casefold()
        if ref in stack:
            warnings.append(f"递归的 FreeTag 类型 {key}: {prefix}")
            return
        if len(stack) >= max_depth:
            raise ValueError("FreeTag 展开超出 max_depth，请调高上限")
        node = definitions.get(ref)
        if node is None:
            leaf(prefix, group, key or "Unknown", access, comment)
            return
        stack = (*stack, ref)
        attrs = {k.casefold(): v for k, v in node.attrib.items()}
        name = attrs.get("iecname") or key
        tag = node.tag.casefold()
        base = (attrs.get("basetype") or attrs.get("type") or attrs.get("underlyingtype")
                or attrs.get("reftype") or attrs.get("originaltype"))
        if not base:
            child = node.find("BaseType")
            if child is not None:
                base = child.get("type") or child.get("name") or child.text
        if tag == "typesimple":
            leaf(prefix, group, name, access, comment)
        elif tag in ("typestring", "typewstring"):
            wide = (tag == "typewstring" or "wstring" in name.casefold()
                    or attrs.get("typeclass", "").casefold() == "wstring"
                    or attrs.get("wide", "").casefold() in ("1", "true"))
            label = "WSTRING" if wide else "STRING"
            count = attrs.get("length") or attrs.get("maxlength") or attrs.get("maxlen")
            if not count and normalize_iec(name)[1] == 3 and re.search(r"\d", name):
                count = normalize_iec(name)[2]
            if not count and attrs.get("size"):
                count = int(attrs["size"]) // (2 if wide else 1) - 1
            if count is not None:
                label += f"({count})"
            leaf(prefix, group, label, access, comment)
        elif tag in ("typealias", "typeenum", "typesubrange", "typesubrangesigned", "typesubrangeunsigned"):
            walk_type(base or ("INT" if tag == "typeenum" else name),
                      prefix, group, access, stack, comment)
        elif tag in ("typeuserdef", "typestruct", "typeunion"):
            if node.find("UserDefElement") is None:
                warnings.append(f"FreeTag 类型没有可展开成员 {name}: {prefix}")
            for child in node.findall("UserDefElement"):
                walk_node(child, prefix, access, stack, group, comment)
        elif tag == "typearray":
            ranges = [range(int(d.attrib["minrange"]), int(d.attrib["maxrange"]) + 1)
                      for d in node.findall("ArrayDim")]
            if not ranges or not base or not all(ranges):
                warnings.append(f"无效的 FreeTag 数组 {name}: {prefix}")
                return
            if math.prod(map(len, ranges)) > max_elements:
                raise ValueError("FreeTag 数组超出 max_elements，请调高上限")
            for point in product(*ranges):
                walk_type(base, f"{prefix}[{','.join(map(str, point))}]", group, access, stack, comment)
        else:
            warnings.append(f"不支持的 FreeTag 类型 {node.tag}: {prefix}")

    def walk_node(node, prefix="", access="public", stack=(), group="", comment=None):
        name = node.get("name") or node.get("iecname")
        if not name:
            warnings.append(f"FreeTag 节点缺少名称: {prefix}")
            return
        prefix = f"{prefix}.{name}" if prefix else name
        own = node.get("access", node.get("rw_dir", "public"))
        if own.casefold() != "public":
            access = own
        if children := node.findall("Node"):
            for child in children:
                walk_node(child, prefix, access, stack, node.get("gvl") or name)
            return
        declared = plcopen_comment(node)
        walk_type(node.get("type", ""), prefix, node.get("gvl") or group or name, access,
                  stack, declared if declared is not None else comment)

    for node in root.findall("./NodeList/Node"):
        walk_node(node)
    return {"source": f"freetag:{xml.name}", "xml_sha256": _digest(xml),
            "summary": {"flat_tag_count": len(rows), "warnings": warnings, "complete": bool(rows) and not warnings},
            "tags": rows, "project": {"device_name": info.get("devicename"), "name": info.get("name"),
                                      "app_name": info.get("appname")}}


def _plcopen_comments(source, data, select_scope=None):
    # The native exporter preserves symbols and offsets but omits documentation.
    root = _xml(source)
    if select_scope is None:
        select_scope = _exporter(bridge_root())["select_plcopen_scope"]
    instances, issues, unresolved = [], [], []
    select_scope(root, data.get("project", {}).get("device_name"),
                 instances=instances, issues=issues, unresolved=unresolved)
    if (data.get("program_instances", []) != instances
            or data.get("unresolved_program_instances", []) != unresolved):
        raise ValueError("PLCopen 程序实例与导出清单不一致")
    if issues:
        summary = data.setdefault("summary", {})
        summary["complete"] = data["program_instances_complete"] = False
        warnings = summary.setdefault("warnings", [])
        warnings.extend(problem for problem in issues if problem not in warnings)
    definitions = {node.get("name", "").casefold(): node.find("baseType")
                   for node in root.findall(".//dataTypes/dataType")}
    groups = {}
    for group in root.findall(".//globalVars") + root.findall(".//pous/pou"):
        name = group.get("name", "").casefold()
        if group.get("pouType", "").casefold() == "functionblock":
            definitions[name] = group.find("interface")
        elif name:
            groups.setdefault(name, group)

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
        group = _group(row, data.get("project", {})).casefold()
        symbol = row["plc_tag"].casefold()
        app = str(data.get("project", {}).get("app_name") or "").casefold()
        if app and symbol.startswith(app + "."):
            symbol = symbol[len(app) + 1:]
        # Match the actual GVL/POU boundary. Exported paths may contain
        # namespace levels, just a GVL or no container prefix at all.
        _, sep, suffix = ("." + symbol).partition("." + group + ".")
        parts = tuple(p.split("[", 1)[0] for p in (suffix if sep else symbol).split("."))
        comment = annotation(group, parts)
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
        _plcopen_comments(StringIO(source.lstrip("\ufeff")), data, exporter.select_plcopen_scope)
        manifest.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    return result


def _local_path(path, *, allow_missing=False):
    """Resolve only user-selected filesystem paths, including UNC and junctions."""
    raw = os.fspath(path)
    drive, tail = ntpath.splitdrive(raw)
    windows = raw.replace("/", "\\").casefold()
    if (not raw.strip() or "\0" in raw or ":" in tail
            or windows.startswith(("\\\\.\\", "\\\\?\\globalroot\\", "\\\\?\\pipe\\"))
            or (drive and not tail.startswith(("\\", "/")) and not drive.startswith(("\\", "/")))
            or getattr(ntpath, "isreserved", lambda _: False)(tail)):
        raise ValueError("无效的汇川工程路径")
    resolved = Path(raw).expanduser().resolve(strict=not allow_missing)
    if not allow_missing:
        _local_stat(resolved)
    return resolved


def _local_stat(path):
    info = path.stat()
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise ValueError("汇川工程仅允许普通文件或目录")
    return info


def _local_file(path):
    try:
        return _local_path(path).is_file()
    except FileNotFoundError:
        return False


def _read_limited(stream, label):
    # read(n) on a gzip stream may reserve all n bytes up front.
    limit = int(os.environ.get("MCGS_IFA_MAX_BYTES", 512 * 1024 * 1024))
    if limit <= 0:
        raise ValueError("MCGS_IFA_MAX_BYTES 必须为正整数")
    data = BytesIO()
    while chunk := stream.read(min(1024 * 1024, limit - data.tell() + 1)):
        if data.tell() + len(chunk) > limit:
            raise ValueError(f"{label} 过大，请调高 MCGS_IFA_MAX_BYTES")
        data.write(chunk)
    return data.getvalue()


def _solution_devices(solution):
    with solution.open("rb") as stream:
        return _exporter(bridge_root())["solution_devices"](_read_limited(stream, ".fasln"))


_BUILD = re.compile(r"[^.]+\.(.+)\.[0-9a-f]{8}\.[0-9a-f]{8}", re.I)


def _compiled_data(path):
    _local_path(path)
    with path.open("rb") as stream:
        payload = _read_limited(stream, ".inoapp")
    try:
        with gzip.open(BytesIO(payload), "rb") as archive:
            raw = _read_limited(archive, ".inoapp 解压后")
    except (OSError, EOFError, zlib.error) as exc:
        raise ValueError(f"汇川编译文件损坏: {path.name}") from exc
    return payload, raw


def _build_identity(path):
    match = _BUILD.fullmatch(path.stem)
    return (match[1] if match else path.stem).casefold()


def _controller_identity(path, root, devices):
    """Return solution key and actual name before adding any UI qualifiers."""
    parser = _exporter(bridge_root())
    raw, reported = b"", ""
    try:
        _, raw = _compiled_data(path)
        model = parser["InoAppReader"](raw).parse()
    except (ValueError, OSError, KeyError, TypeError, IndexError, AttributeError, RecursionError, struct.error):
        # Leave corrupt build diagnostics to the actual reader.
        pass
    else:
        reported = parser["compiled_device_name"](model)
    return parser["match_compiled_device"](path, root, devices, reported, raw)


def _controllers(source: Path, *, identities=None) -> dict[str, Path | None]:
    """Index the newest build per application within its own solution."""
    source = _local_path(source, allow_missing=True)
    direct = not source.is_dir() and source.suffix.casefold() == ".inoapp"
    if not source.exists() and not (direct and _BUILD.fullmatch(source.stem)):
        raise FileNotFoundError(f"汇川数据源不存在: {source}")
    if not direct and source.is_file() and source.suffix.casefold() != ".fasln":
        raise ValueError("请指定汇川 .fasln、.inoapp 或工程目录")
    root = source if source.is_dir() else source.parent
    files = (source,) if direct and source.exists() else discover_ifa_files(root, recursive=not direct)
    solutions = {}
    builds = {}
    for path in files:
        if path.suffix.casefold() == ".fasln":
            if not direct and (source.is_dir() or path == source or path.parent != root):
                solutions.setdefault(path.parent, []).append(path)
            continue
        if direct and _build_identity(path) != _build_identity(source):
            continue
        key = path.parent, _build_identity(path)
        builds[key] = max(builds.get(key, ()), (path.stat().st_mtime_ns, path))

    # If the caller selected a solution file, ignore nested solution trees.
    if source.is_file() and not direct:
        builds = {key: value for key, value in builds.items()
                  if not any(p != root and key[0].is_relative_to(p) for p in solutions)}
        solutions = {root: [source]}
    devices = {}
    for directory, choices in solutions.items():
        if len(choices) > 1:
            raise ValueError("同一目录有多个汇川解决方案，请直接选择 .fasln")
        devices[directory] = _solution_devices(choices[0])

    applications, labels = {}, {}
    for directory, names in devices.items():
        duplicates = Counter(name.casefold() for name in names.values())
        for key, name in names.items():
            label = name if duplicates[name.casefold()] == 1 else f"{name}/{key}"
            labels[directory, key] = label
            applications[directory, label] = []
    for (parent, _), (_, path) in sorted(builds.items()):
        owner = next((p for p in (parent, *parent.parents) if p in devices), root)
        key, device = _controller_identity(path, owner, devices.get(owner, {}))
        if identities is not None:
            identities[path] = device
        name = labels.get((owner, key), device)
        if not name:
            match = _BUILD.fullmatch(path.stem)
            name = (parent.name if parent != owner and not re.fullmatch(r"[a-f0-9-]{36}", parent.name, re.I)
                    else match[1] if match else path.stem)
        applications.setdefault((owner, name), []).append(path)

    result = {}
    names = Counter(name.casefold() for _, name in applications)
    used = set()
    for (owner, name), paths in applications.items():
        label = f"{owner.relative_to(root).as_posix()}/{name}" if names[name.casefold()] > 1 else name
        for path in paths or [None]:
            if len(paths) > 1:
                match = _BUILD.fullmatch(path.stem)
                cpu = f"{label}/{match[1] if match else path.stem}"
            else:
                cpu = label
            if cpu.casefold() in used:
                raise ValueError(f"控制器 {cpu} 对应多个应用，请直接选择 .inoapp")
            result[cpu] = path
            used.add(cpu.casefold())
    if not result:
        raise FileNotFoundError("汇川工程未找到 .inoapp，请先在 iFA 中编译")
    return result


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
    identities = {}
    controllers = _controllers(source, identities=identities)
    cpu = _select_cpu(controllers, requested)
    path = controllers[cpu]
    if path is None:
        raise FileNotFoundError(f"汇川控制器 {cpu} 未找到 .inoapp，请先在 iFA 中编译")
    return path, cpu, identities[path]


@lru_cache(maxsize=1)
def _exporter(root):
    # Use only the configured bridge's parser, never a module in a project.
    script = _local_path(root / "scripts/plc_export_tags.py")
    return runpy.run_path(str(script), run_name=f"_ifa_{uuid4().hex}")


def _load_inoapp(root):
    return _exporter(root)["load_model_from_inoapp"]


_load_inoapp.cache_clear = _exporter.cache_clear


def _inoapp_loader():
    return _load_inoapp(bridge_root())


def _cpu_summary(name, path):
    if path is None:
        return dict(name=name, db_count=0, tag_table_count=0, udt_count=0, summary="未找到对应的 .inoapp，请先编译")
    payload, _ = _compiled_data(path)
    try:
        model = _inoapp_loader()(BytesIO(payload))
        return _model_summary(name, model)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError, RecursionError, struct.error) as exc:
        raise ValueError(f"无法解析汇川编译文件 {path.name}") from exc


def _model_summary(name, model):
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
    kinds = Counter(c.kind for c in model.containers)
    udt = len(model.user_types)
    return dict(name=name, db_count=0, tag_table_count=kinds["GVL"], udt_count=udt,
                summary=f"{tags} 个标签 · {kinds['PRG']} 个 PRG · {kinds['GVL']} 个 GVL · {udt} 个用户类型")


def _address(options):
    value = options.get("ifa_addr") or _ADDRESS
    if not isinstance(value, str) or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        raise ValueError("iFA OpenApi 地址必须是有效的 HTTP 或 HTTPS URL")
    try:
        uri = urlsplit(value)
        if (uri.scheme not in ("http", "https") or not uri.hostname or uri.port == 0
                or uri.netloc.endswith(":") or uri.username is not None or uri.fragment):
            raise ValueError
    except ValueError:
        raise ValueError("iFA OpenApi 地址必须是有效的 HTTP 或 HTTPS URL 和端口") from None
    return value


def reject_ifa_tool_overrides(options):
    # Stored bindings and watcher callbacks need the same boundary as HTTP.
    for key in options:
        if str(key).strip().casefold().lstrip("-").replace("-", "_") in (
                "ifa_tool", "ifa_tool_path", "ifa_tool_sha256", "mcgs_ifa_tool", "mcgs_ifa_tool_sha256"):
            raise ValueError("plc_filter 禁止指定 ifa_tool 或 ifa_tool_path，请由本机进程配置 MCGS_IFA_TOOL")


def _live_root(explicit=None):
    # The code checking the executable must itself come from this engine's
    # distribution. Never run a verifier selected by an environment redirect.
    base = Path(__file__).resolve().parents[3]
    root = base / "bridges/mcgs-engineering"
    for candidate in (explicit, os.environ.get("MCGS_ENGINEERING_ROOT")):
        if candidate and Path(candidate) != root:
            raise ValueError("iFA 实时采集仅允许当前引擎随附的桥接目录")
    scripts = root / "scripts"
    for path in (root.parent, root, scripts, scripts / "plc_export_tags.py",
                 scripts / "plc_export_tia_tags.py", scripts / "tia_manifest_model.py"):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("iFA 实时桥接目录或脚本禁止重解析")
    return root


def _tool(options, explicit=None):
    reject_ifa_tool_overrides(options)
    return _exporter(_live_root())["configured_ifa_tool"](explicit)


def _read_api(options, action, ifa_tool=None):
    if options.get("ifa_mode") != "openapi" or action not in ("devices", "summary"):
        raise ValueError("仅显式 OpenApi 模式可读取设备与工程摘要")
    addr = _address(options)
    tool = _tool(options, ifa_tool)
    cli = _exporter(_live_root())["_run_ifa_cli"]
    raw = cli(tool, [action], addr, timeout=5) if action == "summary" else cli(tool, [action], addr)
    response = json.loads(raw)
    if isinstance(response, str):
        response = json.loads(response)
    if not isinstance(response, dict) or "data" not in response:
        raise ValueError("iFA OpenApi 返回的工程信息无效")
    return response["data"]


def make_ifa_probe(plc_filter: dict, *, ifa_tool=None):
    """Create a read-only revision callback. Calling the factory does no I/O."""
    options = dict(plc_filter)
    reject_ifa_tool_overrides(options)
    if options.get("ifa_mode") != "openapi":
        raise ValueError("工程摘要探测需要 OpenApi 模式")
    return lambda: _read_api(options, "summary", ifa_tool)


def _replay_cpu(project, source):
    name = (project.get("device_name") or project.get("app_name")
            or project.get("name") or source.stem)
    if not isinstance(name, str) or not name.strip():
        raise ValueError("无效的汇川设备名称")
    return name.strip()


def _manifest_summary(data, path):
    rows = data.get("tags")
    if not isinstance(rows, list):
        raise ValueError("FreeTag 清单缺少 tags 数组")
    project = data.get("project", {})
    groups = {_group(r, project).casefold() for r in rows}
    return dict(name=_replay_cpu(project, path), db_count=0, tag_table_count=len(groups), udt_count=0,
                summary=f"{len(rows)} 个标签 · {len(groups)} 个容器")


def inspect_ifa_cpus(project: Path | str | None = None, *, plc_filter: dict | None = None,
                     ifa_tool=None) -> list[dict]:
    """Inspect offline projects/exports or the explicitly selected live endpoint."""
    options = {} if plc_filter is None else plc_filter
    if not isinstance(options, dict):
        raise ValueError("plc_filter 必须为对象")
    reject_ifa_tool_overrides(options)
    mode = options.get("ifa_mode", "offline")
    if mode == "openapi":
        devices = _read_api(options, "devices", ifa_tool) or []
        if not isinstance(devices, list) or not all(isinstance(row, dict) for row in devices):
            raise ValueError("iFA OpenApi 设备列表格式无效")
        pin = str(options.get("ifa_device_id") or "").casefold()
        result = []
        for entry in devices:
            ident = str(entry.get("Identity") or "")
            if not ident or (pin and ident.casefold() != pin):
                continue
            name = str(entry.get("Name") or ident)
            result.append(dict(name=name, ifa_device_id=ident, db_count=0, tag_table_count=0,
                               udt_count=0, summary=f"iFA OpenApi · {ident}"))
        if pin and not result:
            raise ValueError("iFA OpenApi 没有指定的控制器")
        return result
    if mode != "offline":
        raise ValueError("ifa_mode 只能为 offline 或 openapi")
    if not project:
        raise ValueError("请填写汇川工程路径")
    source = _local_path(project, allow_missing=True)
    if source.is_file():
        if source.suffix.casefold() == ".json":
            return [_manifest_summary(json.loads(source.read_text("utf-8-sig")), source)]
        if source.suffix.casefold() == ".xml":
            root = _xml(source)
            if root.tag == "Symbolconfiguration":
                return [_manifest_summary(_symbol_manifest(source, options), source)]
            exporter = _exporter(bridge_root())
            text = source.read_text("utf-8-sig")
            result = []
            for cpu in exporter["plcopen_targets"](root):
                model = exporter["load_model_from_plcopen_xml"](
                    text, device_name=cpu, source_label=f"plcopen:{source}",
                    app_name=options.get("app_name"), project_name=options.get("project_name"))
                result.append(_model_summary(model.device_name or model.project_name or source.stem, model))
            return result
    cpus = _controllers(source)
    result = []
    for name, path in cpus.items():
        try:
            result.append(_cpu_summary(name, path))
        except (ValueError, OSError) as exc:
            if len(cpus) == 1:
                raise
            result.append(dict(name=name, db_count=0, tag_table_count=0, udt_count=0,
                               summary=f"无法读取编译信息：{exc}"))
    return result


def _paired_symbols(source):
    root = source.parent
    xml = root / _SYMBOLS
    if xml.resolve().is_relative_to(root) and _local_file(xml):
        return xml
    candidates = [p for p in root.iterdir() if re.fullmatch(r"generated_plc\..+\.xml", p.name, re.I)
                  and p.resolve().is_relative_to(root) and p.is_file()]
    if len(candidates) > 1:
        raise ValueError("FreeTag 清单无法唯一匹配符号 XML")
    return candidates[0] if candidates else None


def _paired_manifest(xml):
    if xml.name.casefold() != _SYMBOLS and not re.fullmatch(r"generated_plc\..+\.xml", xml.name, re.I):
        return None
    for name in (_MANIFEST, "manifest.json"):
        path = xml.with_name(name)
        if path.resolve().is_relative_to(xml.parent) and _local_file(path) and _paired_symbols(path) == xml:
            return path
    return None


def _read_manifest(path):
    data = json.loads(path.read_text("utf-8-sig"))
    if (not isinstance(data, dict) or not isinstance(data.get("summary", {}), dict)
            or not isinstance(data.get("project", {}), dict) or not isinstance(data.get("tags"), list)):
        raise ValueError("无效的汇川标签清单")
    return data


def _export_warnings(data):
    warnings = []
    for record in (data.get("summary", {}), data):
        entries = record.get("warnings", [])
        warnings.extend(entries if isinstance(entries, list) else [str(entries)])
    return warnings


def _inventory_reasons(data, warnings, *, paired):
    summary = data.get("summary", {})
    reasons = []
    if not data["tags"]:
        reasons.append("empty_source")
    if warnings:
        reasons.append("export_warnings")
    if data.get("unresolved_program_instances"):
        reasons.append("unresolved_program_instance")
    evidence = [record["complete"] for record in (data, summary) if "complete" in record]
    if any(value is not True for value in evidence) or any(
            record.get(key) for record in (data, summary)
            for key in ("partial_export", "incomplete_reasons", "skipped_blocks", "skipped_count",
                        "filtered_count", "invalid_count", "catalog_errors")):
        reasons.append("incomplete_export")
    # Legacy inventories without an explicit verdict need independent XML
    # coverage as well as the exporter's count and empty warning list.
    if not evidence and not (paired and "flat_tag_count" in summary and summary.get("warnings") == []):
        reasons.append("missing_completeness_evidence")
    return reasons


def check_ifa_symbol_source(xml, cpu, *, source=None):
    """Verify the staged bytes against the selected CPU and original sibling manifest."""
    companion = _paired_manifest(source or xml)
    data = _read_manifest(companion) if companion else {}
    tree = _SymbolTree()
    _check_symbol_identity(_xml(xml, target=tree), cpu, data.get("project"))
    if tree.incomplete:
        raise ValueError("FreeTag 符号 XML 已标记为不完整导出")
    if "xml_sha256" in data and data["xml_sha256"] != _digest(xml):
        raise ValueError("FreeTag 符号 XML 与清单的来源摘要不一致")


def _check_inventory_pair(data, inventory):
    rows = data["tags"]
    count = data.get("summary", {}).get("flat_tag_count", len(rows))
    if type(count) is not int or count != len(rows):
        raise ValueError("FreeTag 清单的平铺数量与实际标签数不符")
    if Counter(t["plc_tag"] for t in rows) != Counter(t["plc_tag"] for t in inventory["tags"]):
        raise ValueError("FreeTag 符号 XML 与清单的变量清单不一致")


def _program_hints(data):
    """Untrusted replay names can require review, never authorize a move."""
    rows = data.get("program_instances", data.get("program_instance_hints"))
    if not isinstance(rows, list):
        return []
    return [dict(program_type=row["program_type"], instance=row["instance"]) for row in rows
            if isinstance(row, dict) and all(isinstance(row.get(k), str) and row[k].strip()
                                             for k in ("program_type", "instance"))]


def _program_evidence(data, mode, device, xml_cpu, reasons):
    # A replayed manifest alone does not prove which declaration an instance
    # came from. Only the scoped PLCopen tree (including a live snapshot) can.
    if mode not in ("plcopen", "openapi") or not xml_cpu or xml_cpu.casefold() != device.casefold():
        return [], False
    app = data.get("project", {}).get("app_name")
    if not isinstance(app, str) or not app.strip():
        return [], False
    instances = []
    for row in data.get("program_instances", []):
        program, instance = row["program_type"], row["instance"]
        if not all(isinstance(name, str) and name.strip() for name in (program, instance)):
            return [], False
        instances.append(dict(device=device, app_name=app, program_type=program, instance=instance,
                              old_prefix=f"{app}.{program}", new_prefix=f"{app}.{instance}"))
    verified = data.get("program_instances_complete") is True and not reasons
    return instances, verified


def _raw_source(root):
    # Do not let a discovered link redirect a sidecar read out of raw_root.
    for name in (_MANIFEST, "manifest.json", _SYMBOLS, "plcopen.xml", "raw/" + _MANIFEST):
        path = root / name
        if path.resolve().is_relative_to(root) and _local_file(path):
            return path.resolve()
    entries = [p for p in root.iterdir() if p.suffix.casefold() in (".xml", ".json")
               and p.resolve().is_relative_to(root) and p.is_file()]
    generated = [p for p in entries if re.fullmatch(r"generated_plc\..+\.xml", p.name, re.I)]
    if len(generated) == 1:
        return generated[0]
    if not entries:
        return root
    if len(entries) != 1:
        raise ValueError("raw_root 中未找到唯一的汇川清单或符号 XML")
    return entries[0]


def _source(binding, raw_root):
    reject_ifa_tool_overrides(binding.plc_filter)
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
            source = _raw_source(source)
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
        platform="inovance_ifa", project_extensions=(".fasln", ".inoapp", ".xml", ".json"),
        addressing_modes=("symbolic",), live_source="iFA OpenApi (HTTP/HTTPS)",
        offline_source="plc_export_tags.py / PLCopen / FreeTag", incremental=False, implemented=True,
    )

    def __init__(self, db=None, cache_root=None, *, skill_root=None, ifa_tool=None, runner=subprocess.run):
        self.db, self.runner = db, runner
        self.root = _local_path(cache_root, allow_missing=True) if cache_root is not None else None
        # Unconfigured discovery instances stay inactive until the first successful scan.
        self.capabilities = replace(self.capabilities, implemented=any(
            option is not None for option in (db, cache_root, skill_root, ifa_tool)))
        self.skill_root = skill_root
        self.ifa_tool = ifa_tool
        self.last_receipt = {"ok": False, "complete": False}
        self._cached = {}
        self._temp = None

    @property
    def script(self) -> Path:
        """Offline discovery only. Live commands independently verify the bundled bridge."""
        return bridge_root(self.skill_root) / "scripts/plc_export_tags.py"

    def build_command(self, binding: BindingConfig, out_dir: str | Path, *, raw_root=None) -> list[str]:
        """Build a read-only CLI invocation without writing anything or contacting iFA."""
        mode, source = _source(binding, raw_root)
        device = ""
        if mode in ("project", "inoapp"):
            source, _, device = _resolve_build(source, binding.plc_cpu)
            mode = "inoapp"
        return self._export_command(binding, out_dir, mode, source, device)

    def _export_command(self, binding, out_dir, mode, source, device):
        # Pin both the inspected file and the device, never a qualified UI label.
        out = Path(out_dir).resolve()
        root = _live_root(self.skill_root) if mode == "openapi" else bridge_root(self.skill_root)
        script = root / "scripts/plc_export_tags.py"
        entry = [_LIVE_BOOTSTRAP, str(Path(__file__).resolve().parents[3])] if mode == "openapi" else [_BOOTSTRAP]
        command = [sys.executable, "-I", "-B", "-X", "utf8", "-c", *entry, str(script),
                   "--driver", "inovance-freetag", "--out-dir", str(out),
                   "--xml-out", str(out / _SYMBOLS), "--manifest-out", str(out / _MANIFEST),
                   "--device-prefix=" + binding.hmi_device]
        options = binding.plc_filter
        for key in ("app_name", "project_name"):
            if options.get(key):
                command.append(f"--{key.replace('_', '-')}={options[key]}")
        if mode == "inoapp" and device:
            command.append("--expected-device-name=" + device)
        if mode == "plcopen":
            targets = _exporter(root)["plcopen_targets"](_xml(source))
            if "" not in targets:
                command.append("--device-name=" + _select_cpu(targets, binding.plc_cpu))
        if mode in ("inoapp", "plcopen"):
            return [*command, "--" + mode, str(source)]
        if mode != "openapi":
            raise ValueError("已有 FreeTag 清单或符号表无需调用导出器")
        command.extend(["--addr", _address(options), "--ifa-tool", _tool(options, self.ifa_tool)])
        if options.get("ifa_device_id"):
            command.append("--device-id=" + str(options["ifa_device_id"]))
        elif binding.plc_cpu:
            command.append("--device-name=" + binding.plc_cpu)
        if type(options.get("no_inoapp", False)) is not bool:
            raise ValueError("no_inoapp 必须是布尔值")
        selected = None
        if binding.plc_project_path and not options.get("no_inoapp"):
            project = _local_path(binding.plc_project_path, allow_missing=True)
            if project.is_file() and project.suffix.casefold() == ".inoapp":
                selected = project
            elif project.is_dir() or (project.is_file() and project.suffix.casefold() == ".fasln"):
                try:
                    selected, _, _ = _resolve_build(project, binding.plc_cpu)
                except (ValueError, OSError):
                    # Unavailable/ambiguous local enrichment never changes
                    # which controller is queried on the live endpoint.
                    pass
        if selected:
            command.extend(["--inoapp", str(selected)])
        elif options.get("no_inoapp", True):
            command.append("--no-inoapp")
        return command

    def _cache_folder(self, binding):
        folder = _local_path(self.root / binding.cache_key, allow_missing=True)
        if folder.parent != self.root:
            raise ValueError("无效的汇川缓存路径")
        folder.mkdir(parents=True, exist_ok=True)
        resolved = _local_path(folder)
        if resolved.parent != self.root or resolved != folder:
            raise ValueError("无效的汇川缓存路径")
        return resolved

    def _output(self, binding):
        if self.root is None:
            parent = Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "PlcMcgsSync-M4-iFA"
            _local_path(parent, allow_missing=True)
            parent.mkdir(parents=True, exist_ok=True)
            self._temp = tempfile.TemporaryDirectory(dir=parent)
            self.root = _local_path(self._temp.name)
        out = self._cache_folder(binding) / uuid4().hex
        out.mkdir()
        return out

    def collect(self, binding: BindingConfig, *, raw_root: str | Path | None = None,
                force_full: bool = False, baseline_tags=()) -> list[CanonicalTagIR]:
        start = monotonic()
        self.last_receipt = {"ok": False, "complete": False}
        if binding.plc_platform != "inovance_ifa":
            raise ValueError("需要汇川 iFA 绑定")
        mode, source = _source(binding, raw_root)
        if source and mode != "inoapp" and not source.exists():
            raise FileNotFoundError(f"汇川数据源不存在: {source}")
        resolved_cpu = ""
        actual = source
        compiled_device = ""
        if mode in ("project", "inoapp"):
            actual, resolved_cpu, compiled_device = _resolve_build(source, binding.plc_cpu)
        fingerprint = _digest(actual) if actual else None
        export_options = tuple(binding.plc_filter.get(k) for k in
                               ("app_name", "project_name", "max_elements", "max_depth"))
        if mode == "plcopen":
            export_options += (binding.plc_cpu.strip().casefold(),)
        companion = _paired_manifest(source) if mode == "freetag" else None
        if companion:
            companion_digest = _digest(companion)
            export_options += (companion_digest,)
        key = (binding.binding_id, mode, actual, fingerprint, binding.hmi_device, resolved_cpu, export_options)
        cached = self._cached.get(binding.binding_id)
        paired_xml = _paired_symbols(source) if mode == "manifest" else None
        hit = (not force_full and actual is not None and cached is not None and cached[0] == key and
               (mode != "manifest" or paired_xml == cached[3]) and
               all(_local_file(path) and _digest(path) == digest for path, digest in cached[1].items()))
        if hit:
            manifest, xml = cached[2:]
        elif mode == "manifest":
            manifest, xml = source, paired_xml
        elif mode == "freetag":
            out = self._output(binding)
            xml, manifest = out / _SYMBOLS, out / _MANIFEST
            xml.write_bytes(source.read_bytes())
            inventory = _symbol_manifest(xml, binding.plc_filter)
            if companion:
                # Replaying the XML directly must not erase exporter omissions.
                original = _read_manifest(companion)
                project = original.get("project", {})
                device = _check_symbol_identity(_xml(xml), binding.plc_cpu, project)
                if "xml_sha256" in original and original["xml_sha256"] != inventory["xml_sha256"]:
                    raise ValueError("FreeTag 符号 XML 与清单的来源摘要不一致")
                _check_inventory_pair(original, inventory)
                kinds = {row["plc_tag"]: row.get("container_kind") for row in original["tags"]}
                for row in inventory["tags"]:
                    kind = kinds[row["plc_tag"]]
                    if isinstance(kind, str) and kind.casefold() in ("prg", "gvl"):
                        row["container_kind"] = kind
                inventory["program_instance_hints"] = _program_hints(original)
                warnings = _export_warnings(original)
                if _inventory_reasons(original, warnings, paired=bool(device)):
                    inventory["summary"]["complete"] = False
                    inventory["summary"]["warnings"].extend(warnings)
                if project.get("multi_controller") is True:
                    inventory["project"]["multi_controller"] = True
            manifest.write_text(json.dumps(inventory, ensure_ascii=False), "utf-8")
        else:
            out = self._output(binding)
            command = self._export_command(binding, out, "inoapp" if mode == "project" else mode,
                                           actual, compiled_device)
            result = self.runner(command, cwd=out, capture_output=True, encoding="utf-8", errors="replace",
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if result.returncode:
                raise RuntimeError(f"汇川导出失败 (exit={result.returncode}): "
                                   f"{(result.stderr or result.stdout or '')[-1000:]}")
            manifest, xml = out / _MANIFEST, out / _SYMBOLS
            if any(p.resolve().parent != out or not _local_file(p) for p in (manifest, xml)):
                raise ValueError("汇川导出结果缺少清单或符号 XML")
            if mode == "plcopen":
                data = json.loads(manifest.read_text("utf-8-sig"))
                _plcopen_comments(source, data, _exporter(bridge_root(self.skill_root))["select_plcopen_scope"])
                manifest.write_text(json.dumps(data, ensure_ascii=False), "utf-8")

        digests = {path: _digest(path) for path in (manifest, xml) if path}
        symbols = _xml(_local_path(xml)) if xml else None
        data = _read_manifest(manifest)
        project = data.get("project", {})
        if compiled_device and str(project.get("device_name") or "").strip().casefold() != compiled_device.casefold():
            raise ValueError(".inoapp 与导出清单的控制器不一致")
        xml_cpu = ""
        if symbols is not None:
            expected = binding.plc_cpu if mode == "manifest" else compiled_device
            # Older non-replay exporters sometimes omit the entire header.
            if compiled_device or mode in ("manifest", "plcopen") or symbols.find("Header/ProjectInfo") is not None:
                xml_cpu = _check_symbol_identity(symbols, expected, project)
            elif symbols.tag != "Symbolconfiguration":
                raise ValueError("汇川导出 XML 格式错误")
            if "xml_sha256" in data and data["xml_sha256"] != digests[xml]:
                raise ValueError("FreeTag 符号 XML 与清单的来源摘要不一致")
        warnings = _export_warnings(data)
        device_id = None
        if mode == "openapi":
            addr = _address(binding.plc_filter)
            name = data.get("project", {}).get("device_name")
            if "openapi" in data:
                endpoint = data["openapi"]
                if isinstance(endpoint, dict) and endpoint.get("addr") == addr:
                    device_id = endpoint.get("device_id")
            elif isinstance(name, str) and isinstance(data.get("source"), str):
                # Legacy exporters placed the endpoint and device in a
                # description. Match the complete name, including slashes.
                identity = re.fullmatch(re.escape(f"live-ifa:{addr} (device={name}/") +
                                        r"(.+?)\)(?: \+ inoapp:.+)?", data["source"])
                if identity:
                    device_id = identity[1]
            pinned = str(binding.plc_filter.get("ifa_device_id") or "")
            if (not isinstance(name, str) or not name or not isinstance(device_id, str) or not device_id
                    or pinned and device_id.casefold() != pinned.casefold()
                    or binding.plc_cpu and binding.plc_cpu.casefold() != name.casefold()):
                raise ValueError("iFA OpenApi 设备或地址与采集请求不符")
            resolved_cpu = name
        elif mode == "plcopen":
            project = data.get("project", {})
            if not project.get("device_name"):
                raise ValueError("PLCopen 导出清单缺少控制器名称")
            resolved_cpu = _select_cpu([_replay_cpu(project, actual)], binding.plc_cpu)
        elif not resolved_cpu:
            if xml_cpu:
                resolved_cpu = _select_cpu([xml_cpu], binding.plc_cpu)
            elif not project.get("device_name") and binding.plc_cpu:
                resolved_cpu = binding.plc_cpu
            else:
                resolved_cpu = _select_cpu([_replay_cpu(project, actual)], binding.plc_cpu)
        baseline = {t.canonical_key.casefold(): t for t in baseline_tags}
        # FreeTag keys contain only the symbol. A baseline from a shared
        # document cannot prove which CPU supplied a comment or missing leaf.
        shared = data.get("project", {}).get("multi_controller") is True
        tags = _tags(data, actual or manifest, binding.plc_filter, {} if shared else baseline)
        if mode == "manifest" and xml:
            # Old exports have no file digest. A matching device name alone
            # does not bind a list of symbols to a particular project revision.
            inventory = _symbol_manifest(xml, binding.plc_filter)
            _check_inventory_pair(data, inventory)
            warnings.extend(inventory["summary"]["warnings"])
        reasons = _inventory_reasons(data, warnings, paired=bool(xml_cpu))
        filtered = sum("binding_filter" in t.exclusion_reasons for t in tags)
        if filtered:
            reasons.append("binding_filter")
        instances, verified = _program_evidence(data, mode, resolved_cpu, xml_cpu, reasons)
        unresolved = data.get("unresolved_program_instances", []) if mode in ("plcopen", "openapi") else []
        if reasons and baseline:
            # A partial export is usable, but an omitted leaf is not evidence
            # of a deletion. Keep its identity visible for manual review.
            present = {t.canonical_key.casefold() for t in tags}
            if shared:
                # A selected task can prove its declaration is missing, but
                # cannot prove ownership of arbitrary rows in a shared file.
                # Leave pending baseline rows to the binding-aware orchestrator.
                app = project.get("app_name")
                omitted = tuple(f"ifa::{app}.{name}.".casefold() for row in unresolved
                                for name in (row["instance"], row["program_type"]) if name)
                if any(baseline[key].container_kind != "prg" or not key.startswith(omitted)
                       for key in baseline.keys() - present):
                    raise ValueError("PLCopen 多控制器导出不完整，无法核实缺失变量的控制器归属")
            else:
                tags.extend(replace(t, eligibility="pending_validation", exclusion_reasons=["incomplete_export"],
                                    content_hash="") for key, t in baseline.items() if key not in present)
        if (any(_digest(path) != digest for path, digest in digests.items())
                or companion and _digest(companion) != companion_digest):
            raise ValueError("采集期间汇川清单或符号 XML 发生变化，请重新扫描")
        if actual and ((mode == "project" and _controllers(source).get(resolved_cpu) != actual)
                       or _digest(_local_path(actual)) != fingerprint):
            raise ValueError("采集期间汇川工程发生变化，请重新扫描")
        if self.db is not None and not reasons:
            self.db.replace_blocks(binding.binding_id, [dict(
                collection="ifa", block_name="FreeTag",
                modified_utc=datetime.fromtimestamp((actual or manifest).stat().st_mtime, timezone.utc).isoformat(),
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
            warnings=warnings, complete=not reasons, partial_export=bool(reasons), incomplete_reasons=reasons,
            program_instances=instances, program_instances_complete=verified,
            app_name=project.get("app_name") or "",
            program_instance_hints=_program_hints(data) if mode in ("manifest", "freetag") else [],
            program_kinds_known=all(str(row.get("container_kind")).casefold() in ("prg", "gvl")
                                    for row in data["tags"]),
            unresolved_program_instances=unresolved,
            filtered_count=filtered,
            ifa_device_id=device_id, elapsed_ms=round((monotonic() - start) * 1000),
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
