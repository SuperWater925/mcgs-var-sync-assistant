"""One serialized UTF-8 JSONL pipe per engine, shared by CPU inspection and export."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import subprocess
import tempfile
from threading import Lock, Thread
from uuid import uuid4


SCHEMA = "tia-openness-collector/v1"
_LOG = logging.getLogger(__name__)


def _default_collector() -> Path:
    project = Path(__file__).resolve().parents[3] / "collectors/TiaOpennessCollector"
    paths = [project / "bin" / build / "net48/TiaOpennessCollector.exe" for build in ("Release", "Debug")]
    return next((path for path in paths if path.is_file()), paths[0])


def _pump(stream, inbox=None):
    """Drain both pipes concurrently. A queue belongs to exactly one child."""
    try:
        for line in stream:
            if inbox is not None:
                inbox.put(line)
            else:
                _LOG.warning("TIA daemon: %s", line.decode("utf-8", errors="replace").rstrip())
    except (ValueError, OSError):
        pass  # A pipe may already be closed during teardown.
    finally:
        if inbox is not None:
            inbox.put(None)


class TiaDaemonClient:
    """Lazy, synchronous client. A valid negative reply is never retried.

    Only a collector which rejects 'daemon' before receiving any project
    command gets the legacy one-shot path. A lost reply on an established
    pipe is handled by one fresh child and a fresh correlation ID.
    """

    def __init__(self, collector_path=None, *, startup_timeout=None, request_timeout=None):
        self._collector_path = Path(collector_path).resolve() if collector_path else None
        self._startup_timeout = float(os.environ.get("TIA_STARTUP_TIMEOUT", 60)) if startup_timeout is None else startup_timeout
        self._timeout = float(os.environ.get("TIA_REQUEST_TIMEOUT", 600)) if request_timeout is None else request_timeout
        self._lock = Lock()
        self._process = self._work = self._inbox = None
        self._threads = ()
        self._legacy = self._closed = False

    @property
    def collector_path(self):
        # Replaying XML and using other PLC platforms do not need a collector.
        if self._collector_path is None:
            self._collector_path = _default_collector()
        return self._collector_path

    @property
    def pid(self):
        child = self._process
        return child.pid if child is not None and child.poll() is None else None

    def _receive(self, timeout):
        try:
            line = self._inbox.get(timeout=timeout)
        except Empty as exc:
            raise TimeoutError("博图常驻采集器响应超时") from exc
        if not line:
            raise ConnectionError("博图常驻采集器管道已断开")
        try:
            response = json.loads(line.decode("utf-8-sig"))
        except (UnicodeError, ValueError) as exc:
            raise ConnectionError("博图常驻采集器返回无效的 UTF-8 JSON") from exc
        if not isinstance(response, dict) or type(response.get("ok")) is not bool:
            raise ConnectionError("博图常驻采集器回执格式异常")
        return response

    def _start(self):
        self._work = tempfile.TemporaryDirectory(prefix="PlcMcgsSync-TIA-daemon-")
        self._inbox = SimpleQueue()
        child = self._process = subprocess.Popen(
            [str(self.collector_path), "daemon"], cwd=self._work.name, shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self._threads = (Thread(target=_pump, args=(child.stdout, self._inbox), daemon=True),
                         Thread(target=_pump, args=(child.stderr,), daemon=True))
        for thread in self._threads:
            thread.start()
        ready = self._receive(self._startup_timeout)
        if not ready["ok"] and ready.get("error_code") in ("INVALID_ARGUMENT", "UNKNOWN_COMMAND"):
            self._legacy = True
            self._dispose()
            return
        if (not ready["ok"] or ready.get("command") != "daemon" or ready.get("event") != "ready"
                or ready.get("schema") != SCHEMA or ready.get("pid") != child.pid):
            raise ConnectionError("博图常驻采集器就绪回执与子进程不符")

    def _exchange(self, command, fields, timeout):
        request_id = uuid4().hex
        line = json.dumps(dict(fields, id=request_id, command=command), ensure_ascii=False,
                          allow_nan=False, separators=(",", ":"))
        stream = self._process.stdin
        stream.write((line + "\n").encode("utf-8"))
        stream.flush()
        result = self._receive(timeout)
        if (result.get("id") != request_id or result.get("command") != command
                or (command not in ("disconnect", "shutdown") and result.get("schema") != SCHEMA)):
            raise ConnectionError("博图常驻采集器响应与请求不匹配")
        return result

    def request(self, command: str, **fields) -> dict | None:
        """Return the collector reply, or None for pre-daemon executables."""
        with self._lock:
            if self._closed:
                raise RuntimeError("博图采集器已关闭")
            if self._legacy:
                return None
            for attempt in range(2):
                try:
                    if self.pid is None:
                        self._dispose()
                        self._start()
                    if self._legacy:
                        return None
                    return self._exchange(command, fields, self._timeout)
                except (FileNotFoundError, PermissionError):
                    self._dispose()
                    raise
                except OSError as exc:
                    self._dispose()
                    if attempt:
                        raise RuntimeError(f"博图常驻采集器 {command} 通信失败，重建一次后仍未收到有效回执。{exc}") from exc
                    _LOG.warning("TIA daemon pipe lost on %s, reconnecting once: %s", command, exc)

    def _dispose(self):
        child, self._process = self._process, None
        if child is not None:
            try:
                child.stdin.close()  # EOF also asks the collector to release its pool.
            except OSError:
                pass
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                # Only the exact Popen handle we created, never an editor PID.
                child.kill()
                child.wait()
            for thread in self._threads:
                thread.join()
            child.stdout.close()
            child.stderr.close()
            self._threads = ()
            self._inbox = None
        if self._work is not None:
            self._work.cleanup()
            self._work = None

    def close(self):
        with self._lock:
            self._closed = True
            try:
                if self.pid is not None:
                    result = self._exchange("shutdown", {}, 5)
                    if not result["ok"]:
                        _LOG.warning("TIA daemon shutdown rejected, closing stdin")
            except OSError as exc:
                _LOG.warning("TIA daemon shutdown via EOF: %s", exc)
            finally:
                self._dispose()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
