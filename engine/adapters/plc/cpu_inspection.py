"""Read-only PLC discovery shared by the tray IPC and the ledger-free CLI."""
from __future__ import annotations

from hashlib import file_digest
import ntpath
import os
from pathlib import Path
import stat
from time import monotonic

from .codesys_plcopen import CodesysPlcopenAdapter
from .inovance_ifa import InovanceIfaAdapter, reject_ifa_tool_overrides
from .tabular_plc import TabularPlcAdapter
from .tia_portal import TiaPortalAdapter


_EXTENSIONS = {cls.capabilities.platform: cls.capabilities.project_extensions
               for cls in (TiaPortalAdapter, InovanceIfaAdapter, TabularPlcAdapter, CodesysPlcopenAdapter)}


def _local_project(value):
    raw = os.fspath(value) if isinstance(value, (str, os.PathLike)) else ""
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ValueError("请提供本机 PLC 工程路径")
    drive, tail = ntpath.splitdrive(raw)
    if raw.replace("/", "\\").startswith("\\\\.\\") or ":" in tail:
        raise ValueError("请选择常规 PLC 工程，禁止设备路径及备用数据流")
    path = Path(raw).expanduser().resolve()
    try:
        info = path.stat()
    except FileNotFoundError:
        raise ValueError(f"PLC 工程不存在：{path}") from None
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise ValueError("PLC 工程必须是本机普通文件或 iFA 工程目录")
    return path, info


def _sha256(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").digest()


def inspect_plc_cpus(plc_project_path, *, plc_platform=None, allow_headless_open=False,
                     plc_filter=None, collector_path=None, daemon=None, ifa_tool=None):
    """Return §6.4 data. Only a local launch option may supply a collector."""
    started = monotonic()
    if type(allow_headless_open) is not bool:
        raise ValueError("allow_headless_open 必须为布尔值")
    filters = {} if plc_filter is None else plc_filter
    if not isinstance(filters, dict):
        raise ValueError("plc_filter 必须为对象")
    reject_ifa_tool_overrides(filters)
    if plc_platform == "inovance_ifa" and filters.get("ifa_mode") == "openapi":
        from .inovance_ifa import inspect_ifa_cpus
        cpus = inspect_ifa_cpus(plc_project_path, plc_filter=filters, ifa_tool=ifa_tool)
        return dict(plc_platform=plc_platform, plc_project_path=str(plc_project_path or ""),
                    access_mode="openapi", cpu_count=len(cpus), cpus=cpus,
                    recommended_cpu=cpus[0]["name"] if len(cpus) == 1 else "",
                    elapsed_ms=round((monotonic() - started) * 1000), note="")
    path, identity = _local_project(plc_project_path)
    directory = stat.S_ISDIR(identity.st_mode)
    ext = path.suffix.casefold()
    if plc_platform is None:
        if ext == ".xml" and not directory:
            # iFA and PLCopen both accept XML. Prefer the PLCopen reader
            # for generic XML, including CODESYS symbol configurations.
            plc_platform = ("inovance_ifa" if path.name.casefold().startswith("generated_plc.")
                            else "codesys_plcopen")
        else:
            plc_platform = "inovance_ifa" if directory else next(
                (key for key, extensions in _EXTENSIONS.items() if ext in extensions), None)
    if not isinstance(plc_platform, str) or plc_platform not in _EXTENSIONS:
        raise ValueError("未知的 PLC 平台或不支持的工程扩展名")
    if plc_platform == "tia_portal" and (directory or ext not in _EXTENSIONS[plc_platform]):
        raise ValueError(f"{plc_platform} 不支持该工程类型，请选择 {' / '.join(_EXTENSIONS[plc_platform])}")

    mode, note = "offline", ""
    before = None if directory else _sha256(path)
    # A collector failure (including access denial) is already translated.
    # Validate the file again before accepting results, never mask a failure.
    if plc_platform == "tia_portal":
        from .tia_portal import inspect_tia_cpus
        mode, cpus, note = inspect_tia_cpus(path, allow_headless_open=allow_headless_open,
                                            collector_path=collector_path, daemon=daemon)
    elif plc_platform == "inovance_ifa":
        from .inovance_ifa import inspect_ifa_cpus
        cpus = inspect_ifa_cpus(path, plc_filter=filters)
    elif plc_platform == "tabular_plc":
        from .tabular_plc import inspect_tabular_cpus
        cpus = inspect_tabular_cpus(path, plc_filter=filters)
    else:
        from .codesys_plcopen import inspect_codesys_cpus
        cpus = inspect_codesys_cpus(path, plc_filter=filters)
    _, current = _local_project(path)
    if not os.path.samestat(identity, current) or (not directory and _sha256(path) != before):
        raise ValueError("探测期间 PLC 工程已发生变化，请重新探测")

    if not cpus:
        note = note or "未识别到 CPU 或控制器，请检查工程与所选平台"
    elif len(cpus) > 1:
        note = note or "检测到多个 CPU 或控制器，请明确选择一个"
    return dict(plc_platform=plc_platform, plc_project_path=str(path), access_mode=mode,
                cpu_count=len(cpus), recommended_cpu=cpus[0]["name"] if len(cpus) == 1 else "",
                cpus=cpus, elapsed_ms=round((monotonic() - started) * 1000), note=note)
