"""Local tray IPC. Threaded HTTP, no third-party runtime and no network binding option."""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import ntpath
import re
import os
import socket
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from engine import __version__
from engine.core.errors import TiaCollectorError, report_error, user_message
from engine.core.execution import evidence, public_evidence
from engine.core.orchestrator import Orchestrator
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig, HMI_PLATFORMS, PLC_PLATFORMS, encode

DEFAULT_DB = Path(__file__).resolve().parent / "state" / "registry.sqlite3"
DEFAULT_PORT = 18765
_OBSOLETE_IFA = {"ifa_tool", "ifa_tool_path", "ifa_tool_sha256", "mcgs_ifa_tool", "mcgs_ifa_tool_sha256"}
_LOCAL_PLC_KEYS = _OBSOLETE_IFA | {"tool", "tool_path", "collector_path", "skill_root"}


def _process_started_at():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        times = [wintypes.FILETIME() for _ in range(4)]
        if kernel.GetProcessTimes(kernel.GetCurrentProcess(), *map(ctypes.byref, times)):
            ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            return datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ticks // 10)
    elif sys.platform == "linux":
        try:
            boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                        if line.startswith("btime "))
            ticks = int(Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19])
            return datetime.fromtimestamp(boot + ticks / os.sysconf("SC_CLK_TCK"), timezone.utc)
        except (OSError, StopIteration, IndexError, ValueError):
            pass
    return datetime.now(timezone.utc)


_CODE_ROOT = str(Path(__file__).resolve().parent.parent)
_INSTANCE_ID = uuid.uuid4().hex
_STARTED_AT = _process_started_at().isoformat()


def _check_keys(body, *allowed):
    extra = body.keys() - set(allowed)
    if extra:
        raise ValueError(f"未知请求字段 {sorted(extra)}")


def _local_plc_key(key):
    return key.strip().casefold().lstrip("-").replace("-", "_") in _LOCAL_PLC_KEYS


def _ipc_local_path(source):
    if not isinstance(source, str) or not source.strip():
        raise ValueError("数据源须为非空本机路径")
    raw = source.replace("/", "\\")
    drive, tail = ntpath.splitdrive(raw)
    if (raw.startswith("\\\\.\\") or ":" in tail or "\0" in raw
            or any(re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part, re.I)
                   for part in tail.split("\\"))):
        raise ValueError("请选择常规文件路径，禁止设备路径及备用数据流")
    return Path(source).expanduser().resolve()


def _ipc_filters(filters):
    if any(_local_plc_key(k) for k in filters):
        raise ValueError("HTTP 不可替换引擎的采集器或桥接程序")


def _ipc_binding(binding, *, stored=False):
    if not stored:
        if binding.hmi_options.keys() - {"naming_rules", "device_row", "full_path"}:
            raise ValueError("HTTP 不可指定本机 HMI 连接、工具路径或符号缓存")
        _ipc_filters(binding.plc_filter)
    _ipc_local_path(binding.hmi_project_path)
    if binding.plc_platform != "inovance_ifa" or binding.plc_filter.get("ifa_mode") != "openapi":
        _ipc_local_path(binding.plc_project_path)
    if "raw_root" in binding.plc_filter:
        _ipc_local_path(binding.plc_filter["raw_root"])


def _public_binding(binding):
    filters = {k: v for k, v in binding.plc_filter.items() if not _local_plc_key(k) and k != "raw_root"}
    public = {k: v for k, v in binding.hmi_options.items() if k in ("naming_rules", "device_row", "full_path")}
    try:
        capabilities = evidence(binding)
    except ValueError as exc:
        # Keep legacy configurations visible so users can correct their mode.
        fields = dict(hmi_mode=binding.hmi_mode, execution_mode="read_only", real_write_supported=False,
                      native_compile_verified=False)
        capabilities = dict(fields, receipt=dict(fields, warning=str(exc)))
    return dict(binding.to_dict(), hmi_options=public, plc_filter=filters, **capabilities)


def _public_result(result):
    if not isinstance(result, dict):
        return result
    if "receipt" in result:
        result.update(public_evidence(result))
    if result.get("auto_applied_result"):
        _public_result(result["auto_applied_result"])
    return result


def _alias_rows(body):
    # AliasLockTableIO also accepts local file names. IPC accepts inline data only.
    if len(body) == 1 and "csv" in body and isinstance(body["csv"], (str, bytes)):
        return body["csv"] if isinstance(body["csv"], bytes) else body["csv"].encode("utf-8")
    _check_keys(body, "aliases", "rows")
    if len(body) != 1:
        raise ValueError("请提供 aliases 或 rows 数组")
    rows = body.get("aliases", body.get("rows"))
    if not isinstance(rows, list):
        raise ValueError("对表数据须为 JSON 数组")
    return rows


def dispatch(engine: Orchestrator, method: str, target: str, body: dict):
    parsed = urlsplit(target)
    path = parsed.path.rstrip("/")
    if path == "/api/drivers" and method == "GET":
        _check_keys(body)
        query = {k: vs for k, vs in parse_qs(parsed.query).items()
                 if k in {"plc_platform", "hmi_platform", "hmi_driver", "hmi_mode"}}
        from engine.adapters.hmi import driver_registry
        return driver_registry.driver_catalog(**{key: values[-1] for key, values in query.items()})
    if path == "/api/plc/inspect-cpus" and method == "POST":
        _check_keys(body, "plc_project_path", "plc_platform", "allow_headless_open", "plc_filter")
        if parsed.query:
            raise ValueError("CPU 探测仅接受 JSON 请求体参数")
        project, platform = body.get("plc_project_path"), body.get("plc_platform", "tia_portal")
        if platform not in PLC_PLATFORMS:
            raise ValueError("未知的 PLC 平台")
        filters = body.get("plc_filter", {})
        if not isinstance(filters, dict):
            raise ValueError("plc_filter 必须为对象")
        _ipc_filters(filters)
        if platform != "inovance_ifa" or filters.get("ifa_mode") != "openapi":
            _ipc_local_path(project)
        if "raw_root" in filters:
            _ipc_local_path(filters["raw_root"])
        from engine.adapters.plc.cpu_inspection import inspect_plc_cpus
        return inspect_plc_cpus(project, plc_platform=platform, plc_filter=filters,
                                allow_headless_open=body.get("allow_headless_open", False),
                                collector_path=engine.collector_path, daemon=engine.tia_daemon)
    if path == "/api/hmi/inspect-devices" and method == "POST":
        _check_keys(body, "hmi_project_path", "hmi_platform", "plc_platform")
        if parsed.query:
            raise ValueError("设备探测仅接受 JSON 请求体参数")
        project = body.get("hmi_project_path")
        _ipc_local_path(project)
        if Path(project).suffix.casefold() not in (".mcs", ".mcp"):
            raise ValueError("设备探测仅支持 .MCS 或 .MCP 工程")
        hmi, plc = body.get("hmi_platform"), body.get("plc_platform")
        if (hmi is not None and hmi not in HMI_PLATFORMS) or (plc is not None and plc not in PLC_PLATFORMS):
            raise ValueError("未知的 PLC 或 HMI 平台")
        # Do not resolve links here. The read-only inspector must verify the original path.
        from engine.adapters.hmi import driver_registry
        return driver_registry.inspect_hmi_devices(project, hmi_platform=hmi, plc_platform=plc,
                                                   work_root=engine.root)
    db = engine.db
    if path == "/api/health" and method == "GET":
        return dict(service="PlcMcgsSync.Engine", version=__version__, active_watchers=engine.active_watchers,
                    code_root=_CODE_ROOT, db_path=str(db.path.resolve()),
                    pid=os.getpid(), instance_id=_INSTANCE_ID, python_executable=str(Path(sys.executable).resolve()),
                    process_started_at=_STARTED_AT)
    if path == "/api/events" and method == "GET":
        cursor = int(parse_qs(parsed.query).get("since_id", ["0"])[0])
        if not 0 <= cursor < 2 ** 63:
            raise ValueError("无效的事件游标")
        return dict(events=db.list_events(cursor))
    if path == "/api/bindings":
        if method == "GET":
            # Do not send local bridge options to unauthenticated tray clients.
            return dict(bindings=[_public_binding(b) for b in db.list_bindings()])
        if method == "POST":
            fields = dict(body)
            for key in ("hmi_driver", "hmi_options"):
                if fields.get(key) is None:
                    fields.pop(key, None)
            binding = BindingConfig.from_dict(fields)
            _ipc_binding(binding)
            try:
                previous = db.get_binding(binding.binding_id)
            except KeyError:
                pass
            else:
                # A desktop round trip omits secret settings. Do not silently
                # redirect a CLI-supplied connection or reuse another PLC export.
                _ipc_binding(previous, stored=True)
                if (previous.hmi_platform, _ipc_local_path(previous.hmi_project_path)) == (
                        binding.hmi_platform, _ipc_local_path(binding.hmi_project_path)):
                    private = {k: v for k, v in previous.hmi_options.items() if k not in ("device_row", "naming_rules", "full_path")}
                    binding.hmi_options.update(private)
                if (previous.plc_platform, previous.plc_project_path and _ipc_local_path(previous.plc_project_path)) == (binding.plc_platform, binding.plc_project_path and _ipc_local_path(binding.plc_project_path)):
                    for key, value in previous.plc_filter.items():
                        if key.strip().casefold().lstrip("-").replace("-", "_") in _OBSOLETE_IFA:
                            continue
                        if key == "raw_root" and binding.plc_platform == "inovance_ifa":
                            new = binding.plc_filter
                            old = previous.plc_filter
                            if (new.get("ifa_mode", "offline") == "openapi"
                                    or new.get("ifa_mode", "offline") != old.get("ifa_mode", "offline")
                                    or new.get("ifa_addr") != old.get("ifa_addr")):
                                continue
                        if _local_plc_key(key) or key == "raw_root":
                            binding.plc_filter.setdefault(key, value)
            return dict(binding=_public_binding(engine.save_binding(binding)))
    parts = [unquote(s) for s in path.split("/")]
    if len(parts) >= 4 and parts[:3] == ["", "api", "bindings"]:
        bid = parts[3]
        binding = db.get_binding(bid)
        if method == "POST" and parts[4:] != ["watch", "stop"]:
            _ipc_binding(binding, stored=True)
        if body.keys() & {"hmi_options", "hmi_project_path", "plc_project_path"}:
            raise ValueError("HTTP 不可覆盖真实绑定的路径或本机参数")
        match method, parts[4:]:
            case "DELETE", []:
                engine.delete_binding(bid)
                return dict(deleted_id=bid)
            case "POST", ["scan"]:
                _check_keys(body, "trigger", "raw_root", "force_full", "auto_execute_safe")
                if "raw_root" in body:
                    _ipc_local_path(body["raw_root"])
                    if binding.plc_filter.get("raw_root") != body["raw_root"]:
                        raise ValueError("HTTP 不可覆盖真实绑定的采集目录")
                return _public_result(engine.scan(bid, **body))
            case "POST", ["apply"]:
                _check_keys(body, "run_id", "item_ids", "rename_modes", "dry_run", "allow_static_cleanup",
                            "allow_stu_initialization")
                init = body.get("allow_stu_initialization", False)
                if type(init) is not bool or init and not body.get("item_ids"):
                    raise ValueError("首次关联授权须为布尔值且须明确勾选 item_ids")
                cleanup = body.get("allow_static_cleanup", False)
                if type(cleanup) is not bool:
                    raise ValueError("allow_static_cleanup 须为布尔值")
                if cleanup and not body.get("item_ids"):
                    raise ValueError("静态清理须明确勾选 item_ids")
                return _public_result(engine.apply(bid, **body))
            case "POST", ["adopt-baseline"]:
                _check_keys(body, "run_id")
                if "run_id" in body and (not isinstance(body["run_id"], str) or not body["run_id"].strip()):
                    raise ValueError("run_id 须为非空字符串")
                return engine.adopt_baseline(bid, **body)
            case "GET", ["aliases"]:
                _check_keys(body)
                return engine.aliases(bid)
            case "POST", ["aliases", "preview"]:
                return engine.preview_aliases(bid, _alias_rows(body))
            case "POST", ["aliases", "apply"]:
                if "preview" in body:
                    _check_keys(body, "preview")
                    preview = body["preview"]
                    if not isinstance(preview, dict):
                        raise ValueError("preview 须为预演结果对象")
                else:
                    preview = engine.preview_aliases(bid, _alias_rows(body))["preview"]
                return engine.apply_aliases(bid, preview)
            case "GET", ["runs"]:
                return dict(runs=db.list_runs(bid))
            case "GET", ["backups"]:
                return dict(backups=db.list_backups(bid))
            case "POST", ["rollback", backup_id]:
                _check_keys(body, "published_copy", "force", "confirm_backup_id")
                if body.get("published_copy") is not None:
                    _ipc_local_path(body["published_copy"])
                return _public_result(engine.rollback(bid, backup_id, **body))
            case "POST", ["watch", action] if action in ("start", "stop"):
                (engine.start_watch if action == "start" else engine.stop_watch)(bid)
                return dict(binding_id=bid, watching=bid in engine.active_watchers)
    raise KeyError(f"未知接口 {method} {path}")


class Handler(BaseHTTPRequestHandler):
    def _reply(self, code, result):
        # Keep private working directories out of error and event messages too.
        root = str(self.server.engine.root.absolute())
        def redact(value):
            if isinstance(value, str):
                return re.sub(re.escape(root) + r'[^\s，。\'"]*', "[引擎内部文件]", value, flags=re.I)
            if isinstance(value, list):
                return [redact(v) for v in value]
            if isinstance(value, dict):
                return {k: redact(v) for k, v in value.items() if k != "simulated"}
            return value
        data = encode(redact(result)).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        limit = int(os.environ.get("PLCMCGSSYNC_MAX_BODY", 128 * 1024 * 1024))
        enc = self.headers.get_all("Transfer-Encoding", [])
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1 or (enc and (lengths or len(enc) != 1 or enc[0].lower() != "chunked")):
            raise ValueError("请求体分帧冲突")
        if enc:
            raw = bytearray()
            while True:
                line = self.rfile.readline(8193)
                size = line.split(b";", 1)[0].strip()
                if not line.endswith(b"\r\n") or not re.fullmatch(b"[0-9a-fA-F]+", size):
                    raise ValueError("无效分块长度")
                n = int(size, 16)
                if n + len(raw) > limit:
                    raise ValueError("请求体过大")
                if not n:
                    from http.client import parse_headers
                    parse_headers(self.rfile)
                    break
                data = self.rfile.read(n)
                if len(data) != n or self.rfile.read(2) != b"\r\n":
                    raise ValueError("请求分块不完整")
                raw.extend(data)
        else:
            length = int(lengths[0]) if lengths else 0
            if not 0 <= length <= limit:
                raise ValueError("请求体长度无效")
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("请求体不完整")
        if not raw:
            return {}
        if self.headers.get_content_type() in ("text/csv", "application/csv", "text/tab-separated-values"):
            if urlsplit(self.path).path.rstrip("/").endswith(("/aliases/preview", "/aliases/apply")):
                return {"csv": bytes(raw)}
        if self.headers.get_content_type() != "application/json":
            raise ValueError("请求体必须为 application/json 或别名 CSV")
        value = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(value, dict):
            raise ValueError("JSON 顶层须为对象")
        return value

    def _matches_instance(self):
        # Compare only to the server's own canonical path. Never open a path
        # supplied in a header, including UNC names and reparse points.
        ids = self.headers.get_all("X-PlcMcgsSync-Instance-Id", [])
        roots = self.headers.get_all("X-PlcMcgsSync-Code-Root", [])
        if ids and ids != [_INSTANCE_ID]:
            return False
        if not roots:
            return True
        if len(roots) != 1 or not roots[0].strip():
            return False
        raw = roots[0]
        try:
            decoded = raw.encode("latin-1").decode("utf-8")
        except UnicodeError:
            decoded = raw
        try:
            # A desktop client can use Uri.EscapeDataString for Unicode paths.
            candidates = (decoded, unquote(decoded, errors="strict"))
        except UnicodeError:
            candidates = (decoded,)
        return any(os.path.normcase(path) == os.path.normcase(_CODE_ROOT) for path in candidates)

    def _route(self):
        hosts = {"127.0.0.1", "localhost", "[::1]"}
        hosts |= {f"{h}:{self.server.server_port}" for h in hosts}
        origin = self.headers.get("Origin", "").casefold()
        if self.headers.get("Host", "").casefold() not in hosts or (origin and origin not in {"http://" + h for h in hosts}):
            self._reply(403, dict(ok=False, error="仅允许本机调用"))
            return
        try:
            health = self.command == "GET" and urlsplit(self.path).path.rstrip("/") == "/api/health"
            if not health and not self._matches_instance():
                self.close_connection = True
                self._reply(409, dict(ok=False, error_code="ENGINE_INSTANCE_MISMATCH",
                                      error="本地服务实例已变更，请重新核验连接后再执行操作",
                                      expected_instance_id=self.headers.get("X-PlcMcgsSync-Instance-Id"),
                                      actual_instance_id=_INSTANCE_ID, actual_code_root=_CODE_ROOT))
                return
            result = dispatch(self.server.engine, self.command, self.path, self._body())
        except KeyError as exc:
            self._reply(404, dict(ok=False, error=report_error(exc)))
        except (ValueError, TypeError, FileNotFoundError) as exc:
            self._reply(400, dict(ok=False, error=report_error(exc)))
        except NotImplementedError as exc:
            self._reply(501, dict(ok=False, error=report_error(exc)))
        except TiaCollectorError as exc:
            self._reply(409, dict(ok=False, error=report_error(exc), error_code=exc.error_code))
        except (OSError, RuntimeError) as exc:
            self._reply(409, dict(ok=False, error=report_error(exc)))
        except Exception as exc:
            logging.exception("IPC request failed")
            self._reply(500, dict(ok=False, error=user_message(exc)))
        else:
            self._reply(200, dict(ok=True, **result))

    do_GET = do_POST = do_DELETE = _route

    def send_error(self, code, message=None, explain=None):
        self._reply(code, dict(ok=False, error=user_message(message or "请求无效")))

    def log_message(self, fmt, *args):
        logging.debug(fmt, *args)


class EngineServer(ThreadingHTTPServer):
    # On shutdown, let request threads finish before closing the SQLite handle.
    daemon_threads = False
    allow_reuse_address = False

    def __init__(self, db_path=DEFAULT_DB, port=DEFAULT_PORT, *, host="127.0.0.1", allow_real_bindings=(), **engine_options):
        host = host.casefold().strip("[]")
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("引擎仅允许监听本机回环地址")
        if host == "::1":
            self.address_family = socket.AF_INET6
        super().__init__((host, port), Handler)
        db = None
        try:
            # Enforce this inside the engine too, including resumed watches
            # and a concurrent CLI changing a binding after dispatch.
            db = RegistryDB(db_path)
            self.engine = Orchestrator(db, allow_real_bindings=allow_real_bindings or (), **engine_options)
            self.engine.resume_watchers()
        except BaseException:
            if db is not None and not hasattr(self, "engine"):
                db.close()
            self.server_close()
            raise

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(30)
        return sock, address

    def server_close(self):
        super().server_close()
        if hasattr(self, "engine"):
            self.engine.close()
            self.engine.db.close()


@contextmanager
def _stop_event(server):
    """One process-local shutdown signal for script and desktop launches."""
    if os.name != "nt":
        yield
        return
    import ctypes as ct
    from ctypes import wintypes as wt
    import threading

    api = ct.WinDLL("kernel32", use_last_error=True)
    api.CreateEventW.argtypes = (ct.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR)
    api.CreateEventW.restype = wt.HANDLE
    api.WaitForSingleObject.argtypes = (wt.HANDLE, wt.DWORD)
    api.WaitForSingleObject.restype = wt.DWORD
    api.CloseHandle.argtypes = (wt.HANDLE,)
    handle = api.CreateEventW(None, False, False, rf"Local\PlcMcgsSync.Stop.{os.getpid()}")
    if not handle:
        logging.warning("无法注册协作退出事件，%s", ct.WinError(ct.get_last_error()))
        yield
        return
    finished = threading.Event()

    def watch():
        while not finished.is_set():
            status = api.WaitForSingleObject(handle, 250)
            if status == 0:
                server.shutdown()
                return
            if status != 258:  # WAIT_TIMEOUT
                logging.warning("等待退出事件失败，%s", ct.WinError(ct.get_last_error()))
                return

    waiter = threading.Thread(target=watch, daemon=True, name="engine-stop")
    waiter.start()
    try:
        yield
    finally:
        finished.set()
        waiter.join()
        api.CloseHandle(handle)


def serve(db_path=DEFAULT_DB, port=DEFAULT_PORT, **options):
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("engine.core.sync_trace").setLevel(logging.INFO)
    with EngineServer(db_path, port, **options) as server, _stop_event(server):
        print(encode(dict(ok=True, service="PlcMcgsSync.Engine", port=server.server_port)), flush=True)
        server.serve_forever()


if __name__ == "__main__":
    from engine.cli import main
    import sys
    raise SystemExit(main(["serve", *sys.argv[1:]]))
