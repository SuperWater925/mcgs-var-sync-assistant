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
import ntpath
from pathlib import Path, PurePosixPath
import re
from typing import Any
import zipfile

from tia_manifest_model import FLAGS, IEC_ALIASES, build_manifest

SCHEMA = "mcgs-plc-tags/v1"
DRIVER = "siemens-s7plus"
TIA_SOURCE = "tia-openness-native-simaticml-read-only"
TIA_FILE = re.compile(r"^\.(?:ap|als|ams|zap)\d+(?:_\d+)?$", re.I)
CORE_COMPONENTS = ("System/PEData.plf", "System/PEData.idx")
SHA256 = re.compile(r"[0-9a-f]{64}", re.I)
NARROW_STRING = re.compile(r"STRING(?:\s*\[\s*(\d+)\s*\])?", re.I)
WIDE_STRING = re.compile(r"WSTRING(?:\s*\[\s*(\d+)\s*\])?", re.I)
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
    "LREAL", "TIME", "TOD", "TIME_OF_DAY", "DATE", "S5TIME", "DT", "LTOD", "DATE_AND_TIME", "LTIME_OF_DAY", "LDATE_AND_TIME",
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
    # Compare the saved spelling without accessing a live project/network share.
    path = ntpath.normcase(ntpath.normpath(value))
    if path.startswith("\\\\?\\unc\\"):
        return "\\\\" + path[8:]
    return path.removeprefix("\\\\?\\")


def cpu_name(cpu: dict) -> str:
    return require_text(cpu.get("selector") or cpu.get("name") or cpu.get("cpu_name") or cpu.get("plc_name")
                        or cpu.get("qualified_name") or cpu.get("software_name"), "TIA PLC selector")


def _station_cpu(cpu):
    device = cpu.get("device_name")
    if not device:
        return None
    name = cpu.get("plc_name") or cpu.get("software_name") or cpu_name(cpu)
    device = require_text(device, "device_name")
    if name.casefold() == device.casefold() and not cpu.get("qualified_name"):
        return None
    if name.casefold().startswith(device.casefold() + "/"):
        return name
    return device + "/" + name


def _matches_cpu(cpu, selector):
    if not selector:
        return True
    names = (cpu_name(cpu), cpu.get("name"), cpu.get("plc_name"), cpu.get("software_name"),
             cpu.get("qualified_name"), _station_cpu(cpu))
    keys = {name.casefold() for name in names if name}
    key = selector.casefold()
    if key in keys or key == (cpu.get("device_name") or "").casefold():
        return True
    qualified = {name for name in keys if "/" in name}
    if "/" in key:
        return not qualified and key.rsplit("/", 1)[1] in keys
    return any(key in name.rsplit("/", 1) for name in qualified)


def choose_cpu(data: dict, project: dict, selector: str | None) -> tuple[dict, list]:
    if "plcs" in data:
        cpus = [dict(require_object(row, "plcs[]")) for row in require_list(data["plcs"], "plcs")]
        counts = Counter(cpu_name(c).casefold() for c in cpus)
        for cpu in cpus:
            name = cpu_name(cpu)
            if counts[name.casefold()] > 1 and (qualified := _station_cpu(cpu)):
                cpu.setdefault("plc_name", name)
                cpu.update(name=qualified, selector=qualified)
        available = [cpu_name(cpu) for cpu in cpus]
        if len(cpus) != 1 and not selector:
            raise ValueError(f"TIA 清单包含多个 PLC，需要 --tia-plc，可用 {available!r}")
        selected = [cpu for cpu in cpus if _matches_cpu(cpu, selector)]
        if len(selected) != 1:
            raise ValueError(f"无法唯一选择 PLC {selector!r}（选择器不存在或不唯一），可用 {available!r}")
        cpu = selected[0]
        return cpu, require_list(cpu.get("tags"), "plcs[].tags")
    if "plc" in data:
        cpu = require_object(data["plc"], "plc")
    else:
        name = require_text(project.get("cpu_name") or project.get("plc_name") or project.get("device_name")
                            or project.get("app_name"), "project.device_name")
        cpu = {"name": name, "selector": name}
        if project.get("plc_name") or project.get("cpu_name"):
            cpu.update({k: project[k] for k in ("device_name", "plc_name") if project.get(k)})
    if not _matches_cpu(cpu, selector):
        raise ValueError(f"清单实际 PLC 为 {cpu_name(cpu)!r}，与请求 {selector!r} 不符")
    return cpu, require_list(data.get("tags"), "tags")


_CATALOG_FAILURE = re.compile(
    r"\bunnamed\s+[\w. -]+\s+in\s+|"
    r"^\s*software units?\s*:|(?:failed|unable) to (?:list|read|enumerate) (?:software units?|catalog|inventory)|"
    r"access (?:is )?denied|unauthori[sz]ed|insufficient (?:access|permissions?|rights)|"
    r"permission denied|TIA_ACCESS_DENIED|拒绝访问|访问被拒|权限不足|无权访问|"
    r"(?:software units?|block groups?|tag tables?|plc data types?|catalog|inventory)"
    r".{0,100}(?:failed|cannot|unavailable|error|denied)", re.I)


def catalog_incomplete(data: dict, *, collector=False) -> bool:
    """Legacy exporters sometimes recorded failed enumeration only in warnings."""
    capture = data.get("capture") or {}
    if collector and capture.get("complete") is not True:
        return True
    for evidence in (data, capture):
        if ("complete" in evidence and evidence["complete"] is not True
                or any(evidence.get(key) for key in ("catalog_errors", "incomplete_reasons",
                                                     "skipped_blocks"))):
            return True
    # Normalization merges coverage issues into warnings. Evaluate the same
    # evidence on the first read and on subsequent reads of the canonical JSON.
    for warnings in (data.get("warnings"), capture.get("warnings"), (data.get("coverage") or {}).get("unresolved")):
        if warnings is None:
            continue
        if not isinstance(warnings, list):
            return True
        for warning in warnings:
            code = warning.get("code") if isinstance(warning, dict) else None
            if (code in ("skipped_block", "capture_inventory_disagrees", "capture_file_count_disagrees", "catalog_error")
                    or _CATALOG_FAILURE.search(str(warning))):
                return True
    return False


def collector_preview(data: dict) -> bool:
    capture, project = data.get("capture") or {}, data.get("project") or {}
    mode = data.get("access_mode")
    return (mode not in ("attach", "headless") or capture.get("saved_revision_stable") is not True
            or capture.get("save_state_known") is not True or capture.get("preview_only") is not False
            or data.get("preview_only", False) is not False
            or project.get("is_modified") is not False
            or catalog_incomplete(data, collector=True))


def _preview_evidence(data: dict) -> bool:
    capture = require_object(data.get("capture", {}), "capture")
    project = require_object(data.get("project", {}), "project")
    # Only the old binding format without an explicit mode uses stable_capture
    # alone. A live mode needs both save-state fields even with a binding.
    explicit_mode = "access_mode" in data or "access_mode" in capture
    if explicit_mode or (not capture.get("binding")
                         and ("save_state_known" in capture or "saved_revision_stable" in capture)):
        mode = capture.get("access_mode", data.get("access_mode"))
        if data.get("access_mode", mode) != mode or collector_preview(dict(data, access_mode=mode)):
            return True
    for evidence in (data, capture, project):
        if (evidence.get("preview_only", False) is not False
                or evidence.get("partial_export", False) is not False
                or evidence.get("save_state_known", True) is not True
                or evidence.get("saved_revision_stable", True) is not True):
            return True
    if project.get("is_modified", False) is not False:
        return True
    for key in ("project_before", "project_after"):
        observed = capture.get(key) or {}
        if observed.get("IsModified", False) is not False or observed.get("is_modified", False) is not False:
            return True
    return catalog_incomplete(data)


def manifest_preview(data: dict) -> bool:
    """Preserve negative evidence even when selection later uses only native paths."""
    if _preview_evidence(data) or _preview_evidence(require_object(data.get("plc", {}), "plc")):
        return True
    return any(_preview_evidence(row) for row in data.get("tags", ()) if isinstance(row, dict))


def require_writable_manifest(manifest: dict | None) -> None:
    if manifest is not None and manifest_preview(manifest):
        raise ValueError("TIA 清单仅供预览或采集不完整，禁止生成写入补丁或提交工程")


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
            or before.get("IsModified") != after.get("IsModified")
            or (before.get("IsModified") is True and capture.get("preview_only") is not True)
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


def _snapshot_path(evidence, prefix):
    # Older evidence named path fields after the extension of the input.
    values = [require_text(value, f"snapshot.{key}") for key, value in evidence.items()
              if re.fullmatch(prefix + r"_(?:project(?:_path)?|path|(?:ap|ams|als|zap)\d+(?:_\d+)?)", key, re.I)]
    if len({normalize_saved_path(value) for value in values}) != 1:
        raise ValueError(f"快照回执的 {prefix} 工程路径缺失或不一致")
    return values[0]


def snapshot_fingerprints(evidence: dict, project: dict, capture: dict) -> dict[str, str]:
    source = _snapshot_path(evidence, "source")
    snapshot_path = _snapshot_path(evidence, "snapshot")
    if normalize_saved_path(source) != normalize_saved_path(require_text(project.get("path"), "project.path")):
        raise ValueError("快照回执的源工程与 TIA 清单不同")
    declaration = require_object(capture.get("snapshot"), "capture.snapshot")
    if (normalize_saved_path(snapshot_path) != normalize_saved_path(
            require_text(declaration.get("project_path"), "capture.snapshot.project_path"))
            or declaration.get("saved_native_revision") != project.get("saved_last_modified_utc")):
        raise ValueError("快照回执的快照身份或版本与 TIA 清单不同")
    if evidence.get("source_before_snapshot_destination_and_source_after_hashes_identical") is not True:
        raise ValueError("快照回执缺少源与快照的前后像一致证据")
    files = {}
    for key, details in require_object(evidence.get("files"), "snapshot.files").items():
        details = require_object(details, f"snapshot.files[{key!r}]")
        digest = require_text(details.get("sha256_copy"), "sha256_copy").lower()
        if any(require_text(details.get(key), key).lower() != digest for key in ("sha256_before", "sha256_after")):
            raise ValueError(f"快照文件前后像不同 {key!r}")
        files[key] = digest
    result = validate_fingerprints(files)
    if "matching_file_count" in declaration and len(result) != declaration["matching_file_count"]:
        raise ValueError("快照回执的文件数量与读取证据不同")
    return result


def validate_fingerprints(files: dict) -> dict[str, str]:
    result = {}
    casefolded = set()
    for key, value in require_object(files, "snapshot_files_sha256").items():
        key = require_text(key, "snapshot_files_sha256 key").replace("\\", "/")
        path = PurePosixPath(key)
        if (not path.parts or path.as_posix() != key or path.is_absolute() or ":" in key or ".." in path.parts
                or key.casefold() in casefolded):
            raise ValueError(f"无效或重复的快照相对路径 {key!r}")
        if not SHA256.fullmatch(require_text(value, f"snapshot SHA {key!r}")):
            raise ValueError(f"快照 SHA-256 无效 {key!r}")
        result[key] = value.lower()
        casefolded.add(key.casefold())
    matches = [name for name in result if "/" not in name and TIA_FILE.fullmatch(Path(name).suffix)]
    if len(matches) != 1:
        raise ValueError("快照指纹缺少唯一的 TIA 工程标识文件")
    return result


def check_snapshot(path: Path, fingerprints: dict) -> None:
    fingerprints = validate_fingerprints(fingerprints)
    suffix = path.suffix.casefold()
    if not TIA_FILE.fullmatch(suffix) or not path.is_file():
        raise ValueError("请指定完整存在的隔离 TIA 工程或 TIA 归档")
    metadata = next(key for key in fingerprints
                    if "/" not in key and TIA_FILE.fullmatch(Path(key).suffix))
    components = [k for k in fingerprints if k != metadata]
    if suffix.startswith(".zap") and not Path(metadata).suffix.casefold().startswith(".zap"):
        try:
            with zipfile.ZipFile(path) as archive:
                entries = {}
                for item in archive.infolist():
                    if item.is_dir():
                        continue
                    key = item.filename.replace("\\", "/").casefold()
                    if key in entries or ":" in key or key.startswith("/") or ".." in key.split("/"):
                        raise ValueError("TIA 归档路径不安全或重复")
                    entries[key] = item
                declarations = [name for name in entries if TIA_FILE.fullmatch(Path(name).suffix)
                                and not Path(name).suffix.startswith(".zap")]
                if len(declarations) != 1:
                    raise ValueError("TIA 归档缺少唯一的工程元数据")
                marker = declarations[0]
                base = PurePosixPath(marker).parent
                # Check membership as well as the bytes of listed files. Only
                # storage next to this marker belongs to the selected project.
                storage = re.compile(r"system/pedata[^/:]*\.(?:plf|idx)")
                expected = {(base / key.casefold()).as_posix() for key in components if storage.fullmatch(key.casefold())}
                prefix = "" if base == PurePosixPath(".") else base.as_posix() + "/"
                present = {key for key in entries if key.startswith(prefix) and storage.fullmatch(key[len(prefix):])}
                if expected != present:
                    raise ValueError("TIA 归档 PEData 文件集合与清单快照不匹配")
                actual = {}
                for key in fingerprints:
                    member = marker if key == metadata else (base / key).as_posix().casefold()
                    if member not in entries:
                        raise ValueError(f"TIA 归档缺少 {key}")
                    with archive.open(entries[member], "r") as handle:
                        actual[key] = hashlib.file_digest(handle, "sha256").hexdigest()
        except zipfile.BadZipFile as exc:
            raise ValueError(f"无效 TIA 归档 {path}") from exc
    else:
        actual = {metadata: sha_file(path)}
        for key in components:
            component = (path.parent / key).resolve()
            if not component.is_relative_to(path.parent.resolve()) or not component.is_file():
                raise ValueError(f"隔离 TIA 工程缺少 {key} 或超出快照目录")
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
    if datatype in {"CHAR", "WCHAR"} or NARROW_STRING.fullmatch(datatype) or WIDE_STRING.fullmatch(datatype):
        return 3
    if datatype in NUMERIC_TYPES or datatype in VALUE_LIMIT_TYPES:
        return 2
    return None


def _external_flags(row, symbol):
    flags = {**dict.fromkeys(FLAGS), **require_object(row.get("external_flags", {}), f"{symbol}.external_flags")}
    evidence = require_object(row.get("external_flag_evidence", {}), f"{symbol}.external_flag_evidence")
    for key in FLAGS:
        values = [flags[key]]
        # Detached manifests can carry a leaf flag alongside the original
        # ancestor chain. Only unanimous, explicit grants permit promotion.
        for entry in require_list(evidence.get(key, []), f"{symbol}.{key}"):
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                raise ValueError(f"{symbol}: 外部权限证据格式错误")
            values.append(entry[1])
        if any(value is not None and type(value) is not bool for value in values):
            raise ValueError(f"{symbol}: 外部权限字段必须是布尔值或 null")
        flags[key] = False if False in values else None if None in values else True
    return flags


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
    datatype = IEC_ALIASES.get(datatype, datatype)
    row["iec_type"] = datatype
    for key in ("size", "db_number", "db_bit_offset"):
        value = row.get(key)
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"{symbol}: {key} 必须为非负整数或 null")
    flags = row["external_flags"] = _external_flags(row, symbol)
    accessible, visible, writable = (flags.get(key) for key in FLAGS)
    address = row.get("logical_address")
    if address is not None:
        require_text(address, f"{symbol}.logical_address")
    root_address = row.get("root_logical_address")
    if root_address is not None:
        require_text(root_address, f"{symbol}.root_logical_address")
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
    elif datatype in SYSTEM_TYPES or kind.casefold() in ("technology_object", "technological_object"):
        status, reasons = "excluded", ["system_or_technology_type"]
    elif row.get("ambiguous_tag"):
        status, reasons = "pending_validation", ["symbol_text_ambiguous"]
    elif str(row.get("section") or "").casefold() in {"temp", "inout"}:
        status, reasons = "excluded", ["non_independent_storage"]
    elif any(isinstance(segment, (list, tuple)) and len(segment) > 6 for segment in segments):
        status, reasons = "pending_validation", ["array_dimensions_exceed_verified_limit"]
    elif datatype in NON_SCALAR_TYPES:
        status, reasons = "pending_validation", ["structured_type_requires_native_leaves"]
    elif native_kind(datatype) is None:
        status, reasons = "pending_validation", ["unsupported_or_unresolved_type"]
    elif match := NARROW_STRING.fullmatch(datatype) or WIDE_STRING.fullmatch(datatype):
        length = int(match[1] or 254)
        if not 1 <= length <= (16382 if datatype.startswith("W") else 254):
            status, reasons = "pending_validation", ["invalid_string_length"]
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
    is_input = (row.get("is_input") is True or str(row.get("address_area") or "").upper() in ("I", "E")
                or any(re.fullmatch(r"%?[IE][XBWDL]?\d*(?:\.\d+)?(?::P)?", (value or "").strip(), re.I)
                       for value in (address, root_address)))
    row["recommended_access"] = (
        "none" if status == "excluded" else "unknown" if status != "eligible" else
        "readwrite" if accessible is True and writable is True and not is_input else "read"
    )
    row["source_external_writable"] = writable
    row["is_input"] = is_input
    return ((row.get("unit_name") or "").casefold(), kind.casefold(), group.casefold(), identity,
            (row.get("tag_selector") or "").casefold()), row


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
    capture = dict(require_object(data.get("capture", {}), "capture"))
    coverage = require_object(data.get("coverage", {}), "coverage")
    if "is_modified" in project and project["is_modified"] is None:
        capture["save_state_known"] = False
    if "access_mode" in data:
        capture.setdefault("access_mode", data["access_mode"])
    if manifest_preview(dict(data, plc=cpu, tags=source_rows)):
        capture["preview_only"] = True
    if catalog_incomplete(data):
        capture["complete"] = False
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
    for key in ("snapshot_files_sha256", "tia_snapshot_files_sha256"):
        if key in provenance:
            provenance[key] = validate_fingerprints(provenance[key])
    if ("tia_snapshot_files_sha256" in provenance and "snapshot_files_sha256" in provenance
            and provenance["tia_snapshot_files_sha256"] != provenance["snapshot_files_sha256"]):
        raise ValueError("TIA 清单中的两组快照指纹不一致")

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
    warnings = []
    existing_warnings = set()
    for item in [*issues, *require_list(data.get("warnings", []), "warnings")]:
        key = canonical_payload(item)
        if key not in existing_warnings:
            warnings.append(item)
            existing_warnings.add(key)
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


def explicit_selection(data, *, tia_plc=None):
    """Keep symbolic rows and their authority together. Only bare paths are selectors."""
    document = data if isinstance(data, dict) else {"tags": data}
    require_writable_manifest(document)
    if "project" in document or "manifest_sha256" in document or "plcs" in document:
        document = normalize_manifest(document, tia_plc=tia_plc)
        require_writable_manifest(document)
    tags = require_list(document.get("tags"), "Siemens explicit tags")
    plain = not (set(document) - {"tags", "metadata"} or document.get("metadata"))
    if not tags and plain:
        return []
    if all(isinstance(row, dict) and row.get("symbol_parts") for row in tags):
        if document.get("schema", SCHEMA) != SCHEMA or document.get("driver_family", DRIVER) != DRIVER:
            raise ValueError("Wrong schema or driver in Siemens selection")
        plc = require_object(document.get("plc", {}), "plc")
        if plc and not _matches_cpu(plc, tia_plc):
            raise ValueError("Selected Siemens manifest and requested CPU differ")
        proof = require_object(document.get("provenance", {}), "provenance")
        if "aglink_cache_sha256" in proof and not SHA256.fullmatch(str(proof["aglink_cache_sha256"])):
            raise ValueError("Invalid AGLink cache fingerprint")
        for key in ("snapshot_files_sha256", "tia_snapshot_files_sha256"):
            if key in proof:
                validate_fingerprints(proof[key])
        if ("snapshot_files_sha256" in proof and "tia_snapshot_files_sha256" in proof
                and proof["snapshot_files_sha256"] != proof["tia_snapshot_files_sha256"]):
            raise ValueError("Conflicting Siemens snapshot evidence")
        for row in tags:
            _external_flags(row, "Siemens selection")
            if "rw_dir" in row and (type(row["rw_dir"]) is not int or row["rw_dir"] not in (0, 1, 2)):
                raise ValueError("Invalid Siemens selection direction")
        # Older symbolic exports lack the envelope but still carry permissions.
        return dict(document, schema=SCHEMA, driver_family=DRIVER)
    if not plain:
        raise ValueError("A Siemens manifest requires structured symbol_parts for every selected tag")
    fields = {"tag", "path", "plc_tag", "var_name", "hmi_name", "rw_dir"}
    seen = set()
    for item in tags:
        row = {"tag": item} if isinstance(item, str) else require_object(item, "Siemens selection row")
        if set(row) - fields:
            raise ValueError("Cannot discard Siemens tag evidence or mix native paths and symbol_parts")
        paths = [require_text(row[key], key) for key in ("tag", "plc_tag", "path") if key in row]
        if len(set(paths)) != 1 or paths[0] in seen:
            raise ValueError("Missing, ambiguous or duplicate Siemens selection path")
        seen.add(paths[0])
    return tags


def read_explicit_selection(path, *, tia_plc=None):
    raw = Path(path).read_bytes()
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object, parse_constant=invalid_constant)
    return explicit_selection(data, tia_plc=tia_plc), sha_bytes(raw)


def load_manifest(path: Path | str, *, tia_plc: str | None = None,
                  tia_project: Path | str | None = None,
                  snapshot_evidence: Path | str | None = None) -> dict:
    data = read_json(Path(path))
    evidence = read_json(Path(snapshot_evidence)) if snapshot_evidence is not None else None
    result = normalize_manifest(data, tia_plc=tia_plc, snapshot_evidence=evidence)
    if tia_project is not None:
        fingerprints = (result["provenance"].get("snapshot_files_sha256") or
                        result["provenance"].get("tia_snapshot_files_sha256"))
        if not fingerprints:
            raise ValueError("校验 --tia-project 需要清单内快照指纹或 --tia-snapshot-evidence")
        check_snapshot(Path(tia_project), fingerprints)
    return result


def build_native_manifest(raw_root: Path, *, tia_plc: str | None = None,
                          tia_project: Path | None = None,
                          snapshot_evidence: Path | None = None) -> dict:
    raw_root = raw_root.resolve()
    capture_path = raw_root / "capture_evidence.json"
    collector_path = raw_root / "collector_receipt.json"
    if collector_path.is_file():
        receipt = read_json(collector_path)
        if (receipt.get("schema") != "tia-openness-collector/v1" or receipt.get("command") != "export"
                or receipt.get("ok") is not True):
            raise ValueError("不是有效的博图采集器导出回执")
        project = dict(require_object(receipt.get("project"), "project"))
        capture = dict(require_object(receipt.get("capture"), "capture"))
        if capture.get("saved_revision_stable") is not True:
            raise ValueError("TIA 采集版本不稳定")
        for key in ("project_before", "project_after"):
            observed = require_object(receipt.get(key, project), key)
            if (normalize_saved_path(require_text(observed.get("path"), key + ".path")) !=
                    normalize_saved_path(require_text(project.get("path"), "project.path"))
                    or any(project.get(k) != observed.get(k)
                           for k in ("is_modified", "saved_last_modified_utc", "process_id"))):
                raise ValueError(f"采集回执的 {key} 与项目不一致")
        if receipt.get("access_mode") in ("attach", "headless"):
            capture["access_mode"] = receipt["access_mode"]
        if project.get("is_modified") is None:
            capture["save_state_known"] = False
        if collector_preview(receipt):
            capture["preview_only"] = True
        if catalog_incomplete(receipt, collector=True):
            capture["complete"] = False
        if receipt.get("skipped_blocks"):
            capture.update(complete=False, skipped_blocks=receipt["skipped_blocks"])
        name = require_text(receipt.get("cpu_name"), "cpu_name")
        index = require_object(receipt.get("cache_index"), "cache_index")
        data = build_manifest(raw_root, project=project, capture=capture, index=index)
        data["plc"] = {"name": name, **{k: receipt[k] for k in ("plc_name", "device_name") if receipt.get(k)}}
        data["warnings"] = [*receipt.get("warnings", []),
                            *({"code": "skipped_block", "detail": b} for b in receipt.get("skipped_blocks", []))]
    elif capture_path.is_file():
        capture = read_json(capture_path)
        binding = require_object(capture.get("binding"), "capture.binding")
        before = require_object(capture.get("project_before"), "capture.project_before")
        name = capture.get("software_selector") or binding.get("softwarePath")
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
    else:
        # Detached XML carries no live process or snapshot attestation.
        name = tia_plc or raw_root.name
        project = dict(path=str(raw_root), name=raw_root.name, device_name=name, app_name=name)
        data = build_manifest(raw_root, project=project, capture={})
        if not any(data["coverage"]["files"].values()):
            raise ValueError("未找到可识别的 SimaticML 导出")
        data["warnings"] = [{"code": "detached_xml"}]
    evidence = read_json(snapshot_evidence) if snapshot_evidence is not None else None
    result = normalize_manifest(data, tia_plc=tia_plc, snapshot_evidence=evidence)
    if tia_project is not None:
        fingerprints = (result["provenance"].get("snapshot_files_sha256") or
                        result["provenance"].get("tia_snapshot_files_sha256"))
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
    sources.add_argument("--tia-raw", "--from-raw", type=Path, help="原厂 SimaticML 导出文件或目录")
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
