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

from engine.core.errors import report_tia_error, subprocess_error, user_message
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig, CanonicalTagIR
from .base import IPlcSourceAdapter, PlcCapabilities
from .simaticml import SimaticML
from .tia_daemon import SCHEMA, TiaDaemonClient, _default_collector

TIA_VERSIONS = {".ap14": "14sp1", ".ap15": "15", ".ap15_1": "15.1",
                **{f".ap{major}": str(major) for major in range(16, 22)}}


def check_tia_version(path, project, *, require_major=False):
    key = TIA_VERSIONS.get(Path(path).suffix.casefold())
    if (key is None or project.get("tia_version_key", key) != key
            or ((require_major or "tia_major_version" in project)
                and str(project.get("tia_major_version")) != key[:2])):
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
        key = flag.removeprefix("--").replace("-", "_")
        fields[key] = True if flag in ("--allow-headless-open", "--force-full") else str(next(args))
    return fields


def _source_path(project: str | Path) -> Path:
    path = Path(os.path.abspath(project))
    if any(part.is_symlink() or part.is_junction() for part in (*reversed(path.parents), path)):
        raise ValueError("TIA 工程路径不能包含符号链接或目录联接")
    return path.resolve()


def _cpu_name(cpu: dict) -> str:
    name = cpu.get("name") if isinstance(cpu, dict) else None
    if not isinstance(name, str) or not name.strip():
        raise ValueError("TIA 探测回执缺少有效 CPU 名称")
    return name


def _cpu_summary(cpu: dict) -> dict:
    row = {"name": _cpu_name(cpu)}
    for key in ("db", "tag_table", "udt"):
        inventory = cpu.get(f"{key}_inventory")
        if not isinstance(inventory, list):
            raise ValueError(f"TIA 探测回执缺少 {key}_inventory 数组")
        row[f"{key}_count"] = len(inventory)
    row["summary"] = (f"{row['db_count']} 个 DB · {row['tag_table_count']} 个变量表 · "
                      f"{row['udt_count']} 个 UDT")
    return row


def _validate(receipt: dict, command: str):
    if (not isinstance(receipt, dict) or receipt.get("ok") is not True
            or receipt.get("schema") != SCHEMA or receipt.get("command") != command):
        raise ValueError(f"TIA 采集回执不满足 {SCHEMA} {command} 契约")
    if command == "list-sessions" and not isinstance(receipt.get("sessions"), list):
        raise ValueError("采集回执缺少 sessions")
    if command == "inspect" and not isinstance(receipt.get("cpus"), list):
        raise ValueError("采集回执缺少 cpus")
    if command == "export":
        project, capture = receipt.get("project"), receipt.get("capture")
        if isinstance(project, dict) and project.get("is_modified") is True:
            raise ValueError(user_message("PROJECT_UNSAVED"))
        if (not isinstance(capture, dict) or capture.get("saved_revision_stable") is not True
                or not isinstance(project, dict) or project.get("is_modified")):
            raise ValueError("TIA 采集期间工程未保存或版本不稳定")
        for name in ("project_before", "project_after"):
            observed = receipt.get(name, project)
            if not isinstance(observed, dict) or any(
                observed.get(field) != project.get(field) for field in
                ("path", "process_id", "saved_last_modified_utc", "is_modified")
            ):
                raise ValueError(f"TIA 采集回执 {name} 与项目不一致")
        if (not project.get("path") or not isinstance(receipt.get("cpu_name"), str)
                or not receipt["cpu_name"].strip() or not receipt.get("raw_root")):
            raise ValueError("采集回执缺少工程路径、CPU 或 raw_root")
        index = receipt.get("cache_index")
        if not isinstance(index, dict) or not all(
            isinstance(row, dict) and isinstance(row.get("sha256"), str) and row.get("name")
            for row in index.values()
        ):
            raise ValueError("采集回执缺少有效的 cache_index")


class TiaPortalAdapter(IPlcSourceAdapter):
    capabilities = PlcCapabilities(
        platform="tia_portal", project_extensions=tuple(TIA_VERSIONS),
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
        if "--project" in options and temp.is_relative_to(Path(options[options.index("--project") + 1]).parent):
            raise ValueError("临时工作目录须独立于 TIA 工程目录")
        try:
            if self.daemon is not None and command in ("inspect", "export"):
                reply = self.daemon.request(command, **_daemon_fields(options))
                if reply is not None:
                    return self._response(command, reply, 0 if reply.get("ok") else 1)
            with tempfile.TemporaryDirectory(prefix="PlcMcgsSync-TIA-", dir=temp) as cwd:
                result = subprocess.run([str(self.collector_path), command, *map(str, options)],
                                        capture_output=True, encoding="utf-8-sig", errors="strict",
                                        cwd=cwd,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except FileNotFoundError as exc:
            raise FileNotFoundError("未找到 TIA 采集器，请检查本机安装或提供已有 raw_root") from exc
        except UnicodeDecodeError as exc:
            raise RuntimeError(f"TIA 采集器 {command} 的回执编码异常，需要 UTF-8") from exc
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(subprocess_error(result, stage=f"TIA 采集器 {command}")) from exc
        return self._response(command, data, result.returncode, result.stderr)

    @staticmethod
    def _response(command, data, exit_code, stderr=""):
        if not isinstance(data, dict):
            raise ValueError("采集回执必须为 JSON 对象")
        if exit_code or data.get("ok") is False:
            code = data.get("error_code")
            detail = data.get("error") or stderr
            if command == "export" and isinstance(detail, str) and _INCONSISTENT.search(detail):
                raise RuntimeError(_compile_hint(detail, data.get("block_name")))
            raise RuntimeError(report_tia_error(command, code, detail, exit_code, open_projects=data.get("open_projects")))
        _validate(data, command)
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

    def export(self, binding: BindingConfig, *, force_full=False, allow_headless_open=False) -> dict:
        """Only export to our own per-binding cache. Never export into a caller's raw_root."""
        if self.cache_root is None:
            raise ValueError("TIA 采集需要独立缓存目录")
        if type(allow_headless_open) is not bool:
            raise ValueError("allow_headless_open 必须为布尔值")
        root = (self.cache_root / binding.binding_id / "raw").resolve()
        project = _source_path(binding.plc_project_path)
        if (not root.is_relative_to(self.cache_root) or root.is_relative_to(project.parent)
                or project.parent.is_relative_to(root)):
            raise ValueError("采集缓存须独立于 TIA 工程目录")
        root.parent.mkdir(parents=True, exist_ok=True)
        args = ["--project", str(project), "--out-dir", str(root), "--attach"]
        if binding.plc_cpu:
            args.extend(["--cpu", binding.plc_cpu])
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
        if Path(data["raw_root"]).resolve() != root or Path(data["project"]["path"]).resolve() != project:
            raise ValueError("采集回执的工程或缓存目录与请求不符")
        # The JSONL envelope adds transport fields without modifying the v1
        # disk receipt. All project, block and inventory fields must still agree.
        disk_view = data
        if "id" in data and self.daemon is not None:
            disk_view = {k: v for k, v in data.items()
                         if k not in ("id", "reused_connection", "connect_ms", "collection_ms")}
        if not previous.is_file() or json.loads(previous.read_text("utf-8-sig")) != disk_view:
            raise ValueError("collector_receipt.json 与采集器输出不一致")
        return data

    def collect(self, binding: BindingConfig, *, raw_root: str | Path | None = None,
                force_full: bool = False) -> list[CanonicalTagIR]:
        start = monotonic()
        self.last_receipt = {}
        if self.db is None:
            raise ValueError("TIA 采集需要台账")
        if raw_root is None:
            if not (binding.plc_cpu or "").strip():
                inventory = self.inspect(binding.plc_project_path)
                names = [_cpu_name(cpu) for cpu in inventory["cpus"]]
                if not names:
                    raise ValueError("博图工程中未检测到 CPU")
                if len(names) > 1:
                    raise ValueError(f"博图工程中检测到多台 CPU（{'、'.join(names)}），请明确选择 CPU")
                # Keep the stored binding in automatic mode. Pin this export to the
                # inspected CPU and verify the returned identity before updating cache.
                binding = replace(binding, plc_cpu=names[0])
            receipt = self.export(binding, force_full=force_full)
            root = Path(receipt["raw_root"]).resolve()
        else:
            root = Path(raw_root).resolve()
            if not root.is_dir():
                raise FileNotFoundError(f"找不到 SimaticML 目录 {root}")
            evidence = root / "collector_receipt.json"
            receipt = {}
            if evidence.is_file():
                receipt = json.loads(evidence.read_text("utf-8-sig"))
                _validate(receipt, "export")
        if (receipt and (binding.plc_cpu or "").strip() and
                binding.plc_cpu.casefold() != str(receipt.get("cpu_name")).casefold()):
            raise ValueError("采集回执中的 CPU 与绑定不符")

        tags, rows, hits, warnings = self._xml.read(root, receipt, binding.plc_filter, force_full=force_full)
        old = {row["xml_rel_path"]: row for row in self.db.list_blocks(binding.binding_id)}
        current = {row["xml_rel_path"]: row["xml_sha256"] for row in rows}
        reused = 0 if force_full else sum(path in old and old[path]["xml_sha256"] == digest
                                         for path, digest in current.items())
        removed = len(old.keys() - current.keys())
        # Commit only after the entire CPU view is successfully reconstructed.
        if force_full or removed or reused != len(rows) or any(
                old[row["xml_rel_path"]][k] != value for row in rows for k, value in row.items()):
            self.db.replace_blocks(binding.binding_id, rows)
        self.last_receipt = {
            **receipt, "raw_root": str(root), "xml_cache_hits": hits, "ir_cache_hit": self._xml.ir_cache_hit,
            "warnings": warnings,
            "resolved_cpu": receipt.get("cpu_name") or binding.plc_cpu or "",
            "support_counts": dict(Counter(tag.eligibility for tag in tags)),
        }
        if raw_root is not None:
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
    note = "工程存在未保存的更改，请在博图中保存后再扫描。" if receipt.get("project", {}).get("is_modified") else ""
    return mode, cpus, note
