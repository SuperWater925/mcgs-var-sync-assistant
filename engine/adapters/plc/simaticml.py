"""Adapt mcgs-engineering's stdlib SimaticML reader and S7Plus eligibility rules.

Only the export is read here. Any changed XML, permission or inventory input
forces complete dependency resolution, including UDTs and constants referenced
by otherwise identical DBs. Fully unchanged exports reuse one private IR image.
"""
from collections import Counter
from copy import copy, deepcopy
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
import re
import sys
from threading import Lock
import xml.etree.ElementTree as ET

from engine.bridge_paths import bridge_root
from engine.ir.models import CanonicalTagIR
from .variable_comments import localized_comment


class _ReadOnlyLoader(SourceFileLoader):
    def get_code(self, fullname):
        # Bypass both reads and writes of .pyc in the shared skill directory.
        return self.source_to_code(self.get_data(self.path), self.path)


_import_lock = Lock()


def _skill():
    return _load_skill(bridge_root())


@lru_cache(maxsize=1)
def _load_skill(root):
    scripts = root / "scripts"

    def load(name):
        path = scripts / (name + ".py")
        if not path.is_file():
            raise FileNotFoundError(f"找不到 {path}，请将 MCGS_ENGINEERING_ROOT 指向 mcgs-engineering 目录")
        loader = _ReadOnlyLoader(name, str(path))
        module = module_from_spec(spec_from_loader(name, loader))
        loader.exec_module(module)
        return module

    # plc_export_tia_tags uses an absolute sibling import. Do not add any
    # user-selected raw directory to sys.path or shadow the host's own module.
    with _import_lock:
        model = load("tia_manifest_model")
        previous = sys.modules.get("tia_manifest_model")
        sys.modules["tia_manifest_model"] = model
        try:
            return model, load("plc_export_tia_tags")
        finally:
            if previous is None:
                del sys.modules["tia_manifest_model"]
            else:
                sys.modules["tia_manifest_model"] = previous


_TYPES = {
    "BOOL": "Bool", "BIT": "Bool", "BYTE": "Byte", "WORD": "Word", "DWORD": "DWord",
    "SINT": "Int8", "USINT": "UInt8", "INT": "Int16", "UINT": "UInt16",
    "DINT": "Int32", "UDINT": "UInt32", "LINT": "Int64", "ULINT": "UInt64", "LWORD": "UInt64",
    "REAL": "Float32", "LREAL": "Float64", "CHAR": "String", "WCHAR": "WString",
    "TIME": "Time", "LTIME": "Time", "S5TIME": "Time", "TOD": "Time", "LTOD": "Time",
    "DATE": "Date", "DT": "DateTime", "LDT": "DateTime", "DTL": "DateTime",
}


def _values(filters: dict, key: str) -> tuple[str, ...]:
    values = filters.get(key, []) or []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise ValueError(f"plc_filter.{key} 必须是非空文本或文本数组")
    return tuple(v.casefold() for v in values if v)


def _select(filters):
    containers = _values(filters, "include_containers") or _values(filters, "containers")
    excluded = _values(filters, "exclude_containers")
    prefixes = _values(filters, "include_prefixes") or _values(filters, "path_prefix")
    forbidden = _values(filters, "exclude_prefixes")

    def matches(groups, paths, *, branch=False):
        names = {g.casefold() for g in groups if g}
        names_ok = (not containers or names.intersection(containers)) and not names.intersection(excluded)
        paths = [p.casefold() for p in paths if p]
        if not names_ok or any(p.startswith(forbidden) for p in paths):
            return False
        return (not prefixes or any(p.startswith(prefixes) for p in paths) or
                (branch and any(prefix.startswith(p) for p in paths for prefix in prefixes)))

    def selected(row):
        unit, group = row.get("unit_name"), row["gvl"]
        return matches([group, f"{unit}/{group}" if unit else None],
                       [row["plc_tag"], row.get("source_symbol")])

    def include_branch(info, symbol):
        unit = info.get("unit_name")
        return matches([info["name"], info.get("cache_name"), f"{unit}/{info['name']}" if unit else None],
                       [symbol, f"{unit}/{symbol}" if unit else None], branch=True)

    return selected, include_branch


def _ir(row, ordinal, modified, selected):
    symbol = row["plc_tag"]
    iec = (row.get("iec_type") or "").upper()
    string = re.fullmatch(r"(W?STRING)(?:\s*\[\s*(\d+)\s*\])?", iec)
    canonical = _TYPES.get(iec, "Unknown")
    length = None
    if string:
        canonical = "WString" if string[1] == "WSTRING" else "String"
        length = int(string[2]) if string[2] else 254
    elif iec in ("CHAR", "WCHAR"):
        length = 1

    address = row.get("logical_address")
    area = byte = bit = None
    offset = row.get("db_bit_offset")
    if row.get("db_number") is not None:
        area = "DB"
        if offset is not None:
            byte, bit = divmod(offset, 8)
    elif address and (loc := re.fullmatch(r"%?([IQMEA])[XBWDL]?(\d+)?(?:\.(\d+))?(?::P)?", address.strip(), re.I)):
        area = {"E": "I", "A": "Q"}.get(loc[1].upper(), loc[1].upper())
        byte, bit = int(loc[2]) if loc[2] else None, int(loc[3]) if loc[3] else None

    flags = row["external_flags"]
    writable = flags["ExternalWritable"]
    # Preserve the three source flags even when the effective direction is RO.
    # Array/UDT leaves can inherit an input area without a leaf byte address.
    if row["is_input"] and area is None:
        area = "I"
    allow_write = (row["recommended_access"] == "readwrite" and flags["ExternalAccessible"] is True
                   and writable is True and not row["is_input"])
    eligibility, reasons = row["support_status"], row["support_reasons"]
    if row.get("container_kind", "").casefold() in ("technology_object", "technological_object"):
        eligibility, reasons = "excluded", ["system_or_technology_type"]
    if not selected(row):
        eligibility, reasons = "excluded", [*reasons, "binding_filter"]
    # The detached reader resolves per-index overrides, UDT members and
    # PlcTag ObjectList/MultilingualTextItem. Never fall back to a block title.
    preferred, comments = localized_comment(row.get("comments", {}))
    return CanonicalTagIR(
        canonical_key=f"tia::{symbol}", platform="tia_portal", addressing_mode="symbolic",
        symbolic_path=symbol, symbol_parts=row["symbol_parts"], container_name=row["gvl"],
        unit_name=row.get("unit_name"), folder_path=list(row.get("folder_path", ())),
        container_kind=row["container_kind"], member_order=ordinal, logical_address=address,
        db_number=row.get("db_number"), db_bit_offset=offset, address_area=area,
        byte_offset=byte, bit_offset=bit, iec_type=iec, canonical_type=canonical,
        mcgs_kind=row["mcgs_kind"], string_length=length, array_dimensions=row["array_dimensions"],
        access="RW" if allow_write else "RO", external_accessible=flags["ExternalAccessible"],
        external_visible=flags["ExternalVisible"], external_writable=writable,
        eligibility=eligibility, exclusion_reasons=reasons, comment=preferred,
        comments_by_locale=comments, source_file=row["source"], source_modified_utc=modified,
    )


def _sidecar_hashes(root):
    digests = []
    for name in ("tag_attributes.json", "technology/typed_inventory.json"):
        path = root / name
        if not path.is_file():
            digests.append(None)
        elif not path.resolve().is_relative_to(root):
            raise ValueError(f"导出附加文件位于 raw_root 外部: {name}")
        else:
            digests.append(hashlib.sha256(path.read_bytes()).digest())
    return tuple(digests)


def _clone_tag(tag):
    # Scan planning may mutate a returned tag. Clone its mutable fields only,
    # without recomputing seven thousand identical semantic hashes.
    result = copy(tag)
    result.symbol_parts = [part.copy() if isinstance(part, list) else part for part in tag.symbol_parts]
    result.folder_path = tag.folder_path.copy()
    result.comments_by_locale = tag.comments_by_locale.copy()
    result.exclusion_reasons = tag.exclusion_reasons.copy()
    result.array_dimensions = deepcopy(tag.array_dimensions) if tag.array_dimensions else []
    return result


class SimaticML:
    def __init__(self):
        self._roots: dict[str, ET.Element] = {}
        self._resolved = None
        self.ir_cache_hit = False
        self.pruned = False

    def read(self, root: Path, receipt: dict, filters: dict, *, force_full=False):
        self.ir_cache_hit = False
        native, rules = _skill()
        capture = receipt.get("capture", {})
        root = root.resolve()
        index = native.export_index(receipt.get("cache_index", {}))
        foreign = set()
        rows, parsed, modified = [], {}, {}
        files = []
        hits = 0
        for rel, path in native.xml_inputs(root):
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            entry = index.get(rel, {})
            if entry and entry.get("sha256", "").lower() != digest:
                raise ValueError(f"采集回执与 XML 不匹配: {rel}")
            node = self._roots.get(digest) if not force_full else None
            if node is None:
                try:
                    node = ET.fromstring(raw)
                except ET.ParseError as exc:
                    raise ValueError(f"SimaticML 解析失败 {rel}: {exc}") from exc
            else:
                hits += 1
            kind = next((k for obj in native.export_objects(node) if (k := native.export_kind(obj))), None)
            if not kind:
                # PLCopen and CODESYS side exports can share a directory. A
                # foreign file must never stand in for a missing native one.
                if (native.local(node).casefold() in ("symbolconfiguration", "project")
                        and entry.get("collection") not in native.COLLECTIONS):
                    foreign.add(rel)
                    continue
                if entry or rel.split("/")[0] in native.COLLECTIONS:
                    raise ValueError(f"SimaticML 不含可识别的对象: {rel}")
                continue
            collection = native.collection_for(kind)
            parsed[digest] = node
            modified[rel] = (entry.get("modified_utc") if entry else
                             datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat())
            files.append((collection, rel, digest, modified[rel]))
        if receipt and index.keys() - foreign != modified.keys():
            raise ValueError("采集回执中的 XML 不完整")
        if not files and not receipt:
            raise ValueError("未找到导出的 SimaticML 文件，不能据此推断 PLC 已清空")
        # Do not key on elapsed_ms, reuse counters or pipe request IDs. A live
        # export and the digest checks above always run before this fast path.
        sidecars = _sidecar_hashes(root)
        key = (root, sidecars, tuple(files), json.dumps(
            [receipt.get("project"), receipt.get("cpu_name"), capture, index, filters],
            sort_keys=True, ensure_ascii=False))
        if not force_full and self._resolved is not None and self._resolved[0] == key:
            _, cached, rows, warnings, self.pruned = self._resolved
            self.ir_cache_hit = True
            return [_clone_tag(t) for t in cached], [row.copy() for row in rows], hits, deepcopy(warnings)

        selected, include_branch = _select(filters)
        manifest = native.Manifest(root, index=index, include_branch=include_branch, limits=filters)
        for collection, rel, digest, stamp in files:
            node = parsed[digest]
            manifest.files.setdefault(collection, []).append(rel)
            manifest.read_offsets(node, rel)
            setting = native.text(native.direct(native.direct(node, "DocumentInfo"), "ExportSetting"))
            objects = [(obj, kind) for obj in native.export_objects(node) if (kind := native.export_kind(obj))]
            if not objects:
                raise ValueError(f"SimaticML 不含可识别的对象: {rel}")
            for obj, kind in objects:
                manifest.add_object(obj, kind, rel, setting)
            name = index.get(rel, {}).get("name") or native.scalar(objects[0][0], "Name") or Path(rel).stem
            rows.append(dict(collection=collection, block_name=name, modified_utc=stamp,
                             xml_rel_path=rel, xml_sha256=digest))
        # Detached exports may contain equally named blocks under distinct
        # subdirectories. Do not overwrite the sibling in the block ledger.
        counts = Counter((row["collection"], row["block_name"]) for row in rows)
        for row in rows:
            if counts[row["collection"], row["block_name"]] > 1:
                row["block_name"] = row["xml_rel_path"]
        data = manifest.finish(receipt.get("project"), capture)
        # Carry item-level issues without treating missing members as deletions.
        warnings = list(data["coverage"]["unresolved"])
        tags, keys, order = [], set(), Counter()
        for source in data["tags"]:
            _, row = rules.normalize_tag(source)
            group = row.get("unit_name"), tuple(row.get("folder_path", ())), row["container_kind"], row["gvl"]
            order[group] += 1
            tag = _ir(row, order[group], modified[row["source"]], selected)
            if tag.normalized_key in keys:
                raise ValueError(f"PLC 符号路径重复: {tag.symbolic_path}")
            keys.add(tag.normalized_key)
            tags.append(tag)
        if sidecars != _sidecar_hashes(root):
            raise ValueError("解析期间 TIA 权限或技术对象清单已变化，请重新扫描")
        self._roots = parsed
        self.pruned = manifest.pruned
        self._resolved = key, [_clone_tag(t) for t in tags], [r.copy() for r in rows], deepcopy(warnings), self.pruned
        return tags, rows, hits, warnings
