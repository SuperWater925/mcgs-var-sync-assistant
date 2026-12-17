"""Parse native TIA SimaticML exports into a driver-neutral symbolic tag manifest."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
import hashlib
import json
from itertools import product
import math
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET


COLLECTIONS = ("tag_tables", "db", "types", "technology")
DB_KINDS = {"GlobalDB": "global_db", "InstanceDB": "instance_db", "ArrayDB": "array_db"}
FLAGS = ("ExternalAccessible", "ExternalVisible", "ExternalWritable")
FLAG_ALIASES = {key.casefold(): key for key in FLAGS} | {
    "hmiaccessible": FLAGS[0], "hmivisible": FLAGS[1], "hmiwritable": FLAGS[2],
}
BOOL_TYPE = ("Bool", 1, 1)
PRIMITIVES = {
    "BOOL": BOOL_TYPE, "BIT": ("Bit", 1, 1),
    "BYTE": ("Byte", 1, 2), "SINT": ("SInt", 1, 2), "USINT": ("USInt", 1, 2),
    "WORD": ("Word", 2, 2), "INT": ("Int", 2, 2), "UINT": ("UInt", 2, 2),
    "DWORD": ("DWord", 4, 2), "DINT": ("DInt", 4, 2), "UDINT": ("UDInt", 4, 2),
    "LWORD": ("LWord", 8, 2), "LINT": ("LInt", 8, 2), "ULINT": ("ULInt", 8, 2),
    "REAL": ("Real", 4, 2), "LREAL": ("LReal", 8, 2),
    "S5TIME": ("S5Time", 2, 2), "TIME": ("Time", 4, 2), "LTIME": ("LTime", 8, 2),
    "DATE": ("Date", 2, 2), "DT": ("DateAndTime", 8, 2),
    "LDT": ("LDateAndTime", 8, 2), "DTL": ("DTL", 12, 2),
    "TOD": ("TimeOfDay", 4, 2), "LTOD": ("LTimeOfDay", 8, 2),
    "CHAR": ("Char", 1, 3), "WCHAR": ("WChar", 2, 3),
}
IEC_ALIASES = {"DATE_AND_TIME": "DT", "TIME_OF_DAY": "TOD",
               "LDATE_AND_TIME": "LDT", "LTIME_OF_DAY": "LTOD"}
ARRAY = re.compile(r"^ARRAY\s*\[([^\]]*)\]\s+OF\s+(.+)$", re.I | re.S)
STRING = re.compile(r"^(W?STRING)(?:\s*\[\s*(\d+)\s*\])?$", re.I)
MAX_ARRAY_ELEMENTS = 200_000
MAX_SYMBOLS = 200_000
MAX_DEPTH = 64


def local(node):
    return node.tag.rsplit("}", 1)[-1]


def direct(node, name):
    return next((child for child in node if local(child) == name), None) if node is not None else None


def text(node):
    return (node.text or "").strip() if node is not None else ""


def scalar(node, key):
    if node is None:
        return None
    attributes = direct(node, "AttributeList")
    value = node.get(key) or text(direct(attributes, key)) or text(direct(node, key))
    return value or None


def properties(node):
    attributes = direct(node, "AttributeList")
    result = {}
    if attributes is not None:
        for child in attributes:
            if not len(child):
                result[child.get("Name", local(child))] = text(child)
    return result


def comments(node):
    result = {}
    for child in node:
        if local(child) == "Comment":
            for item in child:
                if local(item) == "MultiLanguageText":
                    result[item.get("Lang", "")] = text(item)
        elif local(child) == "ObjectList":
            for collection in child:
                if collection.get("CompositionName") != "Comment":
                    continue
                for item in collection.iter():
                    if local(item) == "MultilingualTextItem":
                        result[scalar(item, "Culture") or ""] = scalar(item, "Text") or ""
    return result


def flag_values(candidates):
    result = {}
    pairs = candidates.items() if isinstance(candidates, dict) else candidates
    for name, value in pairs:
        flag = FLAG_ALIASES.get(name.casefold())
        value = str(value).strip().lower()
        if flag is not None:
            parsed = {"true": True, "1": True, "false": False, "0": False}.get(value)
            previous = result.get(flag, True)
            result[flag] = False if False in (previous, parsed) else None if previous is None else parsed
    return result


def declared_flags(node):
    # Preserve all occurrences. A dict merge would overwrite an explicit
    # denial when a later BooleanAttribute repeats the same field.
    evidence = list(node.attrib.items())
    for group in node:
        if local(group) == "AttributeList":
            evidence.extend((child.get("Name", local(child)), text(child))
                            for child in group if not len(child))
    return flag_values(evidence)


def flag_path(chain, declared, path, *, overlay=False):
    # A declaration must establish each permission. Sparse index/instance
    # overrides add evidence only for the fields they actually specify.
    return {flag: chain[flag] if overlay and flag not in declared
            else chain[flag] + [(path, declared.get(flag))] for flag in FLAGS}


def effective_flags(chain):
    values = {}
    for flag, sources in chain.items():
        observed = [value for _, value in sources]
        if False in observed:
            values[flag] = False
        else:
            values[flag] = True if observed and all(value is True for value in observed) else None
    return values


def symbol_name(parts):
    return ".".join(part if isinstance(part, str) else f"[{','.join(map(str, part))}]"
                    for part in parts).replace(".[", "[")


def quoted_name(parts):
    result = ""
    for part in parts:
        if isinstance(part, tuple):
            result += f"[{','.join(map(str, part))}]"
        else:
            result += ("." if result else "") + '"' + part.replace('"', '""') + '"'
    return result


def integer(value):
    if value is None:
        return None
    value = value.strip().replace("_", "")
    value = re.sub(r"^(SINT|USINT|INT|UINT|DINT|UDINT|LINT|ULINT|BYTE|WORD|DWORD|LWORD)#",
                   "", value, flags=re.I)
    if re.fullmatch(r"[+-]?\d+", value):
        return int(value, 10)
    match = re.fullmatch(r"([+-]?)(2|8|16)#([0-9A-Fa-f]+)", value)
    if match:
        try:
            return (-1 if match[1] == "-" else 1) * int(match[3], int(match[2]))
        except ValueError:
            return None
    return None


def offset_metadata(node):
    address = direct(node, "Address")
    carrier = address if address is not None else node
    absolute = integer(scalar(carrier, "AbsoluteBitOffset"))
    byte = integer(scalar(carrier, "ByteOffset"))
    bit = integer(scalar(carrier, "BitOffset"))
    if bit is None and carrier is node:
        bit = integer(properties(node).get("Offset"))
    if absolute is not None:
        return absolute
    if byte is not None:
        return byte * 8 + (bit or 0)
    return bit


def nested_members(node):
    interface = direct(direct(node, "AttributeList"), "Interface")
    source = interface if interface is not None else node
    result = [(None, child) for child in source if local(child) == "Member"]
    sections = direct(source, "Sections")
    section_source = sections if sections is not None else source
    result.extend((part.get("Name"), member)
                  for part in section_source if local(part) == "Section"
                  for member in part if local(member) == "Member")
    return result


@dataclass
class Member:
    name: str
    datatype: str | None
    section: str | None
    source: str
    flags: dict
    comments: dict
    attributes: dict
    bit_offset: int | None
    children: list
    subelements: dict
    inherited_permissions: tuple = ()

    def declaration(self):
        return {
            "name": self.name, "datatype": self.datatype, "section": self.section,
            "source": self.source, "external_flags": self.flags, "comments": self.comments,
            "attributes": self.attributes, "bit_offset": self.bit_offset,
            "children": [member.declaration() for member in self.children],
            "subelements": self.subelements,
        }


def read_member(node, section, source):
    attributes = properties(node) | {key: value for key, value in node.attrib.items()
                                    if key not in {"Name", "Datatype", "UId", "ID"}}
    for key in ("StartValue", "DefaultValue", "Remanence"):
        value = scalar(node, key)
        if value is not None:
            attributes[key] = value
    subelements = {}
    for child in node:
        if local(child) == "Subelement" and child.get("Path") is not None:
            path = child.get("Path").strip()
            if re.fullmatch(r"[+-]?\d+(?:\s*,\s*[+-]?\d+)*", path):
                path = ",".join(str(int(index)) for index in path.split(","))
            if path in subelements:
                raise ValueError(f"重复的数组子项路径: {source} {path}")
            subelements[path] = {
                "attributes": properties(child) | {local(attr): text(attr) for attr in child
                                                   if local(attr) in {"StartValue", "DefaultValue"}},
                "comments": comments(child), "external_flags": declared_flags(child),
                "bit_offset": offset_metadata(child),
            }
    return Member(scalar(node, "Name") or "", scalar(node, "Datatype") or scalar(node, "DataTypeName"),
                  section, source, declared_flags(node), comments(node), attributes,
                  offset_metadata(node), [read_member(member, name, source)
                                          for name, member in nested_members(node)], subelements)


def codec(datatype):
    name = datatype.upper().strip() if datatype else ""
    name = IEC_ALIASES.get(name, name)
    if name in PRIMITIVES:
        typeclass, size, kind = PRIMITIVES[name]
        return name, typeclass, size, kind
    match = STRING.fullmatch(name)
    if not match:
        return None
    wide = match[1].startswith("W")
    length = int(match[2]) if match[2] else 254
    size = None if length is None else (4 + 2 * length if wide else 2 + length)
    return name, "WString" if wide else "String", size, 3


def export_kind(node):
    tag = local(node)
    suffix = tag.rsplit(".", 1)[-1]
    if tag == "SW.Tags.PlcTagTable":
        return "plc_tag_table"
    if tag.startswith("SW.Blocks.") and suffix in DB_KINDS:
        return DB_KINDS[suffix]
    if tag.startswith("SW.Types."):
        return "udt"
    if "Technology" in tag or "Technological" in tag:
        return "technology_object"
    if tag.startswith("SW.Blocks."):
        return "code_address_evidence"
    return None


def export_objects(root):
    return list(root) if local(root) == "Document" else [root]


def object_parameters(node):
    parameters = []
    for child in node.iter():
        if "Parameter" not in local(child) or direct(child, "Parameter") is not None:
            continue
        name = scalar(child, "Name")
        value = scalar(child, "Value")
        if name is not None and value is not None:
            parameters.append({"name": name, "value": value, "native_element": local(child)})
    return parameters


def xml_inputs(root):
    """Return only the current export. Collector recovery journals are not source XML."""
    if root.is_file():
        yield root.name, root
        return
    ignored = (".recovered-", ".stage-")

    def fail(error):
        raise error  # An unreadable production subtree invalidates the inventory.

    paths = []
    for parent, dirs, files in os.walk(root, topdown=True, onerror=fail):
        # Prune before descending. Even opening a private preview can fail.
        dirs[:] = [d for d in dirs if not d.casefold().startswith(ignored)
                   and not re.fullmatch(r"\.preview-[0-9a-f]{32}", d)]
        for name in files:
            if name.casefold().endswith(".xml"):
                paths.append(Path(parent) / name)
    for path in sorted(paths):
        relative = path.relative_to(root)
        if not path.resolve(strict=True).is_relative_to(root):
            raise ValueError(f"导出文件位于 raw_root 外部: {relative}")
        yield relative.as_posix(), path


def export_index(entries):
    result = {}
    for name, entry in entries.items():
        rel = name.replace("\\", "/")
        if not isinstance(entry, dict) or rel in result or ".." in rel.split("/") or rel.startswith("/") or ":" in rel:
            raise ValueError(f"采集回执中的 XML 路径无效或重复: {rel}")
        unit, folders = entry.get("unit_name"), entry.get("folder_path", [])
        if (unit is not None and (not isinstance(unit, str) or not unit.strip() or "\0" in unit)
                or not isinstance(folders, list)
                or any(not isinstance(p, str) or not p.strip() or "\0" in p for p in folders)):
            raise ValueError(f"采集回执中的软件单元或分组路径无效: {rel}")
        result[rel] = entry
    return result


def collection_for(kind):
    return {"plc_tag_table": "tag_tables", "udt": "types", "technology_object": "technology"}.get(kind, "db")


class Manifest:
    def __init__(self, raw_root, *, index=None, include_branch=None, limits=None):
        self.root = Path(raw_root).resolve()
        self.index = index or {}
        # An old bare digest index can describe only a subset. A collector
        # inventory with named collections attests the entire native export.
        self.indexed_export = index is not None and all(row.get("collection") for row in self.index.values())
        self.include_branch = include_branch
        self.pruned = False
        limits = limits or {}
        self.max_array = int(limits.get("max_elements") or MAX_ARRAY_ELEMENTS)
        self.max_symbols = max(self.max_array, int(limits.get("max_symbols") or MAX_SYMBOLS))
        self.max_depth = int(limits.get("max_depth") or MAX_DEPTH)
        self.files = {key: [] for key in COLLECTIONS}
        self.containers = []
        self.types = []
        self.constants = []
        self.tags = []
        self.issues = []
        self.notes = []
        self.offsets = defaultdict(set)
        self.type_index = defaultdict(list)
        self.constant_index = defaultdict(list)
        self.tag_attributes = {}
        self.tags_with_sidecar = 0
        sidecar = self.root / "tag_attributes.json"
        if sidecar.is_file():
            try:
                if not sidecar.resolve().is_relative_to(self.root):
                    raise ValueError("tag_attributes.json 位于导出目录外部")
                data = json.loads(sidecar.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError("Expected an object keyed by tag table name")
                self.tag_attributes = data
            except (OSError, ValueError) as exc:
                self.gap("tag_attribute_readback_unreadable", sidecar.name, detail=str(exc))

    def gap(self, code, source, symbol=None, detail=None):
        self.issues.append({"code": code, "source": source,
                            "symbol": symbol, "detail": detail})

    def read_offsets(self, node, source):
        for symbol in node.iter():
            if local(symbol) != "Symbol":
                continue
            parts = [item for item in symbol if local(item) == "Component"]
            if not parts or any(any(local(item) in {"Access", "Index", "IndexAccess"}
                                    for item in part) for part in parts):
                continue
            names = tuple(part.get("Name") for part in parts)
            if len(names) < 2 or not all(names):
                continue
            for address in symbol:
                if local(address) != "Address" or address.get("Area") != "DB":
                    continue
                bits = offset_metadata(address)
                number = integer(address.get("BlockNumber"))
                if bits is not None and number is not None:
                    unit = self.index.get(source, {}).get("unit_name")
                    self.offsets[unit, number, names].add((bits, source))

    def read_constant(self, node, container, source):
        name = scalar(node, "Name")
        if not name:
            self.gap("unnamed_constant", source, container)
            return
        value = scalar(node, "Value")
        row = {"name": name, "value": value, "integer_value": integer(value),
               "iec_type": scalar(node, "DataTypeName"), "container": container,
               "native_kind": local(node), "comments": comments(node), "source": source}
        unit = self.index.get(source, {}).get("unit_name")
        if unit:
            row["unit_name"] = unit
        self.constants.append(row)
        self.constant_index[unit, name.casefold()].append(row)

    def read(self):
        inputs = []
        seen = set()
        for source, path in xml_inputs(self.root):
            entry = self.index.get(source)
            try:
                raw = path.read_bytes()
                if entry is not None:
                    if hashlib.sha256(raw).hexdigest() != entry["sha256"].lower():
                        raise ValueError(f"采集回执与 XML 指纹不一致: {source}")
                    seen.add(source)
                root = ET.fromstring(raw)
            except (ET.ParseError, OSError) as exc:
                self.gap("native_xml_unreadable", source, detail=str(exc))
                continue
            objects = [(node, kind) for node in export_objects(root) if (kind := export_kind(node))]
            if not objects:
                if local(root).casefold() not in {"project", "symbolconfiguration"}:
                    self.gap("native_object_unrecognized", source)
                continue
            if self.indexed_export and entry is None:
                raise ValueError(f"采集回执中未登记的 XML: {source}")
            collection = collection_for(objects[0][1])
            self.files[collection].append(source)
            self.read_offsets(root, source)
            setting = text(direct(direct(root, "DocumentInfo"), "ExportSetting"))
            inputs.extend((node, kind, source, setting) for node, kind in objects)
        if self.index.keys() - seen:
            raise ValueError("采集回执中的 XML 不完整")
        for node, kind, source, setting in inputs:
            self.add_object(node, kind, source, setting)

    def add_object(self, node, kind, source, setting):
        if kind == "code_address_evidence":
            return
        name = scalar(node, "Name")
        if not name:
            self.gap("unnamed_native_object", source, detail=local(node))
            return
        entry = self.index.get(source, {})
        if entry and ((entry.get("source_name") or entry.get("name")) != name
                      or entry.get("collection", collection_for(kind)) != collection_for(kind)):
            raise ValueError(f"采集回执与块名称或类别不匹配: {source}")
        namespace = scalar(node, "Namespace")
        attributes = properties(node)
        info = {
            "name": name, "namespace": namespace, "kind": kind, "source": source,
            "native_kind": local(node), "export_setting": setting or None,
            "with_defaults": "withdefaults" in setting.casefold(),
            "number": integer(scalar(node, "Number")), "memory_layout": scalar(node, "MemoryLayout"),
            "instance_of": scalar(node, "InstanceOfName"),
            "instance_of_type": scalar(node, "InstanceOfType"),
            "native_attributes": attributes, "comments": comments(node),
        }
        if entry.get("unit_name"):
            info["unit_name"] = entry["unit_name"]
        # The export files have opaque storage names. Never infer engineering
        # groups from their location or split a literal dot inside a group.
        if "folder_path" in entry:
            info["folder_path"] = list(entry["folder_path"])
            # Both readers have already compared these XML bytes with the index.
            info["source_xml_sha256"] = entry["sha256"].lower()
        if entry.get("name") and entry["name"] != name:
            info["cache_name"] = entry["name"]
        if kind == "plc_tag_table":
            self.containers.append(info)
            entries = [item for item in node.iter() if local(item) == "SW.Tags.PlcTag"]
            info["member_count"] = len(entries)
            for item in node.iter():
                if local(item) in {"SW.Tags.PlcUserConstant", "SW.Tags.PlcSystemConstant"}:
                    self.read_constant(item, name, source)
            for item in entries:
                tag = scalar(item, "Name")
                if not tag:
                    self.gap("unnamed_tag", source, name)
                    continue
                info.setdefault("_tag_entries", []).append(item)
            return
        members = [read_member(member, section, source) for section, member in nested_members(node)]
        info["member_count"] = len(members)
        info["declarations"] = [member.declaration() for member in members]
        if kind == "udt":
            if not info["with_defaults"]:
                self.gap("udt_defaults_not_exported", source, name,
                         "A non-verbose UDT export may omit members and inherited fields.")
            self.types.append(info)
            for key in {name, f"{namespace}.{name}" if namespace else name}:
                self.type_index[info.get("unit_name"), key.casefold()].append((info, members))
            return
        if kind == "technology_object":
            info["parameters"] = object_parameters(node)
            if not members:
                self.gap("technology_object_interface_not_exported", source, name,
                         "Engineering parameter data does not establish an external tag interface.")
        elif direct(direct(node, "AttributeList"), "Interface") is None:
            self.gap("db_interface_not_exported", source, name)
        self.containers.append(info)
        info["_members"] = members

    @staticmethod
    def _scoped(index, name, unit):
        key = name.casefold()
        # Software units can use a PLC-global declaration. Never bind a
        # missing type or constant to a namesake in a different unit.
        return index.get((unit, key)) or index.get((None, key), [])

    def constant_bound(self, term, unit=None):
        plain = integer(term)
        if plain is not None:
            return plain
        term = term.replace('"', "").strip()
        candidates = self._scoped(self.constant_index, term, unit)
        if not candidates:
            expression = re.fullmatch(r"(.+?)\s*([+-])\s*(\d+)", term)
            if expression:
                candidates = self._scoped(self.constant_index, expression[1].rstrip(), unit)
                if len(candidates) == 1 and candidates[0]["integer_value"] is not None:
                    return candidates[0]["integer_value"] + int(expression[2] + expression[3])
        return candidates[0]["integer_value"] if len(candidates) == 1 else None

    def array_bounds(self, dimension_text, unit=None):
        parsed = []
        for dimension in dimension_text.split(","):
            split = dimension.strip().split("..")
            if len(split) != 2:
                return None
            low, high = (self.constant_bound(term, unit) for term in split)
            if low is None or high is None or high < low:
                return None
            parsed.append((low, high))
        return parsed

    def resolve_type(self, reference, namespace, unit=None):
        reference = reference.replace('"', "").strip()
        if "." not in reference and namespace:
            candidates = self._scoped(self.type_index, f"{namespace}.{reference}", unit)
            if candidates:
                return candidates[0] if len(candidates) == 1 else (None, [])
        options = self._scoped(self.type_index, reference, unit)
        return options[0] if len(options) == 1 else (None, [])

    def merge_overrides(self, declarations, overrides):
        pending = {member.name: member for member in overrides}
        merged = []
        for default in declarations:
            override = pending.pop(default.name, None)
            if override is None:
                merged.append(default)
                continue
            merged.append(replace(
                override, datatype=override.datatype or default.datatype,
                inherited_permissions=(*default.inherited_permissions, (default.flags, default.subelements),
                                       *override.inherited_permissions),
                attributes=default.attributes | override.attributes,
                comments=default.comments | override.comments,
                children=self.merge_overrides(default.children, override.children),
                subelements=default.subelements | override.subelements,
            ))
        return merged + list(pending.values())

    def expand(self, info, parts, member, chain, depth=0, seen=(), array_index=None,
               parent_offset=0, root_logical_address=None, array_dimensions=(), *, indexed=False):
        source = member.source
        symbol = symbol_name(parts)
        datatype = member.datatype or ""
        if self.include_branch and not self.include_branch(info, symbol) and codec(datatype) is None:
            # Keep simple filtered keys in the inventory so a narrower scan
            # cannot turn an existing mapping into a deletion.
            self.pruned = True
            return
        if depth > self.max_depth:
            self.gap("member_depth_limit", source, symbol)
            return
        if len(self.tags) >= self.max_symbols:
            return
        match = ARRAY.fullmatch(datatype)
        # A scalar member of an array of structures can itself carry sparse
        # overrides. Nested arrays consume their own indices instead.
        override = {} if match else member.subelements.get(array_index, {})
        frame = chain
        for flags, defaults in member.inherited_permissions:
            frame = flag_path(frame, flags, symbol)
            if not match and array_index in defaults and defaults[array_index] is not override:
                frame = flag_path(frame, defaults[array_index]["external_flags"], symbol, overlay=True)
        frame = flag_path(frame, member.flags, symbol, overlay=indexed or bool(member.inherited_permissions))
        if override:
            frame = flag_path(frame, override["external_flags"], symbol, overlay=True)
        local_comments = member.comments | override.get("comments", {})
        attributes = member.attributes | override.get("attributes", {})
        local_offset = override.get("bit_offset")
        if local_offset is None:
            local_offset = member.bit_offset
        absolute_offset = (
            parent_offset + local_offset if parent_offset is not None and local_offset is not None else None
        )
        if match:
            bounds = self.array_bounds(match[1], info.get("unit_name"))
            if bounds is None:
                self.gap("array_bounds_unresolved", source, symbol, match[1])
                self.add_leaf(info, parts, datatype, frame, local_comments, attributes,
                              bit_offset=absolute_offset, section=member.section, declaration_source=source,
                              root_logical_address=root_logical_address, array_dimensions=array_dimensions)
                return
            count = math.prod(high - low + 1 for low, high in bounds)
            if count > self.max_array or count > self.max_symbols - len(self.tags):
                self.gap("array_expansion_limit", source, symbol, count)
                self.add_leaf(info, parts, datatype, frame, local_comments, attributes,
                              bit_offset=absolute_offset, section=member.section, declaration_source=source,
                              root_logical_address=root_logical_address, array_dimensions=array_dimensions)
                return
            lower_indexes = tuple(low for low, _ in bounds)
            dimensions = array_dimensions + ({"part_index": len(parts), "bounds": bounds},)
            for indexes in product(*(range(low, high + 1) for low, high in bounds)):
                if len(self.tags) >= self.max_symbols:
                    break
                path = ",".join(map(str, indexes))
                entry = member.subelements.get(path, {})
                offset = entry.get("bit_offset")
                if offset is None and indexes == lower_indexes:
                    offset = 0
                child_parts = parts + (indexes,)
                child_chain = frame
                for _, defaults in member.inherited_permissions:
                    if path in defaults and defaults[path] is not entry:
                        child_chain = flag_path(child_chain, defaults[path]["external_flags"],
                                                symbol_name(child_parts), overlay=True)
                element = replace(member, datatype=match[2], bit_offset=offset,
                                  flags=entry.get("external_flags", {}),
                                  inherited_permissions=(), subelements={},
                                  comments=local_comments | entry.get("comments", {}),
                                  attributes=attributes | entry.get("attributes", {}))
                self.expand(info, child_parts, element, child_chain, depth + 1, seen, path, indexed=True,
                            parent_offset=absolute_offset, root_logical_address=root_logical_address,
                            array_dimensions=dimensions)
            return
        if codec(datatype) is not None:
            self.add_leaf(info, parts, datatype, frame, local_comments, attributes,
                          bit_offset=absolute_offset, section=member.section, declaration_source=source,
                          root_logical_address=root_logical_address, array_dimensions=array_dimensions)
            return
        type_info, defaults = self.resolve_type(datatype, info.get("namespace"), info.get("unit_name"))
        if type_info and type_info["source"] + ":" + type_info["name"] in seen:
            self.gap("cyclic_user_type", source, symbol, datatype)
            return
        nested = self.merge_overrides(defaults, member.children)
        if not nested:
            code = "structure_members_unresolved" if datatype.upper() == "STRUCT" or type_info else "unsupported_or_unresolved_datatype"
            self.gap(code, source, symbol, datatype)
            self.add_leaf(info, parts, datatype, frame, local_comments, attributes,
                          bit_offset=absolute_offset, section=member.section, declaration_source=source,
                          root_logical_address=root_logical_address, array_dimensions=array_dimensions)
            return
        if not type_info and datatype.upper() != "STRUCT":
            self.notes.append({"code": "expanded_from_inline_native_members", "source": source,
                               "symbol": symbol, "detail": datatype})
        if type_info:
            seen = seen + (type_info["source"] + ":" + type_info["name"],)
        for child in nested:
            if not child.name:
                self.gap("unnamed_member", child.source, symbol, child.datatype)
                continue
            self.expand(info, parts + (child.name,), child, frame, depth + 1, seen, array_index,
                        parent_offset=absolute_offset, root_logical_address=root_logical_address,
                        array_dimensions=array_dimensions)

    def add_leaf(self, info, parts, datatype, chain, row_comments, attributes, *,
                 bit_offset=None, logical_address=None, section=None, declaration_source=None,
                 root_logical_address=None, array_dimensions=()):
        if len(self.tags) >= self.max_symbols:
            return
        symbol = symbol_name(parts)
        parsed = codec(datatype)
        if parsed is None:
            self.gap("unsupported_or_unresolved_tag_datatype", info["source"], symbol, datatype)
        iec, typeclass, size, kind = parsed if parsed else (datatype, None, None, None)
        flags = effective_flags(chain)
        if flags[FLAGS[0]] is False:
            access = "none"
        elif flags[FLAGS[0]] is None:
            access = "unknown"
        else:
            access = {True: "readwrite", False: "read", None: "unknown"}[flags[FLAGS[2]]]
        classification = {
            "instance_db": "instance_review_required",
            "technology_object": "technology_review_required",
        }.get(info["kind"], "candidate")
        if flags[FLAGS[0]] is False:
            eligibility = "external_access_denied"
        elif parsed is None:
            eligibility = "unresolved_datatype"
        elif access == "unknown":
            eligibility = "unresolved_external_access"
        else:
            eligibility = classification
        number = info["number"]
        offset_sources = []
        if bit_offset is not None:
            offset_sources.append(declaration_source or info["source"])
        if number is not None and all(isinstance(part, str) for part in parts):
            observations = self.offsets.get((info.get("unit_name"), number, parts), set())
            values = {bits for bits, _ in observations}
            if bit_offset is not None:
                values.add(bit_offset)
            if len(values) > 1:
                self.gap("native_address_conflict", info["source"], symbol, sorted(values))
                bit_offset = None
                offset_sources = []
            elif values:
                bit_offset = values.pop()
                offset_sources.extend(sorted({source for _, source in observations}))
        db_address = None
        if bit_offset is not None and number is not None and info["memory_layout"] == "Standard":
            designator = ({"BOOL": "X", "BIT": "X"}.get(iec)
                          or ({1: "B", 2: "W", 4: "D"}.get(size) if iec in PRIMITIVES else None))
            if designator == "X":
                db_address = f"DB{number}.DBX{bit_offset // 8}.{bit_offset % 8}"
            elif designator and bit_offset % 8 == 0:
                db_address = f"DB{number}.DB{designator}{bit_offset // 8}"
        alias = re.sub(r"[^\w]+", "_", symbol, flags=re.UNICODE).strip("_")
        self.tags.append({
            **({"unit_name": info["unit_name"]} if info.get("unit_name") else {}),
            **({"folder_path": info["folder_path"].copy()} if "folder_path" in info else {}),
            "plc_tag": symbol, "hmi_name": alias or "Tag", "iec_type": iec, "typeclass": typeclass,
            "mcgs_kind": kind, "access": access, "gvl": info["name"], "container_kind": info["kind"],
            "size": size, "declared_datatype": datatype, "symbol_parts": list(parts),
            "array_dimensions": list(array_dimensions),
            "symbol_expression_candidate": quoted_name(parts), "symbol_expression_verified": False,
            "mcgs_kind_verified": False, "mcgs_driver_status": "vendor_driver_mapping_unverified",
            "hmi_candidate_status": eligibility, "hmi_import_review_class": classification,
            "automatic_hmi_import": False,
            "aliases": [quoted_name(parts)] + ([logical_address] if logical_address else []),
            "logical_address": logical_address, "root_logical_address": root_logical_address, "db_number": number,
            "db_bit_offset": bit_offset, "db_address": db_address,
            "native_offset_sources": sorted(set(offset_sources)), "memory_layout": info["memory_layout"],
            "external_flags": flags, "external_flag_evidence": chain,
            "comments": row_comments, "native_attributes": attributes, "section": section,
            "source": info["source"], "declaration_source": declaration_source or info["source"],
        })

    def read_tags(self, info):
        sidecar = self.tag_attributes.get(info.get("cache_name", info["name"]), {})
        sidecar = sidecar if isinstance(sidecar, dict) else {}
        entries = info.pop("_tag_entries", [])
        duplicates = Counter(scalar(item, "Name").casefold() for item in entries)
        used = set()
        for item in entries:
            name = scalar(item, "Name")
            datatype = scalar(item, "DataTypeName") or scalar(item, "Datatype")
            key, ordinal = name, 1
            while key in used:
                ordinal += 1
                key = f"{name}#{ordinal}"
            used.add(key)
            readback = sidecar.get(key)
            flags = declared_flags(item)
            annotation = comments(item)
            evidence = info["source"]
            chain = {flag: [] for flag in FLAGS}
            if isinstance(readback, dict):
                native_readback = flag_values(readback)
                # An explicit XML denial must survive a contradictory sidecar.
                for flag in flags.keys() & native_readback.keys():
                    chain[flag].append((f"{evidence}#{name}", flags[flag]))
                flags = flags | native_readback
                if native_readback:
                    self.tags_with_sidecar += 1
                    evidence = "tag_attributes.json"
                extra = readback.get("comments")
                if isinstance(extra, dict):
                    annotation = annotation | extra
            address = scalar(item, "LogicalAddress")
            first = len(self.tags)
            if datatype and (ARRAY.fullmatch(datatype) or self.resolve_type(
                    datatype, info["namespace"], info.get("unit_name"))[0]):
                member = replace(read_member(item, None, info["source"]), flags=flags, comments=annotation)
                self.expand(info, (name,), member, chain, parent_offset=None,
                            root_logical_address=address)
            else:
                chain = flag_path(chain, flags, f"{evidence}#{name}")
                self.add_leaf(info, (name,), datatype, chain, annotation, properties(item),
                              logical_address=address)
            if duplicates[name.casefold()] > 1:
                # Collector keys identify permission evidence, never a physical
                # channel. A repeated literal in one table needs human review.
                self.gap("ambiguous_table_tag", info["source"], name, key)
                for row in self.tags[first:]:
                    row["ambiguous_tag"] = True
                    row["source_symbol"] = row["plc_tag"]
                    row["tag_selector"] = key
                    row["plc_tag"] = key + row["plc_tag"][len(name):]

    def add_technology_inventory(self, value, location="capture.technology_objects"):
        if isinstance(value, list):
            for index, item in enumerate(value):
                self.add_technology_inventory(item, f"{location}[{index}]")
            return
        if not isinstance(value, dict):
            return
        keys = {key.replace("_", "").casefold(): item for key, item in value.items()}
        name = keys.get("name")
        if name and any(key in keys for key in ("ofsystemlibelement", "parametercount", "isconsistent")):
            compatible = [info for info in self.containers
                          if info["kind"] == "technology_object" and info["name"] == name
                          and (not keys.get("unitname") or info.get("unit_name") == keys["unitname"])]
            if len(compatible) == 1:
                existing = compatible[0]
                existing["typed_readback"] = existing.get("typed_readback", {}) | value
                existing["typed_evidence_sources"] = existing.get("typed_evidence_sources", []) + [location]
            elif not compatible:
                self.containers.append({
                    "unit_name": keys.get("unitname"), "name": name, "kind": "technology_object", "namespace": None,
                    "source": location, "native_kind": keys.get("blockclass"),
                    "number": keys.get("number"), "memory_layout": None,
                    "member_count": None, "declarations": [], "typed_readback": value,
                    "typed_evidence_sources": [location],
                    "automatic_hmi_import": False,
                })
                self.gap("technology_object_interface_not_exported", location, name,
                         "Typed technology object readback does not establish an exportable tag interface.")
            return
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                self.add_technology_inventory(item, f"{location}.{key}")

    def validate_capture_inventory(self, capture):
        categories = {
            "db_inventory": [info for info in self.containers if info["kind"] in DB_KINDS.values()],
            "tag_table_inventory": [info for info in self.containers if info["kind"] == "plc_tag_table"],
            "udt_inventory": self.types,
        }
        results = {}
        for key, available in categories.items():
            expected_rows = capture.get(key)
            if not isinstance(expected_rows, list):
                continue
            expected = Counter(row if isinstance(row, str) else row.get("source_name") or row.get("name")
                               for row in expected_rows if isinstance(row, (str, dict)))
            actual = Counter(info["name"] for info in available)
            missing, extra = expected - actual, actual - expected
            results[key] = {"expected": sum(expected.values()), "parsed": sum(actual.values()),
                            "missing_names": list(missing.elements()), "extra_names": list(extra.elements())}
            if missing or extra:
                self.gap("capture_inventory_disagrees", key, detail=results[key])
        return results

    def finish(self, project, capture):
        capture = capture or {}
        typed_path = self.root / "technology" / "typed_inventory.json"
        if typed_path.is_file():
            try:
                if not typed_path.resolve().is_relative_to(self.root):
                    raise ValueError("typed_inventory.json 位于导出目录外部")
                value = json.loads(typed_path.read_text(encoding="utf-8-sig"))
                self.add_technology_inventory(value, "technology/typed_inventory.json")
            except (OSError, ValueError) as exc:
                self.gap("technology_typed_inventory_unreadable", "technology/typed_inventory.json", detail=str(exc))
        self.add_technology_inventory(capture.get("technology_objects"))
        for info in self.containers:
            self.read_tags(info)
            for member in info.pop("_members", []):
                if not member.name:
                    self.gap("unnamed_member", info["source"], info["name"])
                    continue
                self.expand(info, (info["name"], member.name), member, {flag: [] for flag in FLAGS})
        if len(self.tags) >= self.max_symbols:
            self.gap("total_symbol_limit", ".", detail=self.max_symbols)
        groups = defaultdict(list)
        # Keep the native path and table literal intact. A unit's identity
        # must be stable even when a namesake in another unit is skipped.
        for row in self.tags:
            if row.get("unit_name"):
                row.setdefault("source_symbol", row["plc_tag"])
                row["plc_tag"] = row["unit_name"] + "/" + row["plc_tag"]
        collisions = Counter(row["plc_tag"].casefold() for row in self.tags)
        for row in self.tags:
            if collisions[row["plc_tag"].casefold()] > 1 and row["container_kind"] == "plc_tag_table":
                symbol = row.setdefault("source_symbol", row["plc_tag"])
                name = self.index.get(row["source"], {}).get("name") or row["gvl"]
                if row.get("unit_name") and not name.startswith(row["unit_name"] + "/"):
                    name = row["unit_name"] + "/" + name
                row["plc_tag"] = name + "." + symbol
        symbols = Counter(row["plc_tag"].casefold() for row in self.tags)
        for row in self.tags:
            groups[row["hmi_name"].casefold()].append(row)
        for rows in groups.values():
            if len(rows) < 2:
                continue
            for ordinal, row in enumerate(rows, 1):
                key = repr((row["source"], row["gvl"], row["symbol_parts"], ordinal))
                row["hmi_name"] += "_" + hashlib.sha256(key.encode()).hexdigest()[:8]
        if any(count > 1 for count in symbols.values()):
            # Even equal selectors within a table must not abort the rest
            # of a CPU. Keep the original symbol_parts for inspection.
            allocated = set(symbols)
            for row in self.tags:
                alias = row["plc_tag"]
                if symbols[alias.casefold()] <= 1:
                    continue
                self.gap("symbol_text_ambiguous", row["source"], alias, symbols[alias.casefold()])
                row["ambiguous_tag"] = True
                row.setdefault("source_symbol", alias)
                unique = alias
                ordinal = 0
                while unique.casefold() in allocated:
                    ordinal += 1
                    unique = f"{alias}#{ordinal}"
                allocated.add(unique.casefold())
                row["tag_selector"] = row["plc_tag"] = unique
        by_flag = {
            flag: dict(Counter(str(row["external_flags"][flag]).lower() if row["external_flags"][flag] is not None
                               else "unknown" for row in self.tags))
            for flag in FLAGS
        }
        expected = capture.get("expected_inventory") or {}
        for collection, count in expected.items():
            if collection in COLLECTIONS and isinstance(count, int) and len(self.files[collection]) != count:
                self.gap("capture_file_count_disagrees", collection, detail={
                    "expected": count, "actual": len(self.files[collection]),
                })
        inventory = self.validate_capture_inventory(capture)
        unexpanded_codes = {
            "array_bounds_unresolved", "array_expansion_limit", "cyclic_user_type",
            "member_depth_limit", "structure_members_unresolved", "unsupported_or_unresolved_datatype",
        }
        return {
            "schema_version": 1, "source": "tia-openness-native-simaticml-read-only",
            "device_prefix": "", "project": project or {}, "capture": capture,
            "tags": self.tags, "containers": self.containers, "types": self.types,
            "constants": self.constants,
            "coverage": {
                "files": self.files, "inventory_comparison": inventory, "unresolved": self.issues,
                "unresolved_counts": dict(Counter(issue["code"] for issue in self.issues)),
                "unexpanded_declaration_count": sum(issue["code"] in unexpanded_codes for issue in self.issues),
                "notes": self.notes,
                "note_counts": dict(Counter(note["code"] for note in self.notes)),
                "native_external_flags_unknown": {name: counts.get("unknown", 0) for name, counts in by_flag.items()},
                "rows_with_unknown_type_or_storage_size": sum(row["size"] is None for row in self.tags),
                "db_rows_without_native_offsets": sum(row["container_kind"] in DB_KINDS.values() and
                                                      row["db_bit_offset"] is None for row in self.tags),
                "plc_tags_with_native_flag_readback": self.tags_with_sidecar,
                "driver_binding_verified": False,
            },
            "summary": {
                "tag_count": len(self.tags), "flat_tag_count": len(self.tags),
                "top_level_var_count": sum(info["member_count"] or 0 for info in self.containers),
                "by_mcgs_kind": dict(Counter(str(row["mcgs_kind"]) if row["mcgs_kind"] is not None
                                            else "unknown" for row in self.tags)),
                "container_count": len(self.containers),
                "user_type_count": len(self.types), "constant_count": len(self.constants),
                "by_container_kind": dict(Counter(row["container_kind"] for row in self.tags)),
                "by_iec_type": dict(Counter(row["iec_type"] or "unknown" for row in self.tags)),
                "by_access": dict(Counter(row["access"] for row in self.tags)),
                "by_hmi_candidate_status": dict(Counter(row["hmi_candidate_status"] for row in self.tags)),
                "by_hmi_import_review_class": dict(Counter(row["hmi_import_review_class"] for row in self.tags)),
                "external_flags": by_flag,
                "native_db_offset_count": sum(row["db_bit_offset"] is not None for row in self.tags),
            },
        }


def build_manifest(raw_root, *, project=None, capture=None, index=None):
    """Read tag_tables/, db/, types/, and technology/ below raw_root without modifying them."""
    if index is None:
        receipt = Path(raw_root) / "collector_receipt.json"
        if receipt.is_file():
            index = json.loads(receipt.read_text(encoding="utf-8-sig")).get("cache_index")
    parser = Manifest(raw_root, index=export_index(index) if index is not None else None)
    parser.read()
    return parser.finish(project, capture)
