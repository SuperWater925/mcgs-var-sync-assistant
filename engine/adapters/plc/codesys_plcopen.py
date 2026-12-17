"""Offline PLCopen TC6 and CODESYS Symbol Configuration readers.

Only declared symbols are expanded. No target ABI is assumed for an aggregate
bound to an absolute address. A failed expansion never yields a partial view.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from engine.ir.models import BindingConfig, CanonicalTagIR
from .base import IPlcSourceAdapter, PlcCapabilities
from .variable_comments import comment_languages, plcopen_comments, xml_language
from .tabular_plc import access_mode as _table_access
from .tabular_plc import choose_cpu, matches_filter, parse_address, source_stamp, type_info


_EXTENSIONS = (".xml", ".plcopen", ".plcopenxml", ".tc6", ".symbolconfiguration", ".symbolconfig", ".symxml")
_PROGRAM_VARS = {"inputvars", "outputvars", "inoutvars", "localvars", "accessvars"}
_NODES = {"node", "symbol", "device", "controller", "application", "gvl", "program", "pou", "variable",
          "globalvars", "globalvarlist", "globalvariablelist", "pouinstance"}
_STRUCT_TYPES = {"typeuserdef", "typestruct", "typestructure", "typeunion", "typefunctionblock", "typefb"}
_TYPE_DEFS = _STRUCT_TYPES | {"typesimple", "typearray", "typestring", "typealias", "typeenum",
                              "typesubrange", "typesubrangesigned", "typesubrangeunsigned"}
_GROUP_ROLES = {"globalvars", "globalvarlist", "globalvariablelist", "gvl"}
_PROGRAM_ROLES = {"program", "pou", "prg", "pouinstance"}
_RIGHTS = {"NONE": 0, "RO": 1, "WO": 2, "RW": 3}


def access_mode(value: str | int, default: str = "RW") -> str:
    """CODESYS read and write flags form a two-bit mask."""
    text = str(value).strip()
    key = re.sub(r"[\s_.:/|,+&-]+", "", text.casefold())
    if key in {"fullcontrol", "allaccess", "readwrite", "true", "yes"}:
        return "RW"
    if key in {"hidden", "false", "no"}:
        return "NONE"
    if re.fullmatch(r"(?:0x)?0*[0-3]", text, re.I):
        return ("NONE", "RO", "WO", "RW")[int(text, 16)]
    return _table_access(value, default)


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


class _ProjectTree(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("invalid_xml: XML DTD/entity declarations are not supported")


def _read_project(path: Path) -> ET.Element:
    # Feed the parser directly. No extension check, extra whole-file buffer or
    # fixed export-size threshold. Reject a DTD before processing its entities.
    try:
        root = ET.parse(path, parser=ET.XMLParser(target=_ProjectTree())).getroot()
    except (LookupError, ET.ParseError) as exc:
        raise ValueError(f"invalid_xml: {path.name}: {exc}") from exc
    if _local(root.tag) not in {"project", "symbolconfiguration", "symbols", "symbolconfig", "nodelist"}:
        raise ValueError(f"unsupported_xml: {root.tag}")
    return root


def _source_path(value: str | Path) -> Path:
    if not value or not str(value).strip():
        raise ValueError("invalid_source: provide a PLCopen export file or directory")
    return Path(value).resolve()


def _documents(path: Path, diagnostics: list):
    """Discover project documents under a replay root without following external links."""
    if path.is_file():
        yield path, source_stamp(path), _read_project(path)
        return
    if not path.is_dir():
        raise ValueError(f"invalid_source: {path}")

    def fail(error):
        raise error

    located = False
    visited = set()
    for directory, folders, files in os.walk(path, onerror=fail):
        base = Path(directory).resolve()
        if base in visited or not base.is_relative_to(path):
            folders.clear()
            continue
        visited.add(base)
        folders[:] = sorted(d for d in folders if (base / d).resolve().is_relative_to(path))
        for name in sorted(files):
            entry = (base / name).resolve()
            if not entry.is_relative_to(path) or entry in visited or not entry.is_file():
                continue
            visited.add(entry)
            stamp = source_stamp(entry)
            with entry.open("rb") as stream:
                lead = stream.read(1024).replace(b"\0", b"").lstrip(b"\xef\xbb\xbf\xfe\xff \t\r\n")
            if not lead.startswith(b"<") and entry.suffix.casefold() not in _EXTENSIONS:
                continue
            try:
                root = _read_project(entry)
            except ValueError as exc:
                if not str(exc).startswith("unsupported_xml:"):
                    raise
                diagnostics.append({"code": "unsupported_xml", "file": str(entry), "detail": str(exc)})
                continue
            located = True
            yield entry, stamp, root
    if not located:
        raise ValueError("invalid_source: no PLCopen or Symbol Configuration documents")


def _symbol_children(node):
    for child in node:
        tag = _local(child.tag)
        if tag in _NODES:
            yield child
        elif tag in {"nodelist", "symbols", "symbollist", "devices", "applications", "pous", "variables"}:
            yield from _symbol_children(child)


def _role(node):
    role = _get(node, "poutype", "nodetype", "kind", "class", "role", "typeclass")
    if not role and _local(node.tag) in {"node", "symbol"}:
        role = _get(node, "type")
    return re.sub(r"[\s_-]", "", (role or _local(node.tag)).casefold())


def _application(node):
    kind = _local(node.tag)
    if kind == "application" or (kind in {"node", "symbol"} and _role(node) == "application"):
        return _get(node, "name", "iecname", "appname", "applicationname")
    return ""


def _reference(node):
    """Preserve inline type definitions and resolve exported type IDs before display names."""
    spec = _child(node, "type", "typeref", "derived")
    if spec is not None:
        return spec
    return _get(node, "typeid", "typeref", "type", "typename", "datatype", "iectype")


def _type_name(ref):
    if isinstance(ref, str):
        return ref
    return _get(ref, "typeid", "refid", "ref", "name", "type", "typename", "iecname") or (ref.text or "").strip()


def _scoped_nodes(root, *, skip_pou=False):
    stack = [(root, "")]
    while stack:
        node, app = stack.pop()
        app = _application(node) or app
        yield node, app
        if not skip_pou or _local(node.tag) != "pou":
            stack.extend((child, app) for child in reversed(node))


def _qualified(app, name):
    return f"{app}.{name}" if app and not name.casefold().startswith(app.casefold() + ".") else name


def _header_value(root, *names):
    header = _child(root, "header", "fileheader")
    value = _get(root, *names)
    if value or header is None:
        return value
    for node in header.iter():
        if value := _get(node, *names):
            return value
        if _local(node.tag) + "name" in names and (value := _get(node, "name")):
            return value
    return ""


def _device_layer(node, application, controller):
    role = _role(node)
    if role in {"device", "cpu", "controller", "target", "plc"}:
        return True
    name = _get(node, "name", "iecname").casefold()
    if role in _GROUP_ROLES | _PROGRAM_ROLES or _application(node) or name == application or (controller and name != controller):
        return False
    # Symbol Configuration exports can omit roles on every node. A separate
    # device layer must contain application scopes, not just multiple GVLs.
    children = list(_symbol_children(node))
    if not children:
        return False
    if any(_role(child) == "application" or
           application and _get(child, "name").casefold() == application for child in children):
        return True
    if application:
        return False
    for child in children:
        groups = list(_symbol_children(child))
        if not groups or _role(child) in _GROUP_ROLES | _PROGRAM_ROLES or _type_name(_reference(child)) or any(
                _type_name(_reference(group)) or next(_symbol_children(group), None) is None for group in groups):
            return False
    return True


def _controllers(root: ET.Element) -> dict[str, ET.Element]:
    """TC6 resources own their GVLs. A configuration is a target only without resources."""
    targets = []
    fields = ("devicename", "controllername", "cpuname", "targetname", "cpu", "controller", "device")
    controller = _header_value(root, *fields)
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
        application = _header_value(root, "appname", "applicationname").casefold()
        nodes = list(_symbol_children(root))
        if nodes and all(_device_layer(node, application, controller.casefold()) for node in nodes):
            targets.extend((_get(node, "name", "iecname"), "", node) for node in nodes)
    if not targets:
        header = _child(root, "header", "fileheader")
        name = controller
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


def _program_instances(root, diagnostics=None):
    """Map a TC6 declaration to its task/resource instances, preferring local declarations."""
    programs, references = {}, []
    for node, app in _scoped_nodes(root, skip_pou=True):
        kind = _local(node.tag)
        if kind == "pou" and _get(node, "poutype").casefold() == "program":
            key = (app.casefold(), _get(node, "name").casefold())
            programs.setdefault(key, []).append(node)
        elif kind == "pouinstance":
            references.append((node, app, _get(node, "typename")))
    instances = {}
    owners, conflicts = {}, set()
    # Discovery runs before pruning. Only diagnose the selected controller:
    # the other resources may legitimately declare their own same-named POUs.
    if diagnostics is not None:
        for (app, name), declarations in programs.items():
            if len(declarations) > 1:
                diagnostics.append(dict(code="ambiguous_program", application=app, type=name))
                instances.update((decl, []) for decl in declarations)
    for node, app, name in references:
        declarations = programs.get((app.casefold(), name.casefold())) or programs.get(("", name.casefold()), [])
        if diagnostics is not None and (not name or not declarations):
            diagnostics.append(dict(code="missing_program", application=app, type=name, instance=_get(node, "name")))
            continue
        for declaration in declarations:
            instance = _get(node, "name") or _get(declaration, "name")
            if diagnostics is not None:
                if len(declarations) != 1:
                    continue
                interfaces = list(_children(declaration, "interface"))
                if len(interfaces) != 1:
                    code = "ambiguous_program_interface" if interfaces else "missing_program_interface"
                    diagnostics.append(dict(code=code, type=name, instance=instance))
                    instances[declaration] = []
                    continue
                key = app.casefold(), instance.casefold()
                if owners.setdefault(key, declaration) is not declaration:
                    diagnostics.append(dict(code="ambiguous_instance", application=app, instance=instance))
                    conflicts.add(key)
            instances.setdefault(declaration, []).append((node, app, instance))
    if conflicts:
        for declaration, uses in instances.items():
            instances[declaration] = [use for use in uses if (use[1].casefold(), use[2].casefold()) not in conflicts]
    return instances


def _select_controller(root: ET.Element, targets: dict[str, ET.Element], resolved: str):
    if len(targets) <= 1:
        return
    selected = next(node for name, node in targets.items() if name.casefold() == resolved.casefold())
    excluded = set(targets.values()) - {selected}
    instances = _program_instances(root) if _local(root.tag) == "project" else {}
    # Prune only this in-memory tree, keeping common type declarations.
    for parent in root.iter():
        if len(parent):
            parent[:] = [child for child in parent if child not in excluded and (
                _local(child.tag) != "configuration" or child is selected or selected in child)]
    if instances:
        remaining = set(root.iter())
        other_programs = {program for program, uses in instances.items()
                          if all(node not in remaining for node, _, _ in uses)}
        for parent in root.iter():
            for program in list(_children(parent, "pou")):
                if program in other_programs:
                    parent.remove(program)


def _inspect_document(root: ET.Element, plc_filter: dict):
    targets = _controllers(root)
    header = _child(root, "fileheader", "header")
    product = _get(header, "productname", "companyname", "vendor") if header is not None else ""
    tc6 = _local(root.tag) == "project"
    vendor = product or ("PLCopen TC6" if tc6 else "CODESYS")
    parents = {child: config for config in root.iter() if _local(config.tag) == "configuration"
               for child in _children(config, "resource")}
    scopes = {node: set() for node in set(targets.values()) | set(parents.values()) | {None}}
    types = {node: set() for node in scopes}
    programs = _program_instances(root) if tc6 else {}
    uses = {node: _qualified(app, name) for refs in programs.values() for node, app, name in refs}
    depth = _limit(plc_filter.get("max_depth", 32), "max_depth")
    if not tc6:
        for ctx, _, top, _ in _symbol_rows(root, depth, inspect=True):
            scopes.get(top, scopes.get(root)).add(_qualified(ctx.application, ctx.container))
    # A resource inherits its own configuration's declarations and project globals.
    stack = [(root, None, "")]
    while stack:
        node, scope, app = stack.pop()
        app = _application(node) or app
        if node in scopes:
            scope = node
        kind = _local(node.tag)
        if kind in _STRUCT_TYPES | {"datatype", "typeenum"}:
            types[scope].add(_qualified(app, _get(node, "name", "iecname", "id")))
        elif tc6 and kind in ("globalvars", "accessvars"):
            scopes[scope].add(_qualified(app, _group_name(node)))
        elif node in uses:
            scopes[scope].add(uses[node])
        elif tc6 and kind == "pou" and node not in programs and _get(node, "poutype").casefold() == "program":
            scopes[scope].add(_qualified(app, _get(node, "name")))
        if kind != "pou":
            stack.extend((child, scope, app) for child in node)
    for name, node in targets.items():
        config = parents.get(node, node)
        groups = scopes[None] | scopes[node] | scopes[config]
        yield name, vendor, groups, types[None] | types[node] | types[config]


def inspect_codesys_cpus(project: Path, *, plc_filter: dict) -> list[dict]:
    """Inspect declarations without expanding arrays, FBs or user-defined types."""
    path = _source_path(project)
    targets = {}
    sources = []
    for source, stamp, root in _documents(path, []):
        sources.append(source)
        for name, vendor, groups, types in _inspect_document(root, plc_filter):
            record = targets.setdefault(name.casefold(), (name, vendor, set(), set()))
            record[2].update(groups)
            record[3].update(types)
        if source_stamp(source) != stamp:
            raise ValueError("source_changed: XML changed during scan")
    # Anonymous fragments (types and common declarations) are inherited by
    # each named controller, just as they are during collection.
    if "" in targets and len(targets) > 1:
        _, _, common, shared_types = targets.pop("")
        for _, _, groups, types in targets.values():
            groups.update(common)
            types.update(shared_types)
    fallback = sources[0].stem if len(sources) == 1 else path.stem
    cpus = []
    for name, vendor, groups, types in targets.values():
        if not groups and not name:
            continue
        summary = f"{vendor} · {len(groups)} 个变量组 · {len(types)} 个 UDT"
        if groups:
            summary += "（" + "、".join(sorted(groups)[:6]) + ("…" if len(groups) > 6 else "") + "）"
        cpus.append(dict(name=name or fallback, db_count=0, tag_table_count=len(groups),
                         udt_count=len(types), summary=summary))
    if not cpus:
        raise ValueError("missing_declarations: no readable variable declarations")
    return cpus


def _group_name(node):
    return _get(node, "name") or ("AccessVars" if _local(node.tag) == "accessvars" else "GVL")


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
    for segment in name.split("."):
        match = re.fullmatch(r"([^\[\]]*)((?:\[\s*-?\d+(?:\s*,\s*-?\d+)*\s*\])*)", segment)
        if not segment or not match:
            raise ValueError(f"invalid_symbol: {name!r}")
        if match[1]:
            parts.append(match[1])
        for group in re.findall(r"\[([^\]]+)\]", match[2]):
            parts.append([int(i) for i in group.split(",")])
    return tuple(parts)


def _limit(value: int, name: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name}: expected a positive integer")
    return value


class _UnresolvedBound(ValueError):
    """An open array or an IEC expression with no statically known value."""


# IEC integer literals and constant expressions only. No calls or Python evaluation.
_BOUND_TOKEN = re.compile(
    r"(?:U?[SLD]?INT#)?(?:(?:2|8|16)#[0-9a-f_]+|[0-9][0-9_]*)|"
    r"[\w.]+|[-+*/()]", re.I)
_PRECEDENCE = {"+": 1, "-": 1, "*": 2, "/": 2, "div": 2, "mod": 2}


class _Constants:
    def __init__(self):
        self.values = {}

    def register(self, root):
        stack = [(root, "", "", False)]
        while stack:
            node, app, scope, inherited = stack.pop()
            app = _application(node) or app
            tag = _local(node.tag)
            name = _get(node, "name", "iecname")
            if tag in {"globalvars", "pou", "datatype", "typeenum"}:
                scope = name
            constant = tag == "constant" or _get(node, "constant", "isconstant").casefold() in {"1", "yes", "true"}
            if name and (constant or inherited or tag in {"enumvalue", "enumelement"}):
                value = _get(node, "value", "initialvalue", "defaultvalue")
                if not value:
                    initial = _child(node, "initialvalue", "defaultvalue")
                    if initial is not None:
                        value = next((_get(e, "value") for e in initial.iter() if _get(e, "value")), "")
                if value:
                    self.define(_qualified(app, name), value)
                    if scope:
                        self.define(_qualified(app, f"{scope}.{name}"), value)
            stack.extend((child, app, scope, constant or tag in {"constants", "values"}) for child in node)

    def define(self, name, value):
        key = name.casefold()
        if self.values.setdefault(key, value) != value:
            self.values[key] = None  # Unqualified use is ambiguous; a qualified key can still resolve.

    def integer(self, text, scope="", active=()):
        source = text.strip().casefold()
        if re.fullmatch(r"[+-]?\d+", source):
            return int(source)
        tokens = _BOUND_TOKEN.findall(source)
        if "".join(tokens) != re.sub(r"\s+", "", source):
            raise _UnresolvedBound(text)
        stream = iter(tokens)
        token = next(stream, "")

        def expression(minimum=0):
            nonlocal token
            first, token = token, next(stream, "")
            if first in ("+", "-"):
                value = (1 if first == "+" else -1) * expression(3)
            elif first == "(":
                value = expression()
                if token != ")":
                    raise _UnresolvedBound(text)
                token = next(stream, "")
            elif first and (first[0].isdigit() or "#" in first):
                literal = first.split("#", 1)[1] if first[0].isalpha() else first
                base, mark, number = literal.rpartition("#")
                try:
                    value = int(number.replace("_", ""), int(base) if mark else 10)
                except ValueError as exc:
                    raise _UnresolvedBound(first) from exc
            else:
                prefix = scope.casefold()
                while prefix and f"{prefix}.{first}" not in self.values:
                    prefix = prefix.rpartition(".")[0]
                key = f"{prefix}.{first}" if prefix else first
                if not self.values.get(key) or key in active:
                    raise _UnresolvedBound(first)
                value = self.integer(self.values[key], key.rpartition(".")[0] or scope, (*active, key))
            while token in _PRECEDENCE and _PRECEDENCE[token] >= minimum:
                op, token = token, next(stream, "")
                right = expression(_PRECEDENCE[op] + 1)
                if op == "+":
                    value += right
                elif op == "-":
                    value -= right
                elif op == "*":
                    value *= right
                elif right:
                    quotient = abs(value) // abs(right) * (-1 if value * right < 0 else 1)
                    value = value - quotient * right if op == "mod" else quotient
                else:
                    raise _UnresolvedBound(text)
            return value

        result = expression()
        if token:
            raise _UnresolvedBound(text)
        return result


def _bounds(node: ET.Element | None, text: str, constants: _Constants, scope: str) -> list[dict]:
    pairs = []
    if node is not None:
        parents = [node, *_children(node, "dimensions", "arraydims", "arraydimensions")]
        dimensions = [d for parent in parents for d in _children(parent, "dimension", "arraydim", "arraydimension", "dim")]
        if not dimensions and _get(node, "upperbound", "lowerbound", "elementcount", "numelements"):
            dimensions.append(node)
        for dim in dimensions:
            lo = _get(dim, "lower", "lowerbound", "lowbound", "minrange", "minindex", "min")
            hi = _get(dim, "upper", "upperbound", "highbound", "maxrange", "maxindex", "max")
            count = _get(dim, "count", "elements", "elementcount", "numelements", "length")
            if not hi and count:
                lo = lo or "0"
                hi = f"({lo}) + ({count}) - 1"
            pairs.append((lo, hi))
    if not pairs:
        pairs = [tuple(s.strip().split("..")) for s in text.split(",")]
    result = []
    for pair in pairs:
        if len(pair) != 2:
            raise _UnresolvedBound(text)
        lower, upper = (constants.integer(value, scope) for value in pair)
        if upper < lower:
            raise ValueError(f"invalid_array: {lower}..{upper}")
        result.append({"lower": lower, "upper": upper})
    return result


def _indices(dims):
    """Iterate row-major indices without materializing one tuple per dimension."""
    index = [d["lower"] for d in dims]
    while True:
        yield index.copy()
        for axis in reversed(range(len(index))):
            if index[axis] < dims[axis]["upper"]:
                index[axis] += 1
                break
            index[axis] = dims[axis]["lower"]
        else:
            return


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
    comments_by_locale: dict | None = None
    language_priority: tuple | list | str | None = None
    language: str = ""
    application: str = ""
    issues: tuple = ()
    address: str = ""
    base_only: bool = False

    def child(self, node: ET.Element, name: str = "") -> _Context:
        # Nested permissions can restrict but cannot grant rights denied by an ancestor.
        rights = self.rights
        issues = self.issues
        attrs = _attributes(node)
        for value in (_get(node, "access"), _get(node, "accessrights"), _get(node, "accesslevel"),
                      _get(node, "accessmode", "access_mode", "direction"),
                      attrs.get("symbol"), attrs.get("access")):
            if value:
                try:
                    rights &= _RIGHTS[access_mode(value)]
                except ValueError:
                    issues += ("unknown_access",)
                    rights &= 1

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
        comment, locales = plcopen_comments(node, self.language_priority, inherited_language=self.language)
        return replace(self, parts=self.parts + (_parts(name) if name else ()),
                       language=xml_language(node) or self.language,
                       rights=rights, visible=self.visible and visible,
                       comment=self.comment if comment is None else comment,
                       comments_by_locale=self.comments_by_locale if comment is None else locales,
                       issues=issues,
                       comment_available=self.comment_available or comment is not None,
                       address=address or self.address, base_only=False if address else self.base_only)


def _symbol_rows(root, max_depth, context=None, *, inspect=False):
    """Use declared roles, typed ancestors and XML grouping, never a POU's spelling."""
    app = _header_value(root, "appname", "applicationname").casefold()
    program_types = {(_scope.casefold(), value.casefold()) for n, _scope in _scoped_nodes(root)
                     if _local(n.tag) in _STRUCT_TYPES and _role(n) in _PROGRAM_ROLES
                     for key in ("name", "id", "iecname") if (value := _get(n, key))}
    initial = replace(context or _Context(), language=xml_language(root))
    stack = [(n, initial, n, 0, False) for n in reversed(list(_symbol_children(root)))]
    while stack:
        node, parent, top, depth, fixed = stack.pop()
        if depth > max_depth:
            raise ValueError(f"max_depth: {max_depth}")
        name = _get(node, "name", "iecname")
        if not name:
            raise ValueError("invalid_symbol: node name missing")
        ctx = parent if inspect else parent.child(node, name)
        children = list(_symbol_children(node))
        role = _role(node)
        scope = _application(node) or (name if name.casefold() == app and not fixed else "")
        if scope:
            ctx = replace(ctx, application=scope, container="")
            fixed = False
        ref = _reference(node)
        type_key = _type_name(ref).casefold()
        typed = isinstance(ref, ET.Element) or bool(type_key)
        if (ctx.application.casefold(), type_key) in program_types or ("", type_key) in program_types:
            role = "program"
        program = _get(node, "pouname", "programname", "pou", "program")
        group = _get(node, "gvl", "gvlname", "group", "container", "containername")
        if program or group:
            ctx = replace(ctx, container=program or group, kind="program" if program else "gvl")
            fixed = True
        elif role in _PROGRAM_ROLES | _GROUP_ROLES:
            kind = "gvl" if role in _GROUP_ROLES else "program"
            ctx = replace(ctx, container=name.rsplit(".", 1)[-1], kind=kind)
            fixed = True
        elif not fixed:
            if role in {"controller", "device", "application", "cpu", "target"} or scope:
                ctx = replace(ctx, container="")
            elif children and not typed:
                ctx = replace(ctx, container=name.rsplit(".", 1)[-1])
                fixed = bool(ctx.application)
            else:
                # Flat exports encode the declaration and instance path in one
                # field. An index introduces a member path, not another scope.
                prefix = name.partition("[")[0].rpartition(".")[0]
                if prefix and not ctx.container:
                    segments = prefix.split(".")
                    for candidate, following in zip(segments, segments[1:]):
                        if candidate.casefold() == (ctx.application.casefold() or app):
                            ctx = replace(ctx, container=following)
                            break
                    else:
                        ctx = replace(ctx, container=segments[0] if ctx.application else segments[-1])
                fixed = True
        if children:
            # Partial selections override whole UDT declarations.
            if typed:
                ctx = replace(ctx, base_only=bool(ctx.address))
            stack.extend((child, ctx, top, depth + 1, fixed) for child in reversed(children))
        else:
            yield ctx, ref, top, depth


class _Reader:
    def __init__(self, filters: dict, receipt: dict, depth: int, limit: int, retain_filtered=False):
        self.retain_filtered = retain_filtered
        self.filters = filters
        self.eligible_only = filters.get("eligible_only", filters.get("only_eligible", False))
        if not isinstance(self.eligible_only, bool):
            raise ValueError("invalid_filter: eligible_only must be boolean")
        self.receipt = receipt
        self.depth = _limit(filters.get("max_depth", depth), "max_depth")
        self.limit = _limit(filters.get("max_elements", limit), "max_elements")
        self.context = _Context(language_priority=comment_languages(filters))
        self.constants = _Constants()
        self.types: dict[tuple[str, str], ET.Element | None] = {}
        self.aliases: dict[tuple[str, str], ET.Element | None] = {}
        self.tags: list[CanonicalTagIR] = []
        self.seen: set[str] = set()
        self.orders = Counter()
        self.visits = 0
        self.text_budget = filters.get("max_text_chars")
        if self.text_budget is not None:
            _limit(self.text_budget, "max_text_chars")

    def _register(self, app: str, name: str, node: ET.Element, *, alias=False):
        """Only an ambiguous reference is affected by conflicting IEC display names."""
        if not name:
            return
        key = (app.casefold(), name.casefold())
        entries = self.aliases if alias else self.types
        existing = entries.setdefault(key, node)
        if existing is node or existing is None:
            return
        # Type IDs may differ for otherwise identical definitions. Compare
        # nested fields too, so a conflicting layout is never guessed.
        def signature(item):
            return [(_local(n.tag), {k: v for k, v in n.attrib.items()
                                     if n is not item or _local(k) not in {"name", "id", "typeid"}},
                     (n.text or "").strip(), len(n))
                    for n in item.iter()]

        if signature(existing) != signature(node):
            entries[key] = None
            self.receipt["diagnostics"].append({"code": "ambiguous_type", "type": name})

    def declarations(self, root: ET.Element):
        self.constants.register(root)
        for node, app in _scoped_nodes(root):
            kind = _local(node.tag)
            if kind in _TYPE_DEFS:
                primary, iec = _get(node, "name", "id", "typeid"), _get(node, "iecname")
                self._register(app, primary or iec, node)
                self._register(app, _get(node, "id", "typeid"), node)
                if iec and iec.casefold() != primary.casefold():
                    self._register(app, iec, node, alias=True)
            elif ((kind == "datatype" and _child(node, "basetype") is not None) or
                  (kind == "pou" and _get(node, "poutype").casefold() == "functionblock")):
                self._register(app, _get(node, "name"), node)

    def plcopen(self, root: ET.Element):
        # A declaration can have multiple task instances. Keep each real instance
        # path once even when exported both under a task and under its resource.
        programs, globals_ = [], []
        instances = _program_instances(root, self.receipt["diagnostics"])
        contexts = {"": replace(self.context, language=xml_language(root))}
        for node, app in _scoped_nodes(root, skip_pou=True):
            kind = _local(node.tag)
            if app and _application(node):
                contexts[app] = replace(contexts[""].child(node, app), application=app)
            if kind == "pou" and _get(node, "poutype").casefold() == "program":
                programs.append((node, app))
            elif kind in {"globalvars", "accessvars"}:
                globals_.append((node, app))
        for group, app in globals_:
            name = _group_name(group)
            ctx = replace(contexts[app], container=name).child(group, name)
            for var in _children(group, "variable", "accessvariable", "accessvar"):
                self._var(var, ctx, (), 0)
        for program, app in programs:
            name = _get(program, "name")
            if not name:
                raise ValueError("invalid_symbol: program name missing")
            seen = set()
            for _, scope, instance in instances.get(program, [(program, app, name)]):
                key = (scope.casefold(), instance.casefold())
                if key in seen:
                    continue
                seen.add(key)
                parent = replace(contexts[scope], container=instance, kind="program")
                self._program(program, parent.child(program, instance), (), 0)

    def _program(self, node, ctx, active, depth):
        interface = _child(node, "interface")
        if interface is None:
            return
        for section in _children(interface, *_PROGRAM_VARS):
            parent = ctx.child(section)
            for var in _children(section, "variable", "accessvariable", "accessvar"):
                self._var(var, parent, active, depth)

    def symbols(self, root: ET.Element):
        for ctx, ref, _, depth in _symbol_rows(root, self.depth, self.context):
            self._expand(ref, ctx, (), depth)

    def _var(self, node: ET.Element, parent: _Context, active: tuple, depth: int):
        name = _get(node, "iecname", "name")
        if not name:
            raise ValueError("invalid_symbol: unnamed variable")
        child = parent.child(node, name)
        self._expand(_reference(node), child, active, depth)

    def _check_depth(self, depth: int):
        if depth > self.depth:
            raise ValueError(f"max_depth: {self.depth}")

    def _expand(self, spec, ctx: _Context, active: tuple, depth: int):
        self._check_depth(depth)
        # Also bound visits to empty structs and FBs that produce no leaves.
        self.visits += 1
        if self.visits > (self.depth + 1) * (self.limit + 1):
            raise ValueError("max_elements: expansion work limit exceeded")
        # Unwrap PLCopen's structural wrappers without treating them as a level of nesting.
        while isinstance(spec, ET.Element) and _local(spec.tag) in {
                "type", "basetype", "datatype", "elementtype", "underlyingtype"}:
            if not len(spec):
                spec = _type_name(spec)
                break
            spec = _child(spec, "basetype") if _local(spec.tag) == "datatype" else spec[0]
            if spec is None:
                raise ValueError("invalid_type: missing base type")
        if isinstance(spec, ET.Element) and _local(spec.tag) in {"derived", "typeref", "typereference"}:
            spec = _type_name(spec)
        if isinstance(spec, str):
            key = spec.strip().casefold()
            if key in active:
                raise ValueError(f"cyclic_type: {' -> '.join((*active, key))}")
            # A local type shadows a shared declaration only inside its application.
            for scope in (ctx.application.casefold(), "") if ctx.application else ("",):
                scoped = (scope, key)
                if scoped in self.types:
                    declaration = self.types[scoped]
                elif scoped in self.aliases and type_info(spec)[0] == "Unknown":
                    declaration = self.aliases[scoped]
                else:
                    continue
                if declaration is None:
                    self._emit(spec, ctx, "ambiguous_type")
                else:
                    self._expand(declaration, ctx, (*active, key), depth + 1)
                return
            if re.match(r"ARRAY\s*\[", spec, re.I):
                self._array(None, spec, ctx, active, depth)
                return
            self._emit(spec, ctx)
            return

        kind = _local(spec.tag)
        if kind in _STRUCT_TYPES | {"struct", "union", "structure"}:
            nested = replace(ctx, base_only=bool(ctx.address))
            member_tags = {"variable", "userdefelement", "member", "unionelement", "unionmember",
                           "typemember", "structmember", "structelement", "field"}
            members = []
            for field in spec:
                if _local(field.tag) in member_tags:
                    members.append(field)
                elif _local(field.tag) in {"members", "userdefelements", "unionelements", "variables",
                                            "fields", "structelements", "structmembers"}:
                    members.extend(_children(field, *member_tags))
            if not members:
                self._emit(_typename(spec), ctx, "empty_aggregate")
            for var in members:
                self._var(var, nested, active, depth + 1)
        elif kind == "pou":
            self._program(spec, replace(ctx, base_only=bool(ctx.address)), active, depth + 1)
        elif kind in {"array", "typearray"}:
            self._array(spec, _get(spec, "iecname"), ctx, active, depth)
        elif kind in {"enum", "typeenum", "typealias"} or kind.startswith(("subrange", "typesubrange")):
            base = _child(spec, "basetype", "underlyingtype", "type")
            if base is None:
                base = _get(spec, "basetypeid", "basetype", "underlyingtype", "type", "base", "typename")
                if not base and kind in {"enum", "typeenum"}:
                    base = {"1": "SINT", "4": "DINT", "8": "LINT"}.get(_get(spec, "size"), "INT")
                if not base:
                    self._emit(_typename(spec), ctx, "missing_base_type")
                    return
            self._expand(base, ctx, active, depth + 1)
        else:
            label = _typename(spec)
            if kind in {"typesimple", "typestring"} and not _get(spec, "iecname"):
                label = _get(spec, "typeclass", "basetype", "type") or label.removeprefix("T_")
                if kind == "typestring" and label.upper() not in {"STRING", "WSTRING"}:
                    wide = _get(spec, "wide", "iswide", "unicode").casefold() in {"1", "yes", "true"}
                    label = "WSTRING" if wide else "STRING"
            length = _get(spec, "length", "strlength", "stringlength")
            if length and label.upper() in {"STRING", "WSTRING"}:
                label = f"{label}[{length}]"
            self._emit(label, ctx)

    def _array(self, node, text, ctx, active, depth):
        match = re.fullmatch(r"ARRAY\s*\[(.+?)\]\s*OF\s+(.+)", text, re.I)
        try:
            dims = _bounds(node, match[1] if match else "", self.constants, _qualified(ctx.application, ctx.container))
        except _UnresolvedBound:
            # Keep the declaration visible for review, without inventing indices.
            self._emit(text or "ARRAY", ctx, "open_array" if "*" in text else "unresolved_bounds")
            return
        item = None
        if node is not None:
            item = _child(node, "basetype", "elementtype")
            if item is None:
                item = _get(node, "basetypeid", "elementtypeid", "basetype", "elementtype", "type")
        if item is None or isinstance(item, str) and not item:
            if not match:
                raise ValueError("invalid_array: no element type")
            item = match[2].strip()
        size = 1
        for dim in dims:
            size *= dim["upper"] - dim["lower"] + 1
            if size > self.limit - len(self.seen):
                raise ValueError(f"max_elements: {self.limit}")
        for indexes in _indices(dims):
            child = replace(ctx, parts=(*ctx.parts, indexes), dimensions=(*ctx.dimensions, *dims),
                            base_only=bool(ctx.address))
            self._expand(item, child, active, depth + 1)

    def _emit(self, label: str, ctx: _Context, *problems: str):
        path = _path(ctx.parts)
        # One large inherited comment or prefix can be replicated across every array item.
        if self.text_budget is not None:
            self.text_budget -= len(path) + len(ctx.comment) + len(label) + len(ctx.address)
            if self.text_budget < 0:
                raise ValueError("max_elements: expanded symbol text exceeds limit")
        if path.casefold() in self.seen:
            raise ValueError(f"duplicate_symbol: {path}")
        if len(self.seen) >= self.limit:
            raise ValueError(f"max_elements: {self.limit}")
        self.seen.add(path.casefold())
        group = _qualified(ctx.application, ctx.container)
        order = self.orders[group]
        self.orders[group] += 1
        excluded = not matches_filter(self.filters, ctx.container, path, vendor="codesys",
                                      qualified_container=group)
        if excluded and not self.retain_filtered:
            return
        iec = label.strip().upper()
        if self.format == "codesys" and iec.startswith("T_") and type_info(iec[2:])[0] != "Unknown":
            iec = iec[2:]
        canonical, mcgs, length = type_info(iec)
        issues = list(dict.fromkeys((*ctx.issues, *problems)))
        if canonical == "Unknown" and not problems:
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
            comment_available=ctx.comment_available, comments_by_locale=dict(ctx.comments_by_locale or {}),
            source_file=self.source, source_modified_utc=self.modified))


class CodesysPlcopenAdapter(IPlcSourceAdapter):
    platform = "codesys_plcopen"
    capabilities = PlcCapabilities(platform, _EXTENSIONS, ("symbolic", "hybrid"),
                                   "", "PLCopen TC6 / CODESYS Symbol Configuration XML", False)

    def __init__(self, *, max_depth: int = 32, max_elements: int = 100_000, retain_filtered: bool = False):
        self.retain_filtered = retain_filtered
        self.max_depth = _limit(max_depth, "max_depth")
        self.max_elements = _limit(max_elements, "max_elements")
        self.last_receipt: dict = {"ok": False, "complete": False}

    def collect(self, binding: BindingConfig, *, raw_root: str | Path | None = None,
                force_full: bool = False) -> list[CanonicalTagIR]:
        receipt = self.last_receipt = {"ok": False, "complete": False, "platform": self.platform,
                                       "tag_count": 0, "diagnostics": []}
        try:
            path = _source_path(raw_root if raw_root is not None else binding.plc_project_path)
            receipt["source_file"] = str(path)
            reader = _Reader(binding.plc_filter, receipt, self.max_depth, self.max_elements, self.retain_filtered)
            documents = list(_documents(path, receipt["diagnostics"]))
            targets = [_controllers(root) for _, _, root in documents]
            names = [name for controllers in targets for name in controllers]
            fallback = documents[0][0].stem if len(documents) == 1 else path.stem
            receipt["resolved_cpu"] = resolved = choose_cpu(binding.plc_cpu, names, fallback)
            selected = []
            for document, controllers in zip(documents, targets):
                if any(controllers) and resolved.casefold() not in {c.casefold() for c in controllers}:
                    continue
                _, _, root = document
                _select_controller(root, controllers, resolved)
                reader.declarations(root)
                selected.append(document)
            receipt["source_files"] = [str(source) for source, _, _ in selected]
            if len(selected) == 1:
                receipt["source_file"] = str(selected[0][0])
            formats = set()
            for source, stamp, root in selected:
                reader.source, reader.modified = str(source), stamp
                reader.format = "plcopen" if _local(root.tag) == "project" else "codesys"
                formats.add(reader.format)
                if reader.format == "plcopen":
                    reader.plcopen(root)
                else:
                    reader.symbols(root)
            receipt["format"] = next(iter(formats)) if len(formats) == 1 else "mixed"
            if not reader.seen:
                raise ValueError("missing_declarations: no readable variable declarations")
            if any(source_stamp(source) != stamp for source, stamp, _ in selected):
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
        filtered = len(reader.seen) - len(reader.tags) + sum(
            "binding_filter" in tag.exclusion_reasons or (reader.eligible_only and tag.eligibility != "eligible")
            for tag in reader.tags)
        reasons = []
        if filtered:
            reasons.append("binding_filter")
        if not reader.tags:
            reasons.append("empty_source")
        # Only failures which can hide a subtree invalidate inventory coverage.
        unresolved = {"unknown_type", "ambiguous_type", "empty_aggregate", "missing_base_type",
                      "open_array", "unresolved_bounds"}
        if any(d["code"] in unresolved and "path" in d for d in receipt["diagnostics"]):
            reasons.append("unresolved_declaration")
        program_gaps = {"missing_program", "missing_program_interface", "ambiguous_program_interface",
                        "ambiguous_program", "ambiguous_instance"}
        if any(d["code"] in program_gaps for d in receipt["diagnostics"]):
            reasons.append("unresolved_program_instance")
        receipt.update(ok=True, complete=not reasons, incomplete_reasons=reasons,
                       tag_count=len(reader.tags), filtered_count=filtered,
                       support_counts=dict(Counter(tag.eligibility for tag in reader.tags)))
        return reader.tags
