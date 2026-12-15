"""One isolated, sequential Stu CLI interpreter. Never re-submit a command.

Only the owner's private anonymous pipes accept work.  The original CLI still
parses every command, binds the connection and validates the response. The
interpreter is disposable on a scope change, deadline or pipe failure.
"""
from __future__ import annotations

import atexit
from contextlib import redirect_stderr, redirect_stdout
import importlib
from importlib.machinery import PathFinder, SourceFileLoader
import io
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import subprocess
import sys
import tempfile
import threading
import traceback
from uuid import uuid4

if __name__ == "__main__":
    # -I excludes the cwd, including when cwd is an untrusted receipt folder.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from engine.bridge_paths import bridge_root
from engine.adapters.hmi import stu_python as cli


class _DeliveryReader:
    """Limit buffered reads only for the audited, file-only layout module.

    The installed sync CLI deliberately unloads this module before each
    sync. Install this finder only in the private worker. Other versions
    and all other imports retain their original behaviour.
    """
    audited = "073b9a490b5284b43e4cc87ef32e15e79cafe6e9138393fe9d75d0a04d47617d"

    def __init__(self, script):
        self.source = script.parent / "assets/pro-native-bridge/client/native_delivery_config.py"

    def find_spec(self, fullname, path=None, target=None):
        if fullname != "native_delivery_config":
            return None
        spec = PathFinder.find_spec(fullname, path)
        if (not spec or not isinstance(spec.loader, SourceFileLoader)
                or Path(spec.origin) != self.source or cli.file_sha(self.source) != self.audited):
            return spec
        execute = spec.loader.exec_module

        def load(module):
            execute(module)
            original = module._regular

            def bounded(file, maximum):
                # read(INT_MAX+1) allocates 2 GiB even for a 1 KiB scope
                # file. Only tighten the limit. The vendor still reads one
                # byte past it, checks stat/fstat before and after, rejects
                # size changes and verifies every required digest.
                return original(file, min(maximum, file.stat().st_size))

            module._regular = bounded

        spec.loader.exec_module = load
        return spec


def _env(values):
    # Avoid thousands of Windows SetEnvironmentVariable calls per round.
    for key in os.environ.keys() - values.keys():
        del os.environ[key]
    for key, value in values.items():
        if os.environ.get(key) != value:
            os.environ[key] = value


def _invoke(script, request):
    stdout, stderr = io.StringIO(), io.StringIO()
    old = os.getcwd(), dict(os.environ), sys.argv, sys.path[:], tempfile.tempdir
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            os.chdir(request["cwd"])
            _env(request["env"])
            tempfile.tempdir = None
            if request["op"] == "jet-read":
                # Fixed-name private copy only. Never enter the ACE mutation branch.
                from engine.adapters.hmi.mcgs_stu_cleanup import _worker
                job = request["job"]
                if (job["operations"] or job.get("mixed") or job.get("dry_run") is not True
                        or Path(job["skill"]).resolve() != script.parent):
                    raise ValueError("只允许使用当前技能读取 Stu 隔离副本")
                # native_tool installs this sibling path at first import only.
                sys.path.insert(0, str(script.parent / "scripts" / "native"))
                if job.get("read_kind") == "comment_proof":
                    from engine.adapters.hmi.stu_comment_proof import _expected_objdata
                    return dict(returncode=0, inventory=_expected_objdata(job))
                if job.get("read_kind") == "references":
                    from engine.core.hmi_reference_scanner import _read_native
                    payload = _read_native(Path("source.MCS"), script.parent / "scripts" / "native")
                    return dict(returncode=0, inventory=payload)
                if job.get("read_kind") == "freetag_xml":
                    from engine.adapters.hmi.mcgs_stu_freetag import _worker as read_xml
                    return dict(returncode=0, inventory=read_xml(dict(skill=job["skill"], inspect_xml=True)))
                return dict(returncode=0, inventory=_worker(job))
            code = cli._main(script, *request["args"])
        except SystemExit as exc:
            code = exc.code
        except Exception:
            traceback.print_exc()
            code = 1
        finally:
            cwd, env, sys.argv, sys.path[:], tempfile.tempdir = old
            os.chdir(cwd)
            _env(env)
        if code is None:
            code = 0
        elif not isinstance(code, int):
            print(code, file=stderr)
            code = 1
    return dict(returncode=int(code), stdout=stdout.getvalue(), stderr=stderr.getvalue())


def _serve(script):
    pipe = sys.stdin.buffer
    sys.stdin = io.StringIO()
    scripts = script.parent / "scripts"
    sys.path.insert(0, str(scripts))
    sys.meta_path.insert(0, _DeliveryReader(script))
    # Preload the parsers only. No connection reads, PID discovery or queue
    # submissions occur until the engine actually asks for an operation.
    for name in ("stu_native_client", "sync_plc_to_hmi_online"):
        if (scripts / (name + ".py")).is_file():
            importlib.import_module(name)
    if (scripts / "native_tool.py").is_file():
        paths = sys.path[:]
        try:
            with redirect_stdout(io.StringIO()):
                for name in ("native_tool", "mcs_device_s7plus", "mcs_device_freetag",
                             "sync_plc_to_hmi_offline", "engine.adapters.hmi.mcgs_stu_cleanup"):
                    importlib.import_module(name)
        except ImportError:
            # A minimal delivery can still perform ordinary online reads.
            pass
        finally:
            sys.path[:] = paths
    for line in pipe:
        request = json.loads(line)
        response = {"id": request["id"], "pid": os.getpid()}
        if request["op"] in ("run", "jet-read"):
            response.update(_invoke(script, request))
        elif request["op"] != "ready":
            raise ValueError("不支持的 Stu 客户端请求")
        print(json.dumps(response, ensure_ascii=False, separators=(",", ":")), flush=True)
        # Do not retain the previous request's HMAC key between calls.
        del line, request, response


def _pump(child, pending):
    while (job := pending.get()) is not None:
        wire, result = job
        try:
            child.stdin.write(wire)
            child.stdin.flush()
            result.put(child.stdout.readline())
        except OSError:
            result.put(b"")
            return
        finally:
            del wire, result, job


class _Client:
    def __init__(self, script):
        # Authenticate before loading the native parsers, even if the ZIP
        # includes a legacy PowerShell entry point. No check per queue call.
        from engine.bridge_paths import portable_bundle
        portable_bundle(script.parent)
        self.script = script
        self.connection = None
        self.pending = SimpleQueue()
        self.child = subprocess.Popen(
            [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), str(script)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=Path(__file__).resolve().parent, shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.thread = threading.Thread(target=_pump, args=(self.child, self.pending),
                                       name="Stu-CLI-pipe", daemon=True)
        self.thread.start()
        try:
            self.exchange("ready", 20)
        except BaseException:
            self.close(abort=True)
            raise

    def exchange(self, op, timeout, **fields):
        uid = uuid4().hex
        request = json.dumps(dict(fields, op=op, id=uid), separators=(",", ":"), ensure_ascii=False)
        result = SimpleQueue()
        self.pending.put(((request + "\n").encode("utf-8"), result))
        try:
            response = json.loads(result.get(timeout=timeout))
        except Empty:
            raise subprocess.TimeoutExpired("Stu 常驻客户端超时，请核对原请求，禁止重放", timeout) from None
        except ValueError:
            raise RuntimeError("Stu 常驻客户端回执中断，请核对原请求，禁止重放") from None
        if (not isinstance(response, dict) or response.get("id") != uid
                or response.get("pid") != self.child.pid):
            raise RuntimeError("Stu 常驻客户端回执身份不符，请核对原请求，禁止重放")
        return response

    def close(self, *, abort=False):
        self.pending.put(None)
        if abort and self.child.poll() is None:
            self.child.kill()  # Only this private interpreter, never an editor.
        self.thread.join()
        try:
            self.child.stdin.close()  # EOF releases the idle worker.
        except OSError:
            pass
        try:
            self.child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait()
        self.child.stdout.close()


_lock = threading.Lock()
_client: _Client | None = None


def _get(script, connection=None):
    global _client
    # The native queue forbids switching its delivery scope in one process.
    # Perform rotation only BEFORE dispatch. A command is never retried.
    if _client and (_client.script != script or _client.child.poll() is not None
                    or connection and _client.connection not in (None, connection)):
        _client.close()
        _client = None
    if _client is None:
        _client = _Client(script)
    if connection:
        _client.connection = connection
    return _client


def warm_stu(script=None) -> int:
    if script is None:
        script = bridge_root() / "run.ps1"
    with _lock:
        return _get(cli.dispatcher(script)).child.pid


def read_stu_data(folder, root, kind):
    return read_stu_copy(folder, dict(skill=str(root), read_kind=kind, operations=[], dry_run=True))


def read_stu_copy(folder, job):
    """Use the existing sequential client without rebinding its queue."""
    global _client
    script = cli.dispatcher(Path(job["skill"]) / "run.ps1")
    with _lock:
        client = _get(script)
        try:
            result = client.exchange("jet-read", 180, cwd=str(folder), env=dict(os.environ), job=job)
        except BaseException:
            _client = None
            client.close(abort=True)
            raise
    if result["returncode"]:
        from engine.core.errors import process_json
        process_json(subprocess.CompletedProcess([], 1, result["stdout"], result["stderr"]), stage="Stu Jet 只读回读")
    return result["inventory"]


def run_stu(argv, *, cwd, env, timeout) -> subprocess.CompletedProcess[str]:
    global _client
    argv = list(map(str, argv))
    if len(argv) < 8 or argv != cli.direct_argv(*argv[6:]):
        raise ValueError("仅支持经过校验的 Stu Python 客户端命令")
    script = cli.dispatcher(argv[6])
    work = Path(cwd).resolve(strict=True)
    args = argv[7:]
    with _lock:
        connection = None
        if "--connection" in args and args[-1] != "--connection":
            path = work / args[args.index("--connection") + 1]
            if path.is_file():
                connection = cli.file_sha(path)
        client = _get(script, connection)
        try:
            result = client.exchange("run", timeout, cwd=str(work), args=args,
                                     env=dict(os.environ if env is None else env))
            return subprocess.CompletedProcess(argv, result["returncode"], result["stdout"], result["stderr"])
        except BaseException:
            _client = None
            client.close(abort=True)
            raise


def close_stu():
    global _client
    with _lock:
        if _client:
            _client.close()
            _client = None


if __name__ == "__main__":
    _serve(Path(sys.argv[1]).resolve(strict=True))
else:
    atexit.register(close_stu)
