"""TIA Openness collector v1 client and detached SimaticML source adapter."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from time import monotonic

from engine.core.errors import TiaCollectorError, report_tia_error, subprocess_error, user_message
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig, CanonicalTagIR
from .base import IPlcSourceAdapter, PlcCapabilities
from .simaticml import SimaticML, _skill
from .tia_daemon import SCHEMA, TiaDaemonClient, _default_collector

_TIA_SUFFIX = re.compile(r"^\.(?:ap|als|ams|zap)([0-9]+)(?:_([0-9]+))?$", re.I)


def tia_version_key(suffix):
    match = _TIA_SUFFIX.fullmatch(str(suffix))
    if not match:
        return None
    major, minor = int(match[1]), int(match[2] or 0)
    return f"{major}.{minor}" if minor else "14sp1" if major == 14 else str(major)


class _TiaFormats(tuple):
    """Glob hints for pickers, dynamic suffix matching for actual projects."""
    def __contains__(self, suffix):
        return tia_version_key(suffix) is not None

    def get(self, suffix, default=None):
        return tia_version_key(suffix) or default


TIA_VERSIONS = _TiaFormats((".ap*", ".als*", ".ams*", ".zap*"))


def check_tia_version(path, project, *, require_major=False):
    suffix = Path(path).suffix
    key = tia_version_key(suffix)
    major = str(int(_TIA_SUFFIX.fullmatch(suffix)[1])) if key else None
    if (key is None or project.get("tia_version_key", key) != key
            or ((require_major or "tia_major_version" in project)
                and str(project.get("tia_major_version")) != major)):
        raise ValueError("TIA 工程扩展名与采集版本不符，请重新扫描")


_INCONSISTENT = re.compile(
    r"Inconsistent\s+blocks\s+and\s+PLC\s+data\s+types\s*\(UDT\)\s+cannot\s+be\s+exported\b", re.I)


def _compile_hint(detail: str, block_name=None) -> str:
    # IncrementalExporter prefixes the Openness exception with the actual
    # block.Name. Do not infer a block from a path in the exception body.
    if not isinstance(block_name, str) or not block_name.strip():
        prefix = re.match(r"^\s*([^:\r\n：]+)[:：]", detail)
        block_name = prefix[1] if prefix and not _INCONSISTENT.search(prefix[1]) else ""
    name = block_name.strip().strip("\"'")
    subject = f"博图块 {name} " if name else "博图块或 PLC 数据类型（UDT）"
    return f"{subject}尚未编译（不一致状态），请先在博图按 Ctrl+B 编译并 Ctrl+S 保存后再扫描同步"


def _daemon_fields(options):
    # A daemon always prefers an exact attachment. Never imply permission
    # for headless open, even on a reconnect or legacy fallback.
    fields = {}
    args = iter(options)
    for flag in args:
        if flag == "--attach":
            continue
        flag, sep, value = flag.partition("=")
        key = flag.removeprefix("--").replace("-", "_")
        fields[key] = value if sep else (True if flag in ("--allow-headless-open", "--force-full", "--allow-unsaved") else str(next(args)))
    return fields


def _source_path(project: str | Path) -> Path:
    path = Path(os.path.abspath(project))
    return path.resolve()


def _cpu_name(cpu: dict) -> str:
    name = cpu.get("name") if isinstance(cpu, dict) else None
    if not isinstance(name, str) or not name.strip():
        raise ValueError("TIA 探测回执缺少有效 CPU 名称")
    return name


def _check_cpu(receipt, requested):
    """Validate one collector identity and return the strongest verified key."""
    name = receipt.get("cpu_name")
    device, software = receipt.get("device_name"), receipt.get("plc_name")
    supplied = receipt.get("qualified_name")
    if (not name or any(v is not None and (not isinstance(v, str) or v and not v.strip())
                        for v in (name, device, software, supplied, requested))):
        raise ValueError("采集回执中的 CPU 身份无效")
    if device and not software and device.casefold() != name.casefold():
        software = name.rsplit("/", 1)[-1]
    qualified = f"{device}/{software}" if device and software else software
    if supplied and (not qualified or supplied.casefold() != qualified.casefold()):
        raise ValueError("采集回执中的 CPU 限定名与站点身份不一致")
    if software and name.casefold() not in (software.casefold(), qualified.casefold()):
        raise ValueError("采集回执中的 CPU 与站点身份不一致")
    allowed = {s.casefold() for s in (name, device, software, qualified) if s}
    if not software and "/" in name:
        station, short = name.rsplit("/", 1)
        if device and station.casefold() != device.casefold():
            raise ValueError("采集回执中的 CPU 与站点身份不一致")
        allowed.update((station.casefold(), short.casefold()))
    if requested and requested.casefold() not in allowed:
        raise ValueError("采集回执中的 CPU 与绑定不符")
    return qualified or name


def _cpu_summary(cpu: dict) -> dict:
    row = {"name": _cpu_name(cpu)}
    for key in ("device_name", "plc_name", "qualified_name", "warnings", "catalog_errors", "incomplete_reasons"):
        if cpu.get(key):
            row[key] = cpu[key]
    for key in ("db", "tag_table", "udt"):
        inventory = cpu.get(f"{key}_inventory")
        if not isinstance(inventory, list):
            raise ValueError(f"TIA 探测回执缺少 {key}_inventory 数组")
        row[f"{key}_count"] = len(inventory)
    row["summary"] = (f"{row['db_count']} 个 DB · {row['tag_table_count']} 个变量表 · "
                      f"{row['udt_count']} 个 UDT")
    return row


def _validate(receipt: dict, command: str, *, allow_unsaved=False):
    if (not isinstance(receipt, dict) or receipt.get("ok") is not True
            or receipt.get("schema") != SCHEMA or receipt.get("command") != command):
        raise ValueError(f"TIA 采集回执不满足 {SCHEMA} {command} 契约")
    if command == "list-sessions" and not isinstance(receipt.get("sessions"), list):
        raise ValueError("采集回执缺少 sessions")
    if command == "inspect" and not isinstance(receipt.get("cpus"), list):
        raise ValueError("采集回执缺少 cpus")
    if command == "export":
        project, capture = receipt.get("project"), receipt.get("capture")
        if not allow_unsaved and ((isinstance(project, dict) and project.get("is_modified") is True)
                                  or (isinstance(capture, dict) and capture.get("preview_only") is True
                                      and isinstance(project, dict) and not _unknown_save(receipt))):
            raise ValueError(user_message("PROJECT_UNSAVED"))
        # A legacy v1 export may omit the access mode. It remains readable
        # for preview, but cannot establish a saved revision for writing.
        if receipt.get("access_mode") not in (None, "attach", "headless"):
            raise ValueError("TIA 采集回执中的访问模式无效")
        if (not isinstance(capture, dict) or capture.get("saved_revision_stable") is not True
                or not isinstance(project, dict)):
            raise ValueError("TIA 采集期间工程未保存或版本不稳定")
        if any(value is not None and type(value) is not bool for value in
               (project.get("is_modified"), capture.get("preview_only"), capture.get("complete"), capture.get("save_state_known"))):
            raise ValueError("TIA 采集回执中的工程状态无效")
        if not isinstance(project.get("path"), str) or not isinstance(receipt.get("raw_root"), str):
            raise ValueError("采集回执缺少工程路径或 raw_root")
        for name in ("project_before", "project_after"):
            observed = receipt.get(name, project)
            if (not isinstance(observed, dict) or not isinstance(observed.get("path"), str)
                    or os.path.normcase(os.path.normpath(observed.get("path") or "")) !=
                       os.path.normcase(os.path.normpath(project.get("path") or ""))
                    or any(observed.get(field) != project.get(field) for field in
                           ("process_id", "saved_last_modified_utc", "is_modified"))):
                raise ValueError(f"TIA 采集回执 {name} 与项目不一致")
        if (not project.get("path") or not isinstance(receipt.get("cpu_name"), str)
                or not receipt["cpu_name"].strip() or not receipt.get("raw_root")):
            raise ValueError("采集回执缺少工程路径、CPU 或 raw_root")
        if any(not isinstance(receipt.get(k), (str, type(None))) for k in ("plc_name", "device_name", "qualified_name")):
            raise ValueError("采集回执中的 CPU 身份无效")
        if any(not isinstance(receipt.get(k, []), list) for k in ("skipped_blocks", "warnings")):
            raise ValueError("采集回执中的警告或跳过块信息无效")
        index = receipt.get("cache_index")
        if not isinstance(index, dict) or not all(
            isinstance(row, dict) and isinstance(row.get("sha256"), str)
            and isinstance(row.get("name"), str) and row["name"]
            and all(row.get(k) is None or isinstance(row[k], str) for k in ("unit_name", "source_name"))
            for row in index.values()
        ):
            raise ValueError("采集回执缺少有效的 cache_index")


def _save_evidence(receipt):
    """Preserve collector bytes for comparison, then downgrade unknown save state."""
    if receipt and receipt["project"].get("is_modified") is None:
        return dict(receipt, capture=dict(receipt["capture"], save_state_known=False, preview_only=True))
    return receipt


def _unknown_save(receipt):
    return (receipt.get("access_mode") not in ("attach", "headless")
            or receipt.get("capture", {}).get("save_state_known") is not True
            or receipt.get("project", {}).get("is_modified") is None)


def _is_preview(receipt):
    if (receipt.get("schema") == SCHEMA or receipt.get("access_mode") in ("attach", "headless")
            or "saved_revision_stable" in (receipt.get("capture") or {})):
        if receipt.get("access_mode") == "offline":
            receipt = dict(receipt, access_mode=receipt.get("collector_access_mode"))
        return _skill()[1].collector_preview(receipt)
    # Raw XML without a collector receipt and other PLC families have no TIA access mode.
    return bool(receipt.get("preview_only") or (receipt.get("project") or {}).get("is_modified", False) is not False
                or (receipt.get("capture") or {}).get("preview_only"))


def _catalog_incomplete(receipt):
    if not receipt:
        return False
    return _skill()[1].catalog_incomplete(receipt, collector=receipt.get("schema") == SCHEMA)


def _export_warnings(receipt):
    skipped = receipt.get("skipped_blocks", [])
    translated = {}
    for block in skipped:
        if isinstance(block, dict):
            name = block.get("name") or "未知块"
            reason = str(block.get("reason") or "未提供原因")
            original = f"Skipped {block.get('collection')}/{name}: {reason}"
            detail = _compile_hint(reason, name) if _INCONSISTENT.search(reason) else f"{name}（{reason}）"
            translated[original] = f"已跳过无法导出的块 {detail}"
        else:
            translated[str(block)] = f"已跳过无法导出的块 {block}"
    for warning in receipt.get("warnings", []):
        yield translated.pop(warning, warning) if isinstance(warning, str) else warning
    yield from translated.values()
    capture = receipt.get("capture", {})
    for key in ("catalog_errors", "incomplete_reasons"):
        reasons = capture.get(key)
        if reasons:
            for reason in (reasons if isinstance(reasons, list) else [reasons]):
                yield {"code": key, "detail": reason}


class TiaPortalAdapter(IPlcSourceAdapter):
    capabilities = PlcCapabilities(
        platform="tia_portal", project_extensions=TIA_VERSIONS,
        addressing_modes=("symbolic",), live_source="TiaOpennessCollector.exe",
        offline_source="SimaticML raw_root", incremental=True,
    )

    def __init__(self, db: RegistryDB | None = None, cache_root: str | Path | None = None,
                 collector_path: str | Path | None = None, *, daemon: TiaDaemonClient | None = None):
        self.db = db
        self.cache_root = Path(cache_root).resolve() if cache_root is not None else None
        self._collector_path = Path(collector_path).resolve() if collector_path else None
        self.daemon = daemon
        self.last_receipt: dict = {}
        self._xml = SimaticML()

    @property
    def collector_path(self):
        if self._collector_path is None:
            self._collector_path = _default_collector()
        return self._collector_path

    def _invoke(self, command, *options) -> dict:
        # The engine owns a shared pipe. Standalone one-shot invocations and
        # collectors without a daemon use the original, separately checked CLI.
        temp = Path(tempfile.gettempdir()).resolve()
        try:
            if self.daemon is not None and command in ("inspect", "export"):
                reply = self.daemon.request(command, **_daemon_fields(options))
                if reply is not None:
                    return self._response(command, reply, 0 if reply.get("ok") else 1, allow_unsaved="--allow-unsaved" in options)
            with tempfile.TemporaryDirectory(prefix="PlcMcgsSync-TIA-", dir=temp) as cwd:
                result = subprocess.run([str(self.collector_path), command, *map(str, options)],
                                        capture_output=True,
                                        cwd=cwd,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except FileNotFoundError as exc:
            raise FileNotFoundError("未找到 TIA 采集器，请检查本机安装或提供已有 raw_root") from exc
        try:
            if isinstance(result.stderr, bytes):
                try:
                    result.stderr = result.stderr.decode("utf-8")
                except UnicodeDecodeError:
                    result.stderr = result.stderr.decode("gb18030", errors="replace")
            if isinstance(result.stdout, bytes):
                result.stdout = result.stdout.decode("utf-8-sig")
            data = json.loads(result.stdout)
        except UnicodeDecodeError as exc:
            raise RuntimeError(f"TIA 采集器 {command} 的回执编码异常，需要 UTF-8") from exc
        except json.JSONDecodeError as exc:
            raise RuntimeError(subprocess_error(result, stage=f"TIA 采集器 {command}")) from exc
        return self._response(command, data, result.returncode, result.stderr, allow_unsaved="--allow-unsaved" in options)

    @staticmethod
    def _response(command, data, exit_code, stderr="", *, allow_unsaved=False):
        if not isinstance(data, dict):
            raise ValueError("采集回执必须为 JSON 对象")
        if exit_code or data.get("ok") is False:
            code = data.get("error_code")
            detail = data.get("error") or stderr
            if (command == "export" and (not code or code == "EXPORT_FAILED")
                    and isinstance(detail, str) and _INCONSISTENT.search(detail)):
                raise TiaCollectorError(code, _compile_hint(detail, data.get("block_name")))
            raise TiaCollectorError(code, report_tia_error(
                command, code, detail, exit_code, open_projects=data.get("open_projects")))
        _validate(data, command, allow_unsaved=allow_unsaved)
        return data

    def list_sessions(self) -> dict:
        return self._invoke("list-sessions")

    def inspect(self, project: str | Path, *, allow_headless_open: bool = False) -> dict:
        if type(allow_headless_open) is not bool:
            raise ValueError("allow_headless_open 必须为布尔值")
        source = _source_path(project)
        args = ["--project", str(source), "--attach"]
        if allow_headless_open:
            # TiaSessionClient opens only its isolated copy after an attach miss.
            args.append("--allow-headless-open")
        data = self._invoke("inspect", *args)
        if "project" in data:
            observed = data["project"]
            if (not isinstance(observed, dict) or not isinstance(observed.get("path"), str)
                    or Path(observed["path"]).resolve() != source):
                raise ValueError("TIA 探测回执的工程与请求不符")
            check_tia_version(source, observed)
        allowed = ("attach", "headless") if allow_headless_open else ("attach",)
        if "access_mode" in data and data["access_mode"] not in allowed:
            raise ValueError("TIA 探测回执的访问模式与请求不符")
        return data

    def export(self, binding: BindingConfig, *, force_full=False, allow_headless_open=False, allow_unsaved=False) -> dict:
        """Only export to our own per-binding cache. Never export into a caller's raw_root."""
        if self.cache_root is None:
            raise ValueError("TIA 采集需要独立缓存目录")
        if type(allow_headless_open) is not bool or type(allow_unsaved) is not bool:
            raise ValueError("allow_headless_open 和 allow_unsaved 必须为布尔值")
        root = (self.cache_root / binding.cache_key / "raw").resolve()
        project = _source_path(binding.plc_project_path)
        if (root == self.cache_root or not root.is_relative_to(self.cache_root)
                or project.parent.is_relative_to(root)):
            raise ValueError("采集缓存须独立于 TIA 工程目录")
        root.parent.mkdir(parents=True, exist_ok=True)
        args = ["--project", str(project), "--out-dir", str(root), "--attach"]
        if binding.plc_cpu:
            args.extend(["--cpu=" + binding.plc_cpu] if binding.plc_cpu.startswith("-") else ["--cpu", binding.plc_cpu])
        if allow_unsaved:
            args.append("--allow-unsaved")
        if allow_headless_open:
            args.append("--allow-headless-open")
        previous = root / "collector_receipt.json"
        if force_full:
            args.append("--force-full")
        elif previous.is_file():
            # The collector validates project/CPU identity, modification time
            # and XML digest from its own previous native receipt.
            args.extend(["--cache-index", str(previous)])
        data = self._invoke("export", *args)
        check_tia_version(project, data["project"])
        allowed = ("attach", "headless") if allow_headless_open else ("attach",)
        if data.get("access_mode") is not None and data["access_mode"] not in allowed:
            raise ValueError("TIA 导出回执的访问模式与请求不符")
        requested = Path(data["raw_root"])
        observed = requested.resolve()
        capture = data["capture"]
        # Only explicit collector isolation flags authorize a different root.
        isolated = capture.get("preview_only") is True or capture.get("complete") is False
        if (not requested.is_absolute() or ".." in requested.parts or requested != observed
                or Path(data["project"]["path"]).resolve() != project
                or observed != root and not (
                    isolated and observed.parent == root and requested.parent == root
                    and re.fullmatch(r"\.preview-[0-9a-f]{32}", requested.name)
                    and not requested.is_symlink())):
            raise ValueError("采集回执的工程或缓存目录与请求不符")
        previous = observed / "collector_receipt.json"
        if previous.is_symlink() or previous.resolve() != previous:
            raise ValueError("采集回执文件位于请求目录之外")
        # The JSONL envelope adds transport fields without modifying the v1
        # disk receipt. All project, block and inventory fields must still agree.
        disk_view = data
        if "id" in data and self.daemon is not None:
            disk_view = {k: v for k, v in data.items()
                         if k not in ("id", "reused_connection", "connect_ms", "collection_ms")}
        # JSON booleans carry permissions and completeness. Python equality
        # alone would treat a replaced false/true as the integers 0/1.
        def canonical(value):
            return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))

        if not previous.is_file() or canonical(json.loads(previous.read_text("utf-8-sig"))) != canonical(disk_view):
            raise ValueError("collector_receipt.json 与采集器输出不一致")
        _check_cpu(data, binding.plc_cpu)
        return _save_evidence(data)

    def collect(self, binding: BindingConfig, *, raw_root: str | Path | None = None,
                force_full: bool = False, allow_headless_open=None, allow_unsaved=None) -> list[CanonicalTagIR]:
        start = monotonic()
        self.last_receipt = {}
        if allow_headless_open is None:
            allow_headless_open = binding.plc_filter.get("allow_headless_open", False)
        if allow_unsaved is None:
            allow_unsaved = binding.plc_filter.get("allow_unsaved", False)
        if type(allow_headless_open) is not bool or type(allow_unsaved) is not bool:
            raise ValueError("allow_headless_open 和 allow_unsaved 必须为布尔值")
        if raw_root is None:
            if not (binding.plc_cpu or "").strip():
                inventory = self.inspect(binding.plc_project_path, allow_headless_open=allow_headless_open)
                names = [_cpu_name(cpu) for cpu in inventory["cpus"]]
                if not names:
                    raise ValueError("博图工程中未检测到 CPU")
                if len(names) > 1:
                    raise ValueError(f"博图工程中检测到多台 CPU（{'、'.join(names)}），请明确选择 CPU")
                # Keep the stored binding in automatic mode. Pin this export to the
                # inspected CPU and verify the returned identity before updating cache.
                inspected = dict(inventory["cpus"][0], cpu_name=names[0])
                binding = replace(binding, plc_cpu=_check_cpu(inspected, None))
            receipt = self.export(binding, force_full=force_full, allow_headless_open=allow_headless_open,
                                  allow_unsaved=allow_unsaved)
            root = Path(receipt["raw_root"]).resolve()
        else:
            root = Path(raw_root).resolve()
            if not root.is_dir() and not (root.is_file() and root.suffix.casefold() == ".xml"):
                raise FileNotFoundError(f"找不到 SimaticML 目录或文件 {root}")
            evidence = root / "collector_receipt.json"
            receipt = {}
            if evidence.is_file():
                receipt = json.loads(evidence.read_text("utf-8-sig"))
                _validate(receipt, "export", allow_unsaved=allow_unsaved)
                check_tia_version(receipt["project"]["path"], receipt["project"])

        receipt = _save_evidence(receipt)
        resolved = _check_cpu(receipt, binding.plc_cpu) if receipt else binding.plc_cpu or ""
        tags, rows, hits, warnings = self._xml.read(root, receipt, binding.plc_filter, force_full=force_full)
        gaps = {entry.get("code") for entry in warnings if isinstance(entry, dict)}
        incomplete = bool(receipt.get("skipped_blocks") or _catalog_incomplete(receipt))
        if not incomplete and "capture_inventory_disagrees" in gaps:
            raise ValueError("导出清单中的对象与 XML 不一致，请重新采集")
        # Known opaque tag types remain present in the tag inventory.
        # Omitted members, on the other hand, cannot prove a deletion.
        partial = incomplete or self._xml.pruned or bool(gaps - {"unsupported_or_unresolved_tag_datatype"})
        old = {row["xml_rel_path"]: row for row in self.db.list_blocks(binding.binding_id)} if self.db else {}
        current = {row["xml_rel_path"]: row["xml_sha256"] for row in rows}
        reused = 0 if force_full else sum(path in old and old[path]["xml_sha256"] == digest
                                         for path, digest in current.items())
        preview = _is_preview(receipt) or incomplete
        # A skipped native export must not evict previous good blocks. XML
        # digests remain useful when a detached UDT is pending resolution.
        removed = 0 if incomplete or preview else len(old.keys() - current.keys())
        if self.db and not (preview or incomplete) and (force_full or removed or reused != len(rows) or any(
                old[row["xml_rel_path"]][k] != value for row in rows for k, value in row.items())):
            self.db.replace_blocks(binding.binding_id, rows)
        if receipt.get("device_name") and receipt.get("plc_name"):
            receipt["qualified_name"] = f"{receipt['device_name']}/{receipt['plc_name']}"
        self.last_receipt = {
            **receipt, "raw_root": str(root), "xml_cache_hits": hits, "ir_cache_hit": self._xml.ir_cache_hit,
            "warnings": [*_export_warnings(receipt), *warnings],
            "resolved_cpu": resolved,
            "preview_only": preview,
            "partial_export": partial,
            "support_counts": dict(Counter(tag.eligibility for tag in tags)),
        }
        if raw_root is not None:
            if receipt:
                self.last_receipt["collector_access_mode"] = receipt.get("access_mode")
            self.last_receipt.update(
                ok=True, access_mode="offline", exported_count=len(rows) - reused,
                reused_count=reused, removed_count=removed, elapsed_ms=round((monotonic() - start) * 1000),
            )
        return tags


def inspect_tia_cpus(project: Path, *, allow_headless_open: bool = False,
                     collector_path: Path | None = None, daemon: TiaDaemonClient | None = None
                     ) -> tuple[str, list[dict], str]:
    """Return a read-only CPU inventory without creating a binding or export cache."""
    adapter = TiaPortalAdapter(collector_path=collector_path, daemon=daemon)
    receipt = adapter.inspect(project, allow_headless_open=allow_headless_open)
    mode = receipt.get("access_mode")
    if mode not in ("attach", "headless"):
        raise ValueError("TIA 探测回执缺少有效访问模式")
    cpus = [_cpu_summary(cpu) for cpu in receipt["cpus"]]
    note = "工程存在未保存的更改，可只读预览。写入前请在博图中保存后重新扫描。" if receipt.get("project", {}).get("is_modified") else ""
    return mode, cpus, note
