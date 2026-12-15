"""Normalize detached, read-only TIA Openness exports for Siemens S7Plus.

The native SimaticML parser is shared with the original exporter. This module
handles CPU selection, provenance and canonical JSON. It does not attach to
TIA or consume the vendor AGLINK cache as a substitute for source permissions.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
from typing import Any
import zipfile

from tia_manifest_model import FLAGS, build_manifest

SCHEMA = "mcgs-plc-tags/v1"
DRIVER = "siemens-s7plus"
TIA_SOURCE = "tia-openness-native-simaticml-read-only"
CORE_COMPONENTS = ("System/PEData.plf", "System/PEData.idx")
SHA256 = re.compile(r"[0-9a-f]{64}")
NARROW_STRING = re.compile(r"STRING(?:\s*\[(\d+)\])?", re.I)
WIDE_STRING = re.compile(r"WSTRING(?:\s*\[(\d+)\])?", re.I)
VALUE_LIMIT_TYPES = frozenset({"LINT", "ULINT", "LWORD", "LTIME", "LDT"})
NON_SCALAR_TYPES = frozenset({"DTL", "STRUCT", "ARRAY"})
U16_SYSTEM_TYPES = frozenset({
    "CONN_ANY", "CONN_OUC", "CONN_PRG", "DB_ANY", "DB_DYN", "DB_WWW", "PIP", "PORT", "RTM",
    "HW_ANY", "HW_DEVICE", "HW_DPMASTER", "HW_DPSLAVE", "HW_HSC", "HW_INTERFACE", "HW_IO",
    "HW_IOSYSTEM", "HW_MODULE", "HW_PTO", "HW_PWM", "HW_SUBMODULE",
})
SYSTEM_TYPES = U16_SYSTEM_TYPES | frozenset({
    "AOM_IDENT", "CONN_R_ID", "EVENT_ANY", "EVENT_ATT", "EVENT_HWINT", "OB_ANY", "OB_ATT",
    "OB_CYCLIC", "OB_DELAY", "OB_DIAG", "OB_HWINT", "OB_PCYCLE", "OB_STARTUP", "OB_TIMEERROR",
    "OB_TOD", "IEC_TIMER", "IEC_LTIMER", "IEC_SCOUNTER", "IEC_USCOUNTER", "IEC_COUNTER",
    "IEC_UCOUNTER", "IEC_DCOUNTER", "IEC_UDCOUNTER", "IEC_LCOUNTER", "IEC_ULCOUNTER",
    "ERROR_STRUCT", "CREF", "NREF", "VREF",
})
NUMERIC_TYPES = frozenset({
    "BYTE", "SINT", "USINT", "WORD", "INT", "UINT", "DWORD", "DINT", "UDINT", "REAL",
    "LREAL", "TIME", "TOD", "TIME_OF_DAY", "DATE", "S5TIME", "CHAR", "WCHAR",
})


def canonical_payload(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def sha_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复 JSON 字段 {key!r}")
        result[key] = value
    return result


def invalid_constant(value: str):
    raise ValueError(f"清单不允许非有限 JSON 数值 {value!r}")


def read_json(path: Path) -> dict:
    value = json.loads(
        path.read_text(encoding="utf-8-sig"),
        object_pairs_hook=unique_object,
        parse_constant=invalid_constant,
    )
    return require_object(value, str(path))


def require_object(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} 必须是 JSON 对象")
    return value


def require_list(value: Any, name: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"{name} 必须是 JSON 数组")
    return value


def require_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"{name} 必须是有效的非空文本")
    return value


def normalize_saved_path(value: str) -> str:
    if re.match(r"^(?:[A-Za-z]:[\\/]|[\\/]{2})", value):
        return str(PureWindowsPath(value)).casefold()
    return Path(value).absolute().as_posix().casefold()


def cpu_name(cpu: dict) -> str:
    return require_text(cpu.get("selector") or cpu.get("name"), "TIA PLC selector")


def choose_cpu(data: dict, project: dict, selector: str | None) -> tuple[dict, list]:
    if "plcs" in data:
        cpus = [require_object(row, "plcs[]") for row in require_list(data["plcs"], "plcs")]
        available = [cpu_name(cpu) for cpu in cpus]
        if len({name.casefold() for name in available}) != len(available):
            raise ValueError("TIA 清单包含不唯一的 PLC 选择器")
        if len(cpus) != 1 and not selector:
            raise ValueError("TIA 清单包含多个 PLC，需要 --tia-plc")
        selected = [cpu for cpu in cpus if not selector or cpu_name(cpu).casefold() == selector.casefold()]
        if len(selected) != 1:
            raise ValueError(f"无法唯一选择 PLC {selector!r}，可用 {available!r}")
        cpu = selected[0]
        return cpu, require_list(cpu.get("tags"), "plcs[].tags")
    if "plc" in data:
        cpu = require_object(data["plc"], "plc")
        name = cpu_name(cpu)
    else:
        name = require_text(project.get("device_name") or project.get("app_name"), "project.device_name")
        cpu = {"name": name, "selector": name}
    if selector and selector.casefold() != name.casefold():
        raise ValueError(f"清单实际 PLC 为 {name!r}，与请求 {selector!r} 不符")
    return cpu, require_list(data.get("tags"), "tags")


def stable_capture(project: dict, capture: dict) -> dict:
    binding = capture.get("binding")
    if not binding:
        return {}
    binding = require_object(binding, "capture.binding")
    before = require_object(capture.get("project_before"), "capture.project_before")
    after = require_object(capture.get("project_after"), "capture.project_after")
    path = require_text(binding.get("projectPath"), "capture.binding.projectPath")
    paths = [project.get("path"), before.get("Path"), after.get("Path")]
    if any(not isinstance(candidate, str) or normalize_saved_path(candidate) != normalize_saved_path(path)
           for candidate in paths):
        raise ValueError("TIA 项目和读取会话的路径不一致")
    revision = require_text(before.get("LastModified"), "capture.project_before.LastModified")
    if (revision != after.get("LastModified") or revision != project.get("saved_last_modified_utc")
            or before.get("IsModified") is not False or after.get("IsModified") is not False
            or capture.get("saved_revision_stable") is not True):
        raise ValueError("TIA 读取没有稳定的已保存版本证据")
    pid = binding.get("processId")
    if type(pid) is not int or pid < 1 or (project.get("process_id") not in (None, pid)):
        raise ValueError("TIA 读取会话 PID 不一致")
    version = binding.get("tiaMajorVersion")
    if type(version) is not int or version < 1 or project.get("tia_major_version") not in (None, version):
        raise ValueError("TIA 读取会话主版本不一致")
    return {
        "project_path": path, "saved_revision": revision, "process_id": pid,
        "process_start_utc": require_text(binding.get("processStartUtc"), "capture.binding.processStartUtc"),
        "tia_major_version": version,
        "access_mode": capture.get("access_mode"),
    }


def snapshot_fingerprints(evidence: dict, project: dict, capture: dict) -> dict[str, str]:
    source = require_text(evidence.get("source_ap21"), "snapshot.source_ap21")
    snapshot_path = require_text(evidence.get("snapshot_ap21"), "snapshot.snapshot_ap21")
    if normalize_saved_path(source) != normalize_saved_path(require_text(project.get("path"), "project.path")):
        raise ValueError("快照回执的源工程与 TIA 清单不同")
    declaration = require_object(capture.get("snapshot"), "capture.snapshot")
    if (normalize_saved_path(snapshot_path) != normalize_saved_path(
            require_text(declaration.get("project_path"), "capture.snapshot.project_path"))
            or declaration.get("saved_native_revision") != project.get("saved_last_modified_utc")):
        raise ValueError("快照回执的快照身份或版本与 TIA 清单不同")
    if not evidence.get("source_before_snapshot_destination_and_source_after_hashes_identical"):
        raise ValueError("快照回执缺少源与快照的前后像一致证据")
    files = {}
    for key, details in require_object(evidence.get("files"), "snapshot.files").items():
        details = require_object(details, f"snapshot.files[{key!r}]")
        digest = details.get("sha256_copy")
        if digest != details.get("sha256_before") or digest != details.get("sha256_after"):
            raise ValueError(f"快照文件前后像不同 {key!r}")
        files[key] = digest
    result = validate_fingerprints(files)
    if len(result) != declaration.get("matching_file_count"):
        raise ValueError("快照回执的文件数量与读取证据不同")
    return result


def validate_fingerprints(files: dict) -> dict[str, str]:
    result = {}
    casefolded = set()
    for key, value in require_object(files, "snapshot_files_sha256").items():
        key = require_text(key, "snapshot_files_sha256 key").replace("\\", "/")
        path = PurePosixPath(key)
        if (path.as_posix() != key or path.is_absolute() or ":" in key or ".." in path.parts
                or key.casefold() in casefolded):
            raise ValueError(f"无效或重复的快照相对路径 {key!r}")
        if not SHA256.fullmatch(require_text(value, f"snapshot SHA {key!r}")):
            raise ValueError(f"快照 SHA-256 无效 {key!r}")
        result[key] = value
        casefolded.add(key.casefold())
    matches = [name for name in result if "/" not in name and Path(name).suffix.lower() in {".ap20", ".ap21"}]
    if len(matches) != 1 or any(name not in result for name in CORE_COMPONENTS):
        raise ValueError("快照指纹缺少唯一 .ap20/.ap21、PEData.plf 或 PEData.idx")
    return result


def check_snapshot(path: Path, fingerprints: dict) -> None:
    fingerprints = validate_fingerprints(fingerprints)
    suffix = path.suffix.casefold()
    if suffix not in {".ap20", ".ap21", ".zap21"} or not path.is_file():
        raise ValueError("请指定完整存在的隔离 .ap20/.ap21 工程或 .zap21 归档")
    metadata = next(key for key in fingerprints
                    if "/" not in key and Path(key).suffix.lower() in {".ap20", ".ap21"})
    if suffix == ".zap21":
        try:
            with zipfile.ZipFile(path) as archive:
                entries = archive.namelist()
                declarations = [name for name in entries if "/" not in name
                                and Path(name).suffix.lower() in {".ap20", ".ap21"}]
                if len(declarations) != 1 or any(entries.count(key) != 1 for key in CORE_COMPONENTS):
                    raise ValueError("TIA 归档缺少唯一元数据、PEData.plf 或 PEData.idx")
                actual = {}
                for key, member in [(metadata, declarations[0]), *((key, key) for key in CORE_COMPONENTS)]:
                    with archive.open(member, "r") as handle:
                        actual[key] = hashlib.file_digest(handle, "sha256").hexdigest()
        except zipfile.BadZipFile as exc:
            raise ValueError(f"无效 TIA 归档 {path}") from exc
    else:
        actual = {metadata: sha_file(path)}
        for key in CORE_COMPONENTS:
            component = path.parent / key
            if not component.is_file():
                raise ValueError(f"隔离 TIA 工程缺少 {key}")
            actual[key] = sha_file(component)
    changed = [key for key, digest in actual.items() if digest != fingerprints[key]]
    if changed:
        raise ValueError(f"TIA 工程内容与清单快照不匹配 {changed!r}")


def segment_identity(parts: list) -> tuple:
    identity = []
    for segment in parts:
        if isinstance(segment, str):
            identity.append(require_text(segment, "symbol_parts[]").casefold())
        elif (identity and isinstance(segment, (list, tuple)) and segment
              and all(type(value) is int for value in segment)):
            identity.append(tuple(segment))
        else:
            raise ValueError(f"无效路径段 {segment!r}")
    if not identity:
        raise ValueError("symbol_parts 缺少符号路径")
    return tuple(identity)


def native_kind(datatype: str) -> int | None:
    if datatype in {"BOOL", "BIT"}:
        return 1
    if NARROW_STRING.fullmatch(datatype) or WIDE_STRING.fullmatch(datatype):
        return 3
    if datatype in NUMERIC_TYPES or datatype in VALUE_LIMIT_TYPES:
        return 2
    return None


def normalize_tag(tag: dict) -> tuple[tuple, dict]:
    row = dict(require_object(tag, "tags[]"))
    symbol = require_text(row.get("plc_tag"), "tags[].plc_tag")
    segments = require_list(row.get("symbol_parts"), f"{symbol}.symbol_parts")
    identity = segment_identity(segments)
    row["symbol_parts"] = [list(segment) if isinstance(segment, tuple) else segment for segment in segments]
    kind = require_text(row.get("container_kind"), f"{symbol}.container_kind")
    group = require_text(row.get("gvl"), f"{symbol}.gvl")
    require_text(row.get("source"), f"{symbol}.source")
    datatype = row.get("iec_type") or row.get("declared_datatype")
    datatype = require_text(datatype, f"{symbol}.iec_type").strip().upper() if datatype else ""
    for key in ("size", "db_number", "db_bit_offset"):
        value = row.get(key)
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"{symbol}: {key} 必须为非负整数或 null")
    flags = require_object(row.get("external_flags", {}), f"{symbol}.external_flags")
    if any(value is not None and type(value) is not bool for value in flags.values()):
        raise ValueError(f"{symbol}: 外部权限字段必须是布尔值或 null")
    accessible, visible, writable = (flags.get(key) for key in FLAGS)
    row["external_flags"] = {key: flags.get(key) for key in FLAGS}
    address = row.get("logical_address")
    if address is not None:
        require_text(address, f"{symbol}.logical_address")
    if row.get("array_dimensions") is not None:
        normalized = []
        observed_indexes = set()
        for dimension in require_list(row["array_dimensions"], f"{symbol}.array_dimensions"):
            dimension = require_object(dimension, "array dimension")
            index = dimension.get("part_index")
            bounds = require_list(dimension.get("bounds"), "bounds")
            if (type(index) is not int or not (0 < index < len(segments)) or index in observed_indexes
                    or not isinstance(segments[index], (tuple, list)) or len(bounds) != len(segments[index])):
                raise ValueError(f"{symbol}: 数组上下界与路径索引不匹配")
            for pair, offset in zip(bounds, segments[index], strict=True):
                if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                        or any(type(endpoint) is not int for endpoint in pair) or not pair[0] <= offset <= pair[1]):
                    raise ValueError(f"{symbol}: 数组索引超出原厂上下界")
            observed_indexes.add(index)
            normalized.append({"part_index": index, "bounds": [list(pair) for pair in bounds]})
        row["array_dimensions"] = sorted(normalized, key=lambda item: item["part_index"])
    status, reasons = "eligible", []
    if accessible is False:
        status, reasons = "excluded", ["external_access_denied"]
    elif visible is False:
        status, reasons = "excluded", ["external_visibility_denied"]
    elif datatype in SYSTEM_TYPES or kind == "technology_object":
        status, reasons = "excluded", ["system_or_technology_type"]
    elif str(row.get("section") or "").casefold() in {"temp", "inout"}:
        status, reasons = "excluded", ["non_independent_storage"]
    elif any(isinstance(segment, (list, tuple)) and len(segment) > 3 for segment in segments):
        status, reasons = "pending_validation", ["array_dimensions_exceed_verified_limit"]
    elif datatype in NON_SCALAR_TYPES:
        status, reasons = "pending_validation", ["structured_type_requires_native_leaves"]
    elif native_kind(datatype) is None:
        status, reasons = "pending_validation", ["unsupported_or_unresolved_type"]
    elif datatype in VALUE_LIMIT_TYPES:
        status, reasons = "pending_validation", ["value_range_requires_proof"]
    elif native_kind(datatype) == 3:
        match = NARROW_STRING.fullmatch(datatype) or WIDE_STRING.fullmatch(datatype)
        if match[1] is None or not 1 <= int(match[1]) <= 254:
            status, reasons = "pending_validation", ["string_length_requires_proof"]
        elif row.get("mcgs_kind_verified") is not True:
            status, reasons = "pending_validation", ["string_driver_variant_requires_proof"]
    if status == "eligible" and (accessible is None or visible is None):
        status, reasons = "pending_validation", ["unresolved_external_access"]
    kind_in_source = row.get("mcgs_kind")
    if kind_in_source is not None and (type(kind_in_source) is not int or kind_in_source not in {1, 2, 3}):
        raise ValueError(f"{symbol}: MCGS 类型必须为 1、2、3 或 null")
    # The original IEC inference is preserved; the driver must still verify
    # numeric/type enums and accepted string encodings against its metadata.
    source_kind = row.get("source_mcgs_kind", row.get("mcgs_kind"))
    if source_kind is not None and (type(source_kind) is not int or source_kind not in {1, 2, 3}):
        raise ValueError(f"{symbol}: 原始 MCGS 类型无效")
    row["source_mcgs_kind"] = source_kind
    row["mcgs_kind"] = native_kind(datatype)
    row["support_status"] = status
    row["support_reasons"] = reasons
    row["write_intent_verified"] = False
    row["recommended_access"] = (
        "none" if status == "excluded" else "unknown" if status != "eligible" else "read"
    )
    row["source_external_writable"] = writable
    row["is_input"] = bool(address and address.upper().startswith(("%I", "%E")))
    return (kind.casefold(), group.casefold(), identity), row


def normalize_manifest(data: dict, *, tia_plc: str | None = None,
                       snapshot_evidence: dict | None = None) -> dict:
    """Validate and canonicalize a TIA exporter result without touching its source."""
    data = require_object(data, "TIA 清单")
    schema = data.get("schema")
    driver = data.get("driver_family")
    if schema is None:
        if driver is not None or data.get("schema_version") != 1 or data.get("source") != TIA_SOURCE:
            raise ValueError("无效的旧版 TIA 清单来源")
    elif schema != SCHEMA or driver != DRIVER:
        raise ValueError(f"需要 {SCHEMA} / {DRIVER} 清单")
    stated_hash = data.get("manifest_sha256")
    if stated_hash is not None and stated_hash != sha_bytes(
            canonical_payload({key: value for key, value in data.items() if key != "manifest_sha256"})):
        raise ValueError("TIA 清单 SHA-256 校验失败")

    project = require_object(data.get("project"), "project")
    require_text(project.get("path"), "project.path")
    cpu, source_rows = choose_cpu(data, project, tia_plc)
    capture = require_object(data.get("capture", {}), "capture")
    coverage = require_object(data.get("coverage", {}), "coverage")
    observed = stable_capture(project, capture)
    provenance = dict(require_object(data.get("provenance", {}), "provenance"))
    if observed:
        provenance["tia_openness"] = observed
    if snapshot_evidence is not None:
        hashes = snapshot_fingerprints(snapshot_evidence, project, capture)
        prior = provenance.get("snapshot_files_sha256")
        if prior is not None and validate_fingerprints(prior) != hashes:
            raise ValueError("清单与快照回执的文件指纹不同")
        provenance["snapshot_files_sha256"] = hashes
        provenance["snapshot_evidence_sha256"] = sha_bytes(canonical_payload(snapshot_evidence))
    elif "snapshot_files_sha256" in provenance:
        provenance["snapshot_files_sha256"] = validate_fingerprints(provenance["snapshot_files_sha256"])

    identities = {}
    seen_source_paths = Counter()
    for source_row in source_rows:
        identity, row = normalize_tag(source_row)
        if identity in identities and identities[identity] != row:
            raise ValueError(f"TIA 命名、地址、类型或权限冲突 {row['plc_tag']!r}")
        if identity not in identities:
            seen_source_paths[row["plc_tag"].casefold()] += 1
        identities[identity] = row
    tags = [identities[key] for key in sorted(identities, key=canonical_payload)]
    issues = require_list(coverage.get("unresolved", []), "coverage.unresolved")
    if schema is None:
        warnings = list(issues)
    else:
        warnings = list(require_list(data.get("warnings", []), "warnings"))
    existing_warnings = {canonical_payload(item) for item in warnings}
    for name, count in sorted(seen_source_paths.items()):
        if count > 1:
            item = {"code": "symbol_text_requires_container_identity", "symbol": name, "count": count}
            if canonical_payload(item) not in existing_warnings:
                warnings.append(item)
    counts = Counter(tag["support_status"] for tag in tags)
    summary = dict(require_object(data.get("summary", {}), "summary"))
    summary.update({
        "tag_count": len(tags), "flat_tag_count": len(tags),
        "support_counts": dict(counts),
        "by_container_kind": dict(Counter(tag["container_kind"] for tag in tags)),
    })
    result = {
        "schema": SCHEMA, "schema_version": 1, "driver_family": DRIVER,
        "source": require_text(data.get("source"), "source"),
        "project": dict(project),
        "plc": {**{key: value for key, value in cpu.items() if key != "tags"}, "selector": cpu_name(cpu)},
        "provenance": provenance, "capture": capture, "tags": tags,
        "containers": require_list(data.get("containers", []), "containers"),
        "types": require_list(data.get("types", []), "types"),
        "constants": require_list(data.get("constants", []), "constants"),
        "unsupported": [
            {"plc_tag": tag["plc_tag"], "symbol_parts": tag["symbol_parts"],
             "source": tag["source"], "container_kind": tag["container_kind"], "gvl": tag["gvl"],
             "status": tag["support_status"], "reasons": tag["support_reasons"]}
            for tag in tags if tag["support_status"] != "eligible"
        ],
        "warnings": warnings, "coverage": coverage, "summary": summary,
    }
    result["manifest_sha256"] = sha_bytes(canonical_payload(result))
    return result


def load_manifest(path: Path | str, *, tia_plc: str | None = None,
                  tia_project: Path | str | None = None,
                  snapshot_evidence: Path | str | None = None) -> dict:
    data = read_json(Path(path))
    evidence = read_json(Path(snapshot_evidence)) if snapshot_evidence is not None else None
    result = normalize_manifest(data, tia_plc=tia_plc, snapshot_evidence=evidence)
    if tia_project is not None:
        fingerprints = result["provenance"].get("snapshot_files_sha256")
        if not fingerprints:
            raise ValueError("校验 --tia-project 需要清单内快照指纹或 --tia-snapshot-evidence")
        check_snapshot(Path(tia_project), fingerprints)
    return result


def build_native_manifest(raw_root: Path, *, tia_plc: str | None = None,
                          tia_project: Path | None = None,
                          snapshot_evidence: Path | None = None) -> dict:
    raw_root = raw_root.resolve()
    capture_path = raw_root / "capture_evidence.json"
    if not capture_path.is_file():
        raise ValueError("原生 XML 导出目录需要 capture_evidence.json")
    capture = read_json(capture_path)
    binding = require_object(capture.get("binding"), "capture.binding")
    before = require_object(capture.get("project_before"), "capture.project_before")
    name = capture.get("software_selector") or binding.get("softwarePath")
    if name and tia_plc and name.casefold() != tia_plc.casefold():
        raise ValueError("读取回执的 PLC 与 --tia-plc 不符")
    name = require_text(name or tia_plc, "原生导出 PLC 选择器")
    project = {
        "name": binding.get("projectName"),
        "path": binding.get("projectPath"),
        "device_name": name, "app_name": name,
        "process_id": binding.get("processId"),
        "tia_major_version": binding.get("tiaMajorVersion"),
        "saved_last_modified_utc": before.get("LastModified"),
    }
    data = build_manifest(raw_root, project=project, capture=capture)
    evidence = read_json(snapshot_evidence) if snapshot_evidence is not None else None
    result = normalize_manifest(data, tia_plc=tia_plc, snapshot_evidence=evidence)
    if tia_project is not None:
        fingerprints = result["provenance"].get("snapshot_files_sha256")
        if not fingerprints:
            raise ValueError("当前原生导出需要 --tia-snapshot-evidence 核对隔离工程")
        check_snapshot(tia_project, fingerprints)
    return result


def write_manifest(path: Path | str, manifest: dict) -> None:
    """Write a new canonical JSON file, failing if the destination already exists."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    body = canonical_payload(manifest) + b"\n"
    with target.open("xb") as handle:
        handle.write(body)


def add_source_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--tia-project", type=Path, help="用快照指纹核对隔离 TIA 工程")
    parser.add_argument("--tia-plc", help="选择唯一 PLC 或核对已选 PLC")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--tia-tags-manifest", type=Path, help="已保存的 TIA 清单")
    sources.add_argument("--tia-raw", "--from-raw", type=Path, help="带读取回执的原厂 SimaticML 导出目录")
    parser.add_argument("--tia-snapshot-evidence", type=Path, help="只读快照回执，附加存储文件 SHA-256")


def run_export(args) -> int:
    source = args.tia_tags_manifest
    if source is None and args.tia_raw is None and args.tia_project is not None:
        project = args.tia_project
        companions = [project.with_suffix(".tags.json"), project.parent / "tia_tags_manifest.json"]
        existing = [path for path in companions if path.is_file()]
        if len(existing) != 1:
            raise ValueError("需要唯一的同工程 detached 清单，或显式 --tia-tags-manifest / --tia-raw")
        source = existing[0]
    if source is not None:
        result = load_manifest(source, tia_plc=args.tia_plc, tia_project=args.tia_project,
                               snapshot_evidence=args.tia_snapshot_evidence)
    elif args.tia_raw is not None:
        result = build_native_manifest(args.tia_raw, tia_plc=args.tia_plc, tia_project=args.tia_project,
                                       snapshot_evidence=args.tia_snapshot_evidence)
    else:
        raise ValueError("Siemens 导出需要 --tia-tags-manifest、--tia-raw 或带 detached 清单的 --tia-project")
    target = Path(args.manifest_out) if args.manifest_out else Path(args.out_dir) / "plc_tags_manifest.json"
    if args.tia_project is not None and target.resolve().is_relative_to(args.tia_project.resolve().parent):
        raise ValueError("清单输出必须位于 TIA 工程目录之外")
    if args.tia_raw is not None and target.resolve().is_relative_to(args.tia_raw.resolve()):
        raise ValueError("清单输出必须位于只读原厂导出目录之外")
    write_manifest(target, result)
    print(json.dumps({
        "schema": SCHEMA,
        "driver_family": DRIVER,
        "manifest": str(target.resolve()),
        "manifest_sha256": result["manifest_sha256"],
        "tag_count": len(result["tags"]),
        "read_only_source": True,
    }, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_source_arguments(parser)
    parser.add_argument("--out-dir", default=".")
    parser.add_argument("--manifest-out")
    args = parser.parse_args(argv)
    try:
        return run_export(args)
    except (ValueError, OSError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
