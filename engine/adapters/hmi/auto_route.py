"""Select a live, identity-checked editor or an exclusively readable Jet project."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import threading
from uuid import uuid4

from engine.ir.models import BindingConfig
from .driver_registry import _mode, evaluate_driver_compatibility, local_project_path
from .mcgs_stu_bridge import _ps as _prepare_ps, _released, _skill_root
from .stu_python import direct_argv
from .tool_runner import run_json


_BUSY = "工程文件正被 MCGS 编辑器占用，请先关闭工程，或将同步执行模式改为「自动选择」或「在线热写」"
_ATTACH = threading.Lock()


@dataclass(frozen=True)
class _Match:
    pid: int
    created: int
    roster: frozenset
    connection: Path
    digest: str
    configured: bool


# A bounded hint only. Never use a persisted connection as proof of an open
# project. All lookups below are serialized with queue discovery.
_RECENT: OrderedDict[tuple, _Match] = OrderedDict()


def _ps(work, command, *args):
    if command == "native-engineering":
        from engine.core.sync_trace import current_scan
        argv = direct_argv(_skill_root() / "run.ps1", command, *args)
        trace = current_scan()
        if trace and trace.fast:
            from .stu_daemon import run_stu
            from engine.core.errors import process_json
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", TEMP=str(work), TMP=str(work))
            return process_json(run_stu(argv, cwd=work, env=env, timeout=240), stage="Stu 工程身份核验")
        return run_json(argv, cwd=work)
    # Keep official installation, identity and no-download checks on cold attach.
    return _prepare_ps(work, command, *args)


class _AmbiguousProject(ValueError):
    """An open project has more than one matching editor."""


def _project(binding):
    path = local_project_path(binding.hmi_project_path)
    suffix = ".mcs" if binding.hmi_platform == "mcgs_stu" else ".mcp"
    if path.suffix.casefold() != suffix:
        raise ValueError("HMI 平台与工程扩展名不匹配")
    return path


def assert_offline_available(binding: BindingConfig) -> None:
    """Probe only OPEN_EXISTING, GENERIC_READ and share mode 0. Never remove a lock."""
    path = _project(binding)
    if os.path.lexists(path.with_suffix(".ldb")) or not _released(path):
        if binding.hmi_platform == "mcgs_pro":
            raise ValueError("工程文件被占用，离线操作前请先关闭占用该文件的 McgsPro 工程。")
        raise ValueError(_BUSY)


def _stu_processes():
    # Keep rollback and discovery on exactly the same Toolhelp/FILETIME identity.
    from engine.core.orchestrator import _stu_processes as processes
    return processes()


def _pro_processes():
    from engine.core.orchestrator import _editor_processes
    return _editor_processes("McgsSetPro.exe")


def _connection_file(value):
    if not isinstance(value, str) or not Path(value).is_absolute() or ":" in os.path.splitdrive(value)[1]:
        raise ValueError("连接回执必须是 JSON 文件绝对路径")
    path = Path(value).resolve()
    if path.suffix.lower() != ".json":
        raise ValueError("连接回执必须是 JSON 文件")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("连接回执不是常规文件")
    return path


def _identity(receipt, family):
    if (not isinstance(receipt, dict) or receipt.get("status") != "connected"
            or receipt.get("family") != family or receipt.get("project_written", False) is not False
            or not isinstance(receipt.get("target"), dict)):
        raise ValueError("未取得有效的 MCGS 编辑器连接回执")
    target = receipt["target"]
    pid, created, editor = target.get("pid"), target.get("creation_filetime"), target.get("editor")
    if (type(pid) is not int or not 0 < pid <= 0xffffffff or type(created) is not int
            or not 0 < created <= 0x7fffffffffffffff or not isinstance(editor, str)
            or not Path(editor).is_absolute() or Path(editor).name.casefold() != f"mcgsset{family}.exe"):
        raise ValueError("连接中的 MCGS 编辑器、PID 或创建时间无效")
    return pid, created


def _prepare(work, project, pid, created):
    # Serialize discovery across bindings. Never reuse another process incarnation
    # or trust a cached path as evidence that an editor still has that project open.
    key = sha256(os.path.normcase(str(project)).encode("utf-8")).hexdigest()
    path = work / f"{pid}-{created}-{key}.json"
    if os.path.lexists(path):
        _connection_file(str(path))
        if _identity(json.loads(path.read_bytes()), "stu") != (pid, created):
            raise ValueError("缓存的 Stu 进程身份已变化")
        return path
    receipt = _ps(work, "turnkey", "prepare-online", "--family", "stu", "--pid", str(pid), "--no-download")
    if _identity(receipt, "stu") != (pid, created):
        raise ValueError("Stu 挂载目标与发现的进程不符")
    return _save_connection(work, path, receipt)


def _save_connection(work, path, receipt):
    temp = work / (uuid4().hex + ".tmp")
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(receipt, stream, ensure_ascii=False)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return path


def _matches(work, connection, project, pid, created) -> str | None:
    before = connection.read_bytes()
    if _identity(json.loads(before), "stu") != (pid, created):
        return None
    request = "inspect-" + uuid4().hex
    from engine.core.sync_trace import stage
    with stage("inspect_ms"):
        report = _ps(work, "native-engineering", "--family", "stu", "--connection", str(connection),
                     "inspect", "--project", str(project), "--id", request)
    valid = (
            isinstance(report, dict) and report.get("ok") is True and report.get("read_only") is True
            and report.get("request_id") == request and report.get("op") == "inspect"
            and report.get("engine_family") == "McgsStu" and report.get("write_attempted", False) is False
            and report.get("native_result_may_be_partial", False) is False
            and report.get("native_outcome_unknown", False) is False
            and type(report.get("process_id")) is int and report["process_id"] == pid
            and type(report.get("creation_filetime")) is int and report["creation_filetime"] == created
            and all(isinstance(report.get(k), str) and Path(report[k]).is_absolute()
                    and local_project_path(report[k]) == project
                    for k in ("project_path", "application_project_path"))
            and _connection_file(str(connection)).read_bytes() == before
            and _stu_processes().get(pid) == created
    )
    return sha256(before).hexdigest() if valid else None


def _peer_has_handle(project, peers):
    """A second process opening this same Jet file invalidates the fast path.

    Query only the project file, never the editor or its windows. If local
    file attribution is unavailable, use the complete discovery procedure.
    """
    if not peers:
        return False
    if os.name != "nt":
        return True
    import ctypes as ct
    from ctypes import wintypes as wt
    api = ct.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
    api.CreateFileW.restype = wt.HANDLE
    api.CloseHandle.argtypes = [wt.HANDLE]
    # FILE_READ_ATTRIBUTES + all sharing modes + OPEN_EXISTING.
    handle = api.CreateFileW(str(project), 0x80, 7, None, 3, 0x80, None)
    if handle == wt.HANDLE(-1).value:
        return True
    try:
        class Owners(ct.Structure):
            _fields_ = [("count", wt.ULONG), ("pids", ct.c_size_t * 128)]

        query = ct.WinDLL("ntdll").NtQueryInformationFile
        query.argtypes = (wt.HANDLE, wt.LPVOID, wt.LPVOID, wt.ULONG, wt.ULONG)
        query.restype = wt.LONG
        result, status = Owners(), (ct.c_size_t * 2)()
        # FileProcessIdsUsingFileInformation. A short or overflowing answer
        # never authorizes ignoring a peer.
        if (query(handle, ct.byref(status), ct.byref(result), ct.sizeof(result), 47)
                or not 0 < result.count <= len(result.pids)
                or status[1] < Owners.pids.offset + result.count * ct.sizeof(ct.c_size_t)):
            return True
        return not peers.isdisjoint(result.pids[:result.count])
    except (AttributeError, OSError):
        return True
    finally:
        api.CloseHandle(handle)


def _online_stu(binding, project, work):
    with _ATTACH:
        return _discover(binding, project, work)


def _ready_route(binding, project, previous, running, connection):
    """A verified lifecycle read can also attest the previous route."""
    from engine.core.sync_trace import current_scan, stage
    from .mcgs_stu import StuBridge
    trace = current_scan()
    if not trace or not trace.fast or not previous:
        return None
    if (previous.configured != bool(connection) or connection and previous.connection != connection
            or running.get(previous.pid) != previous.created
            or _peer_has_handle(project, set(running) - {previous.pid})):
        return None
    path = _connection_file(str(previous.connection))
    raw = path.read_bytes()
    if (sha256(raw).hexdigest() != previous.digest
            or _identity(json.loads(raw), "stu") != (previous.pid, previous.created)):
        return None
    route = replace(binding, hmi_mode="online_stu", hmi_options=dict(binding.hmi_options, connection=str(path)))
    with stage("ready_ms"):
        report = StuBridge.from_binding(route).wait_until_ready(timeout=0)
    if (report.get("process_id") != previous.pid or report.get("creation_filetime") != previous.created
            or _stu_processes().get(previous.pid) != previous.created or _connection_file(str(path)).read_bytes() != raw
            or any(local_project_path(report[k]) != project for k in ("project_path", "application_project_path"))):
        return None
    trace.ready = (previous.digest, report)
    return route


def _discover(binding, project, work):
    from .stu_delete_capability import switched_connection
    key = work, project, binding.binding_id
    previous = _RECENT.pop(key, None)
    running = _stu_processes()
    if not running:
        return None
    work.mkdir(parents=True, exist_ok=True)
    configured = binding.hmi_options.get("connection")
    connection = None
    if configured:
        connection = switched_connection(_connection_file(configured), work)
        pid, created = _identity(json.loads(connection.read_bytes()), "stu")
        running = {pid: created} if running.get(pid) == created else {}
    roster = frozenset(running.items())
    try:
        ready = _ready_route(binding, project, previous, running, connection)
    except (RuntimeError, ValueError, OSError):
        ready = None  # Only a read was attempted. Re-discover normally.
    if ready:
        _RECENT[key] = previous
        return ready
    candidates = sorted(roster)
    if previous and not configured and not previous.configured:
        candidates.sort(key=lambda item: item != (previous.pid, previous.created))
    matched = []
    for pid, created in candidates:
        try:
            path = connection or switched_connection(_prepare(work, project, pid, created), work)
            digest = _matches(work, path, project, pid, created)
            if digest:
                confirmed = _Match(pid, created, roster, path, digest, bool(configured))
                matched.append(confirmed)
                if previous == confirmed and not _peer_has_handle(project, set(running) - {pid}):
                    break
        except (RuntimeError, ValueError, OSError):
            # A process may have a different project open, have exited, or lack a
            # working queue. No edit was requested. Check other instances first.
            continue
    if len(matched) > 1:
        raise _AmbiguousProject("多个 McgsStu 实例打开了同一工程，请指定唯一连接或先关闭重复实例")
    if matched:
        selected, = matched
        _RECENT[key] = selected
        if len(_RECENT) > 64:
            _RECENT.popitem(last=False)
        return replace(binding, hmi_mode="online_stu",
                       hmi_options=dict(binding.hmi_options, connection=str(selected.connection)))
    return None


def verify_stu_reuse(binding: BindingConfig, work_root, expected_connection_sha256: str) -> BindingConfig:
    """For the immediate scan → automatic apply only, never a later user apply.

    The caller separately verifies the HMI SHA and native command receipts.
    There is deliberately no discovery/reattach or route fallback here.
    """
    if binding.hmi_mode != "online_stu" or binding.hmi_platform != "mcgs_stu":
        raise ValueError("只有本轮已核实的 Stu 在线连接可复用")
    project = _project(binding)
    work = Path(work_root).resolve() / "connections"
    with _ATTACH:
        confirmed = _RECENT.get((work, project, binding.binding_id))
        path = _connection_file(binding.hmi_options.get("connection"))
        raw = path.read_bytes()
        pid, created = _identity(json.loads(raw), "stu")
        if (not confirmed or confirmed.connection != path
                or (pid, created) != (confirmed.pid, confirmed.created)
                or not confirmed.digest == expected_connection_sha256 == sha256(raw).hexdigest()):
            raise ValueError("Stu 连接回执或工程身份变化，请重新扫描")
        running = _stu_processes()
        if (running.get(pid) != created or not confirmed.configured and (
                _peer_has_handle(project, set(running) - {pid}))):
            raise ValueError("Stu 编辑器进程身份变化或存在其他实例，请重新扫描")
    return binding


def _pro_scope(receipt, expected):
    if _identity(receipt, "pro") != expected:
        raise ValueError("McgsPro 连接的 PID 或创建时间不符")
    scope = _connection_file(receipt.get("scope_config"))
    if sha256(scope.read_bytes()).hexdigest() != receipt.get("scope_sha256"):
        raise ValueError("McgsPro 桥接配置摘要不符")


def _prepare_pro(work, pid, created):
    # A Pro scope belongs to a process incarnation. A reused scope never
    # establishes which document is currently open in that process.
    path = work / f"pro-{pid}-{created}.json"
    if os.path.lexists(path):
        cached = _connection_file(str(path))
        try:
            _pro_scope(json.loads(cached.read_bytes()), (pid, created))
            return cached
        except (FileNotFoundError, ValueError):
            pass  # Expired automatic receipt. Explicit pins are never replaced.
    receipt = _ps(work, "turnkey", "prepare-online", "--family", "pro", "--pid", str(pid), "--no-download")
    _pro_scope(receipt, (pid, created))
    return _save_connection(work, path, receipt)


def _verify_pro(binding, project, *, expected=None, devices=False, catalog_only=False):
    from .mcgs_pro_bridge import ProBridge

    opts = dict(binding.hmi_options)
    if opts.get("connection"):
        connection = _connection_file(opts["connection"])
        raw = connection.read_bytes()
        receipt = json.loads(raw)
        identity = _identity(receipt, "pro")
        if expected and identity != expected:
            raise ValueError("McgsPro 连接的 PID 或创建时间已变化")
        expected = identity
        for key in ("scope_config", "scope_sha256"):
            if key in opts and opts[key] != receipt.get(key):
                raise ValueError("Pro 连接与指定 scope 不一致")
            opts[key] = receipt.get(key)
    if not opts.get("scope_config") or not opts.get("scope_sha256"):
        raise ValueError("缺少 McgsPro 桥接配置或校验摘要")
    _connection_file(opts["scope_config"])
    route = replace(binding, hmi_mode="online_pro", hmi_options=opts)
    # ProBridge verifies the live actual_project, the saved SHA and scope
    # on every read. Only the device picker lacks a selected device/CPU.
    bridge = ProBridge.from_binding(route, catalog_only=True) if devices and catalog_only else ProBridge.from_binding(route)
    if devices or not binding.hmi_device or binding.hmi_options.get("device_row"):
        result = bridge.device_catalog() if devices else route
        if not devices:
            bridge.device_catalog()
    else:
        bridge.catalog()
        result = route
    editor = bridge.editor
    if (not isinstance(editor, dict)
            or expected and (editor.get("process_id"), editor.get("creation_filetime")) != expected):
        raise ValueError("Pro 连接的 PID 或创建时间已变化")
    if bridge.project != project or ("project_path" in editor and local_project_path(editor["project_path"]) != project):
        if expected:
            return None
        raise ValueError("McgsPro 当前打开的工程路径与所选工程不一致")
    if opts.get("connection") and _connection_file(str(connection)).read_bytes() != raw:
        raise ValueError("核验期间 McgsPro 连接回执已变化")
    return result


def _pro_reason(error):
    from engine.core.errors import user_message
    message = user_message(error)
    if isinstance(error, PermissionError) or any(token in message.casefold() for token in
            ("winerror 5", "access denied", "access is denied", "permission denied", "拒绝访问", "权限不足")):
        return "访问 McgsPro 权限不足，请以相同权限运行同步助手与 McgsPro"
    if "unsaved" in message.casefold():
        return "McgsPro 工程有未保存的更改，请先保存后重试"
    if ("incorrect pro editor/project identity" in message.casefold()
            or "scope 或工程身份不符" in message):
        return "McgsPro 打开的工程与所选路径不一致，请核对同名副本"
    return "McgsPro 桥接连接失败，" + message


def _online_pro(binding, project, work, *, devices=False, catalog_only=False):
    with _ATTACH:
        if any(binding.hmi_options.get(k) for k in ("connection", "scope_config", "scope_sha256")):
            return _verify_pro(binding, project, devices=devices, catalog_only=catalog_only)
        try:
            running = dict(_pro_processes())
        except OSError as exc:
            raise ValueError(_pro_reason(exc)) from exc
        if not running:
            return None
        work.mkdir(parents=True, exist_ok=True)
        matches, failures = [], []
        for pid, created in sorted(running.items()):
            try:
                connection = _prepare_pro(work, pid, created)
                candidate = replace(binding, hmi_options=dict(binding.hmi_options, connection=str(connection)))
                result = _verify_pro(candidate, project, expected=(pid, created), devices=devices, catalog_only=catalog_only)
                if result is not None:
                    matches.append((pid, created, result))
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                if str(exc).strip() == "PRO_OTHER_PROJECT":
                    continue
                failures.append(f"PID {pid}，{_pro_reason(exc)}")
        if len(matches) > 1:
            raise _AmbiguousProject("多个 McgsPro 实例打开了同一工程，请指定唯一连接或先关闭重复实例")
        if not matches:
            if not failures:
                return None
            raise ValueError("已检测到 McgsPro，但无法核实所选工程。" + "；".join(failures))
        if failures and not (devices and catalog_only):
            raise _AmbiguousProject("仍有 McgsPro 实例无法核实，请指定唯一连接或先排除未决实例。" + "；".join(failures))
        pid, created, result = matches[0]
        if dict(_pro_processes()) != running:
            raise ValueError("McgsPro 进程已变化，请重新连接")
        return result


def resolve_route(binding: BindingConfig, work_root) -> BindingConfig:
    """Resolve the execution mode for one operation without changing the ledger."""
    mode = _mode(binding.hmi_mode)
    decision = evaluate_driver_compatibility(binding.plc_platform, binding.hmi_platform,
                                             binding.hmi_driver, mode)
    if not decision["compatible"] or not decision["real_write_supported"]:
        raise ValueError(decision["reason"])
    project = _project(binding)
    stu = binding.hmi_platform == "mcgs_stu"
    offline = "offline_mcs" if stu else "offline_mcp"
    if mode != offline:
        try:
            discover = _online_stu if stu else _online_pro
            online = discover(binding, project, Path(work_root).resolve() / "connections")
        except _AmbiguousProject:
            raise
        except (RuntimeError, OSError, ValueError) as exc:
            if mode != "auto":
                raise ValueError(f"无法核实在线工程，请确认目标工程已在 MCGS 中打开。{exc}") from exc
            if not stu:
                try:
                    assert_offline_available(binding)
                except ValueError:
                    raise ValueError(f"工程被占用，无法核实 McgsPro 在线连接。{exc}") from exc
                return replace(binding, hmi_mode=offline)
            online = None
        if online:
            return online
        if mode != "auto":
            editor = "McgsStu" if stu else "McgsPro"
            raise ValueError(f"未检测到 {editor} 已打开指定工程，请先打开该工程并核对在线连接，或改用「自动选择」")
    assert_offline_available(binding)
    return replace(binding, hmi_mode=offline)
