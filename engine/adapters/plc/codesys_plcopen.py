"""Offline PLCopen TC6 and CODESYS Symbol Configuration readers.

Only declared symbols are expanded. No target ABI is assumed for an aggregate
bound to an absolute address. A failed expansion never yields a partial view.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from itertools import product
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from engine.ir.models import BindingConfig, CanonicalTagIR
from .base import IPlcSourceAdapter, PlcCapabilities
from .variable_comments import plcopen_comment
from .tabular_plc import access_mode, choose_cpu, matches_filter, parse_address, read_xml, source_stamp, type_info


_MAX_FILE = 32 * 1024 * 1024
_PROGRAM_VARS = {"inputvars", "outputvars", "inoutvars", "localvars"}
_NODES = {"node", "symbol"}
_TYPE_DEFS = {"typesimple", "typeuserdef", "typearray", "typestring", "typealias", "typeenum"}
_RIGHTS = {"NONE": 0, "RO": 1, "WO": 2, "RW": 3}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].casefold()


def _children(node: ET.Element, *names: str):
    return (child for child in node if _local(child.tag) in names)


def _child(node: ET.Element, *names: str):
    return next(_children(node, *names), None)


def _get(node: ET.Element, *names: str) -> str:
    values = {_local(k): v.strip() for k, v in node.attrib.items()}
    for name in names:
        if values.get(name):
            return values[name]
    child = _child(node, *names)
    return child.text.strip() if child is not None and child.text else ""


def _read_project(path: Path) -> ET.Element:
    if path.suffix.casefold() != ".xml":
        raise ValueError("invalid_source: expected an .xml file")
    with path.open("rb") as stream:
        data = stream.read(_MAX_FILE + 1)
    if len(data) > _MAX_FILE:
        raise ValueError("file_limit: XML exceeds 32 MiB")
    root = read_xml(data)
    if _local(root.tag) not in {"project", "symbolconfiguration", "symbols", "symbolconfig", "nodelist"}:
        raise ValueError(f"unsupported_xml: {root.tag}")
    return root


def _controllers(root: ET.Element) -> dict[str, ET.Element]:
    """TC6 resources own their GVLs. A configuration is a target only without resources."""
    targets = []
    if _local(root.tag) == "project":
        resources = {}
        for config in root.iter():
            if _local(config.tag) == "configuration":
                nested = list(_children(config, "resource"))
                if nested:
                    resources.update((node, _get(config, "name")) for node in nested)
                else:
                    targets.append((_get(config, "name"), "", config))
        for node in root.iter():
            if _local(node.tag) == "resource":
                config = resources.get(node, "")
                targets.append((_get(node, "name") or config, config, node))
    else:
        # A single Application can contain many GVLs. Only a distinct device
        # layer above Application identifies separate controllers.
        nodes = _child(root, "nodelist", "symbols", "symbollist")
        for node in _children(nodes if nodes is not None else root, *_NODES):
            if any(_get(child, "name").casefold() == "application" for child in _children(node, *_NODES)):
                targets.append((_get(node, "name"), "", node))
    if not targets:
        fields = ("devicename", "controllername", "cpuname", "targetname", "cpu", "controller", "device")
        header = _child(root, "header", "fileheader")
        name = _get(root, *fields) or (_get(header, *fields) if header is not None else "")
        if not name and header is not None:
            device = _child(header, "device", "controller", "cpu", "project")
            if device is not None:
                name = _get(device, *fields) or (_get(device, "name") if _local(device.tag) != "project" else "")
        return {name: root}
    counts = Counter(name.casefold() for name, _, _ in targets)
    result, seen = {}, set()
    for name, config, node in targets:
        if counts[name.casefold()] > 1 and config:
            name = f"{config}.{name}"
        if (not name and len(targets) > 1) or name.casefold() in seen:
            raise ValueError(f"ambiguous_cpu: 控制器名称缺失或重复 {name!r}")
        seen.add(name.casefold())
        result[name] = node
    return result


def _select_controller(root: ET.Element, requested: str, fallback: str) -> str:
    targets = _controllers(root)
    resolved = choose_cpu(requested, targets, fallback)
    if len(targets) > 1:
        selected = targets[resolved]
        excluded = set(targets.values()) - {selected}

        def instances():
            return {_get(node, "typename").casefold() for node in root.iter()
                    if _local(node.tag) == "pouinstance"}

        assigned = instances()
        # Prune only this in-memory tree, keeping common type declarations.
        for parent in root.iter():
            if len(parent):
                parent[:] = [child for child in parent if child not in excluded and (
                    _local(child.tag) != "configuration" or child is selected or selected in child)]
        other_programs = assigned - instances()
        if other_programs:
            for parent in root.iter():
                for program in list(_children(parent, "pou")):
                    if (_get(program, "poutype").casefold() == "program"
                            and _get(program, "name").casefold() in other_programs):
                        parent.remove(program)
    return resolved


def _symbol_container(names):
    if len(names) > 2 and names[0].casefold().startswith(("gvl", "plc_prg")):
        return names[0]
    for index, token in enumerate(names[:-2]):
        if token.casefold() == "application":
            return names[index + 1]
    return names[-2] if len(names) > 1 else "GVL"


def inspect_codesys_cpus(project: Path, *, plc_filter: dict) -> list[dict]:
    """Inspect declarations without expanding arrays, FBs or user-defined types."""
    path = Path(project)
    stamp = source_stamp(path)
    root = _read_project(path)
    targets = _controllers(root)
    header = _child(root, "fileheader", "header")
    product = _get(header, "productname", "companyname", "vendor") if header is not None else ""
    vendor = product or ("PLCopen TC6" if _local(root.tag) == "project" else "CODESYS")
    parents = {child: config for config in root.iter() if _local(config.tag) == "configuration"
               for child in _children(config, "resource")}
    scopes = {node: set() for node in set(targets.values()) | set(parents.values())}
    common, types, programs = set(), set(), {}
    instances = {node: set() for node in scopes}
    assigned = set()
    depth = _limit(plc_filter.get("max_depth", 32), "max_depth", 64)
    # A resource inherits its own configuration's declarations and project globals.
    stack = [(root, None, ())]
    while stack:
        node, scope, names = stack.pop()
        if node in scopes:
            scope = node
        groups = scopes.get(scope, common)
        kind = _local(node.tag)
        if kind in ("datatype", "typeuserdef"):
            types.add(_get(node, "name"))
        elif kind == "globalvars":
            groups.add(_get(node, "name") or "GVL")
        elif kind == "pou" and _get(node, "poutype").casefold() == "program":
            name = _get(node, "name")
            programs[name.casefold()] = name
        elif kind == "pouinstance" and scope is not None:
            key = _get(node, "typename").casefold()
            instances[scope].add(key)
            assigned.add(key)
        elif kind in _NODES:
            names += tuple(p for p in _parts(_get(node, "name", "iecname")) if isinstance(p, str))
            if len(names) > depth + 1:
                raise ValueError(f"max_depth: {depth}")
            if _child(node, *_NODES, "nodelist", "symbols") is None:
                groups.add(_symbol_container(names))
        stack.extend((child, scope, names) for child in node)
    if source_stamp(path) != stamp:
        raise ValueError("source_changed: XML changed during scan")
    cpus = []
    common.update(programs[key] for key in programs.keys() - assigned)
    for name, node in targets.items():
        config = parents.get(node, node)
        active = instances[node] | instances[config]
        groups = sorted(common | scopes[node] | scopes[config] | {programs[k] for k in active if k in programs})
        if not groups and not name:
            raise ValueError("missing_declarations: no readable variable declarations")
        summary = f"{vendor} · {len(groups)} 个变量组 · {len(types)} 个 UDT"
        if groups:
            summary += "（" + "、".join(groups[:6]) + ("…" if len(groups) > 6 else "") + "）"
        cpus.append(dict(name=name or path.stem, db_count=0, tag_table_count=len(groups),
                         udt_count=len(types), summary=summary))
    return cpus


def _typename(node: ET.Element) -> str:
    return _get(node, "iecname", "name") or node.tag.rsplit("}", 1)[-1]


def _path(parts: tuple) -> str:
    result = ""
    for part in parts:
        if isinstance(part, list):
            result += "[" + ",".join(map(str, part)) + "]"
        else:
            result += ("." if result else "") + part
    return result


def _parts(name: str) -> tuple:
    """A Symbol Configuration can also contain dotted, already indexed names."""
    parts = []
    if len(name) > 4096:
        raise ValueError("invalid_symbol: name too long")
    for segment in name.split("."):
        match = re.fullmatch(r"([^\[\]]*)((?:\[\s*-?\d+(?:\s*,\s*-?\d+)*\s*\])*)", segment)
        if not segment or not match:
            raise ValueError(f"invalid_symbol: {name!r}")
        if match[1]:
            parts.append(match[1])
        for group in re.findall(r"\[([^\]]+)\]", match[2]):
            parts.append([int(i) for i in group.split(",")])
    return tuple(parts)


def _limit(value: int, name: str, ceiling: int) -> int:
    if type(value) is not int or not 1 <= value <= ceiling:
        raise ValueError(f"{name}: expected integer 1..{ceiling}")
    return value


def _bounds(node: ET.Element | None, text: str) -> list[dict]:
    pairs = []
    if node is not None:
        for dim in _children(node, "dimension", "arraydim", "arraydimension"):
            lo = _get(dim, "lower", "lowerbound", "lowbound", "minrange", "minindex", "min")
            hi = _get(dim, "upper", "upperbound", "highbound", "maxrange", "maxindex", "max")
            count = _get(dim, "count", "elements")
            if not hi and re.fullmatch(r"[+-]?\d{1,10}", lo) and re.fullmatch(r"\d{1,10}", count):
                hi = str(int(lo) + int(count) - 1)
            pairs.append((lo, hi))
    if not pairs:
        pairs = [tuple(s.strip().split("..")) for s in text.split(",")]
    if len(pairs) > 16:
        raise ValueError("invalid_array: too many dimensions")
    result = []
    for pair in pairs:
        if len(pair) != 2 or not all(re.fullmatch(r"[+-]?\d{1,10}", x.strip()) for x in pair):
            raise ValueError(f"invalid_array: expected constant bounds, got {pair!r}")
        lower, upper = map(int, pair)
        if upper < lower:
            raise ValueError(f"invalid_array: {lower}..{upper}")
        result.append({"lower": lower, "upper": upper})
    return result


def _attributes(node: ET.Element) -> dict[str, str]:
    """TC6 extensions often place symbol restrictions under addData/data/Attributes."""
    values = {}
    for extra in _children(node, "adddata", "attributes"):
        for item in extra.iter():
            if _local(item.tag) == "attribute":
                key = _get(item, "name").replace("_", "").casefold()
                values[key] = _get(item, "value") or (item.text or "").strip()
    return values


@dataclass(frozen=True)
class _Context:
    parts: tuple = ()
    container: str = ""
    kind: str = "gvl"
    dimensions: tuple = ()
    rights: int = 3
    visible: bool = True
    comment: str = ""
    comment_available: bool = False
    address: str = ""
    base_only: bool = False

    def child(self, node: ET.Element, name: str = "") -> _Context:
        # Nested permissions can restrict but cannot grant rights denied by an ancestor.
        rights = self.rights
        attrs = _attributes(node)
        for value in (_get(node, "access"), _get(node, "accessrights"), _get(node, "accesslevel"),
                      attrs.get("symbol"), attrs.get("access")):
            if value:
                try:
                    rights &= _RIGHTS[access_mode(value)]
                except ValueError as exc:
                    raise ValueError(f"invalid_access: {value}") from exc

        def disabled(prop, alias):
            return any(v.casefold() in {"false", "0", "no"} for v in
                       (_get(node, prop), _get(node, alias), attrs.get(prop, ""), attrs.get(alias, "")))

        if (any(_get(node, key).casefold() in {"true", "1", "yes"} for key in ("constant", "readonly"))
                or attrs.get("readonly", "").casefold() in {"true", "1", "yes"}
                or disabled("externalwritable", "writable")):
            rights &= 1
        if disabled("externalreadable", "readable"):
            rights &= 2
        if disabled("externalaccessible", "accessible"):
            rights = 0
        visible = not disabled("externalvisible", "visible")
        address = _get(node, "address", "logicaladdress", "directaddress")
        comment = plcopen_comment(node)
        return replace(self, parts=self.parts + (_parts(name) if name else ()),
                       rights=rights, visible=self.visible and visible,
                       comment=self.comment if comment is None else comment,
                       comment_available=self.comment_available or comment is not None,
                       address=address or self.address, base_only=False if address else self.base_only)


class _Reader:
    def __init__(self, source: Path, filters: dict, receipt: dict, depth: int, limit: int,
                 retain_filtered=False):
        self.retain_filtered = retain_filtered
        self.source = str(source)
        self.modified = source_stamp(source)
        self.filters = filters
        self.eligible_only = filters.get("eligible_only", filters.get("only_eligible", False))
        if not isinstance(self.eligible_only, bool):
            raise ValueError("invalid_filter: eligible_only must be boolean")
        self.receipt = receipt
        self.depth = min(depth, _limit(filters.get("max_depth", depth), "max_depth", 64))
        self.limit = min(limit, _limit(filters.get("max_elements", limit), "max_elements", 1_000_000))
        self.types: dict[str, ET.Element] = {}
        self.tags: list[CanonicalTagIR] = []
        self.seen: set[str] = set()
        self.orders = Counter()
        self.visits = 0
        self.text_budget = 64 * 1024 * 1024

    def _register(self, name: str, node: ET.Element):
        key = name.casefold()
        if not key or self.types.setdefault(key, node) is not node:
            raise ValueError(f"duplicate_type: {name!r}")

    def plcopen(self, root: ET.Element):
        programs = []
        globals_ = []
        for node in root.iter():
            kind = _local(node.tag)
            if kind == "datatype" and _child(node, "basetype") is not None:
                self._register(_get(node, "name"), node)
            elif kind == "pou":
                role = _get(node, "poutype").casefold()
                if role == "program":
                    programs.append(node)
                elif role == "functionblock":
                    self._register(_get(node, "name"), node)
            elif kind == "globalvars":  # also covers CODESYS addData GVL extensions
                globals_.append(node)
        if not globals_ and not programs:
            raise ValueError("missing_declarations: no globalVars or program POUs")
        for group in globals_:
            name = _get(group, "name") or "GVL"
            ctx = _Context(container=name).child(group, name)
            for var in _children(group, "variable"):
                self._var(var, ctx, (), 0)
        for program in programs:
            name = _get(program, "name")
            if not name:
                raise ValueError("invalid_symbol: program name missing")
            self._program(program, _Context(container=name, kind="program").child(program, name), (), 0)

    def _program(self, node, ctx, active, depth):
        interface = _child(node, "interface")
        if interface is None:
            return
        for section in _children(interface, *_PROGRAM_VARS):
            parent = ctx.child(section)
            for var in _children(section, "variable"):
                self._var(var, parent, active, depth)

    def symbols(self, root: ET.Element):
        for node in root.iter():
            if _local(node.tag) in _TYPE_DEFS:
                self._register(_get(node, "name"), node)
                iec = _get(node, "iecname")
                if iec and _local(node.tag) in {"typeuserdef", "typearray"}:
                    self._register(iec, node)
        declarations = _child(root, "nodelist", "symbols", "symbollist")
        if declarations is None:
            declarations = root
        nodes = list(_children(declarations, *_NODES))
        if not nodes:
            raise ValueError("missing_declarations: no symbol nodes")
        for node in nodes:
            self._node(node, _Context(), 0)

    def _node(self, node: ET.Element, parent: _Context, depth: int):
        self._check_depth(depth)
        name = _get(node, "name", "iecname")
        if not name:
            raise ValueError("invalid_symbol: node name missing")
        ctx = parent.child(node, name)
        nested = list(_children(node, *_NODES))
        for group in _children(node, "nodelist", "symbols"):
            nested.extend(_children(group, *_NODES))
        if nested:
            # Explicit child selections take precedence over a whole UDT definition.
            if _get(node, "type", "typename"):
                ctx = replace(ctx, base_only=bool(ctx.address))
            for child in nested:
                self._node(child, ctx, depth + 1)
            return
        names = [s for s in ctx.parts if isinstance(s, str)]
        container = _symbol_container(names)
        kind = "program" if container.casefold() in {"plc_prg", "main"} else "gvl"
        ref = _get(node, "type", "typename", "datatype", "iectype")
        self._expand(ref, replace(ctx, container=container, kind=kind), (), depth)

    def _var(self, node: ET.Element, parent: _Context, active: tuple, depth: int):
        name = _get(node, "iecname", "name")
        if not name:
            raise ValueError("invalid_symbol: unnamed variable")
        child = parent.child(node, name)
        ref = _child(node, "type")
        if ref is None:
            ref = _get(node, "type", "typename", "datatype")
        self._expand(ref, child, active, depth)

    def _check_depth(self, depth: int):
        if depth > self.depth:
            raise ValueError(f"max_depth: {self.depth}")

    def _expand(self, spec, ctx: _Context, active: tuple, depth: int):
        self._check_depth(depth)
        # Also bound visits to empty structs and FBs that produce no leaves.
        self.visits += 1
        if self.visits > 32 * self.limit + 1024:
            raise ValueError("max_elements: expansion work limit exceeded")
        # Unwrap PLCopen's structural wrappers without treating them as a level of nesting.
        while isinstance(spec, ET.Element) and _local(spec.tag) in {"type", "basetype", "datatype"}:
            if not len(spec):
                spec = (spec.text or "").strip() or _get(spec, "name")
                break
            spec = _child(spec, "basetype") if _local(spec.tag) == "datatype" else spec[0]
            if spec is None:
                raise ValueError("invalid_type: missing base type")
        if isinstance(spec, ET.Element) and _local(spec.tag) == "derived":
            spec = _get(spec, "name")
        if isinstance(spec, str):
            key = spec.casefold()
            if key in active:
                raise ValueError(f"cyclic_type: {' -> '.join((*active, key))}")
            if key in self.types:
                self._expand(self.types[key], ctx, (*active, key), depth + 1)
                return
            if re.match(r"ARRAY\s*\[", spec, re.I):
                self._array(None, spec, ctx, active, depth)
                return
            self._emit(spec, ctx)
            return

        kind = _local(spec.tag)
        if kind in {"struct", "typeuserdef"}:
            nested = replace(ctx, base_only=bool(ctx.address))
            members = list(_children(spec, "variable", "userdefelement", "member"))
            for fields in _children(spec, "members", "userdefelements"):
                members.extend(_children(fields, "userdefelement", "member"))
            if not members:
                raise ValueError(f"invalid_type: no members for {_path(ctx.parts)}")
            for var in members:
                self._var(var, nested, active, depth + 1)
        elif kind == "pou":
            self._program(spec, replace(ctx, base_only=bool(ctx.address)), active, depth + 1)
        elif kind in {"array", "typearray"}:
            self._array(spec, _get(spec, "iecname"), ctx, active, depth)
        elif kind == "typealias":
            self._expand(_get(spec, "basetype", "type"), ctx, active, depth + 1)
        else:
            label = _typename(spec)
            if kind in {"typesimple", "typestring"} and not _get(spec, "iecname"):
                label = _get(spec, "typeclass") or label.removeprefix("T_")
            length = _get(spec, "length", "strlength", "stringlength")
            if length and label.upper() in {"STRING", "WSTRING"}:
                label = f"{label}[{length}]"
            self._emit(label, ctx)

    def _array(self, node, text, ctx, active, depth):
        match = re.fullmatch(r"ARRAY\s*\[(.+?)\]\s*OF\s+(.+)", text, re.I)
        dims = _bounds(node, match[1] if match else "")
        item = None
        if node is not None:
            item = _child(node, "basetype", "elementtype")
            if item is None:
                item = _get(node, "basetype", "elementtype", "type")
        if item is None or isinstance(item, str) and not item:
            if not match:
                raise ValueError("invalid_array: no element type")
            item = match[2].strip()
        size = 1
        ranges = []
        for dim in dims:
            size *= dim["upper"] - dim["lower"] + 1
            if size > self.limit - len(self.seen):
                raise ValueError(f"max_elements: {self.limit}")
            ranges.append(range(dim["lower"], dim["upper"] + 1))
        for indexes in product(*ranges):
            child = replace(ctx, parts=(*ctx.parts, list(indexes)), dimensions=(*ctx.dimensions, *dims),
                            base_only=bool(ctx.address))
            self._expand(item, child, active, depth + 1)

    def _emit(self, label: str, ctx: _Context):
        path = _path(ctx.parts)
        # One large inherited comment or prefix can be replicated across every array item.
        self.text_budget -= len(path) + len(ctx.comment) + len(label) + len(ctx.address)
        if self.text_budget < 0:
            raise ValueError("max_elements: expanded symbol text exceeds limit")
        if path.casefold() in self.seen:
            raise ValueError(f"duplicate_symbol: {path}")
        if len(self.seen) >= self.limit:
            raise ValueError(f"max_elements: {self.limit}")
        self.seen.add(path.casefold())
        order = self.orders[ctx.container]
        self.orders[ctx.container] += 1
        excluded = not matches_filter(self.filters, ctx.container, path, vendor="codesys")
        if excluded and not self.retain_filtered:
            return
        iec = label.strip().upper()
        if self.receipt["format"] == "codesys" and iec.startswith("T_") and type_info(iec[2:])[0] != "Unknown":
            iec = iec[2:]
        canonical, mcgs, length = type_info(iec)
        issues = []
        if canonical == "Unknown":
            issues.append("unknown_type")
        rights = ctx.rights
        address = {}
        if ctx.address:
            try:
                address = parse_address(ctx.address, "codesys")
            except ValueError:
                address = {"logical_address": ctx.address}
                issues.append("invalid_address")
            if ctx.address.upper().startswith("%I"):
                rights &= 1
            if address.get("bit_offset") is not None and canonical != "Bool" and not ctx.base_only:
                issues.append("bit_type_mismatch")
            if ctx.base_only:
                address = {"logical_address": address["logical_address"]}
                issues.append("aggregate_address_layout_unknown")
        for issue in issues:
            self.receipt["diagnostics"].append({"code": issue, "path": path, "type": iec, "address": ctx.address})
        eligibility = "pending_validation" if issues else "eligible"
        if not rights or not ctx.visible:
            issues.append("access_denied" if not rights else "hidden")
            eligibility = "excluded"
        if excluded:
            issues.append("binding_filter")
            if eligibility == "eligible":
                eligibility = "excluded"
        if self.eligible_only and eligibility != "eligible" and not self.retain_filtered:
            return
        key = f"codesys_plcopen::{path}"
        if address:
            key += "@" + address["logical_address"]
        self.tags.append(CanonicalTagIR(
            canonical_key=key, platform="codesys_plcopen", symbolic_path=path,
            symbol_parts=[p.copy() if isinstance(p, list) else p for p in ctx.parts],
            container_name=ctx.container, container_kind=ctx.kind, member_order=order,
            addressing_mode="hybrid" if address else "symbolic", **address,
            iec_type=iec, canonical_type=canonical, mcgs_kind=mcgs, string_length=length,
            array_dimensions=[d.copy() for d in ctx.dimensions], access=("RO", "RO", "WO", "RW")[rights],
            external_accessible=bool(rights), external_visible=ctx.visible, external_writable=bool(rights & 2),
            eligibility=eligibility, exclusion_reasons=issues, comment=ctx.comment,
            comment_available=ctx.comment_available,
            source_file=self.source, source_modified_utc=self.modified))


class CodesysPlcopenAdapter(IPlcSourceAdapter):
    platform = "codesys_plcopen"
    capabilities = PlcCapabilities(platform, (".xml",), ("symbolic", "hybrid"),
                                   "", "PLCopen TC6 / CODESYS Symbol Configuration XML", False)

    def __init__(self, *, max_depth: int = 32, max_elements: int = 100_000, retain_filtered: bool = False):
        self.retain_filtered = retain_filtered
        self.max_depth = _limit(max_depth, "max_depth", 64)
        self.max_elements = _limit(max_elements, "max_elements", 1_000_000)
        self.last_receipt: dict = {}

    def collect(self, binding: BindingConfig, *, raw_root: str | Path | None = None,
                force_full: bool = False) -> list[CanonicalTagIR]:
        receipt = self.last_receipt = {"ok": False, "platform": self.platform, "tag_count": 0, "diagnostics": []}
        try:
            path = Path(raw_root or binding.plc_project_path).resolve()
            if path.is_dir() and raw_root is not None:
                files = [f for f in path.iterdir() if f.suffix.casefold() == ".xml" and f.is_file()]
                if len(files) != 1:
                    raise ValueError("invalid_source: expected exactly one XML file")
                path = files[0]
            receipt["source_file"] = str(path)
            reader = _Reader(path, binding.plc_filter, receipt, self.max_depth, self.max_elements,
                             self.retain_filtered)
            root = _read_project(path)
            receipt["resolved_cpu"] = _select_controller(root, binding.plc_cpu, path.stem)
            if _local(root.tag) == "project":
                receipt["format"] = "plcopen"
                reader.plcopen(root)
            else:
                receipt["format"] = "codesys"
                reader.symbols(root)
            if not reader.seen:
                raise ValueError("missing_declarations: no readable variable declarations")
            if source_stamp(path) != reader.modified:
                raise ValueError("source_changed: XML changed during scan")
        except (OSError, ValueError, ET.ParseError) as exc:
            code = str(exc).split(":", 1)[0]
            if not re.fullmatch("[a-z_]+", code):
                code = "source_error" if isinstance(exc, OSError) else "invalid_xml"
            receipt["diagnostics"].append({"code": code, "detail": str(exc)})
            receipt.update(error_code=code, error=str(exc))
            if isinstance(exc, ET.ParseError):
                raise ValueError(f"invalid_xml: {exc}") from exc
            raise
        receipt.update(ok=True, tag_count=len(reader.tags), filtered_count=len(reader.seen) - len(reader.tags),
                       support_counts=dict(Counter(tag.eligibility for tag in reader.tags)))
        return reader.tags
