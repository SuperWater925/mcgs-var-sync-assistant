"""Private, serialized JSONL pipe to the detached, pinned x86 G2 worker."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import subprocess
import tempfile
from threading import Lock, Thread
from uuid import uuid4


def g2_timeout():
    """Allow long-running native imports on slower virtual/shared storage."""
    try:
        seconds = float(os.environ.get("MCGS_G2_TIMEOUT", "120"))
    except ValueError:
        return 120.0
    return seconds if math.isfinite(seconds) and seconds > 0 else 120.0


def _pump(stream, replies):
    try:
        for line in stream:
            if replies is None:
                logging.warning("G2: %s", line.decode("utf-8", "replace").rstrip())
            else:
                replies.put(line)
    finally:
        if replies is not None:
            replies.put(None)


class G2Daemon:
    """Only repeat detached conversions, never reuse a crashed job's files."""

    def __init__(self):
        self._lock = Lock()
        self._key = self._child = self._work = self._replies = None
        self._threads = []

    @property
    def pid(self):
        child = self._child
        return child.pid if child and child.poll() is None else None

    def _start(self, key):
        exe, pin, vendor = key
        if hashlib.sha256(exe.read_bytes()).hexdigest() != pin:
            raise ValueError("S7Plus 探针文件已变化，拒绝执行")
        self._work = tempfile.TemporaryDirectory(prefix="g2-daemon-")
        work = self._work.name
        self._replies = SimpleQueue()
        self._key = key
        child = self._child = subprocess.Popen(
            [exe, vendor, "daemon", "--stdio"], cwd=work,
            env={**os.environ, "TEMP": work, "TMP": work},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for stream, queue in ((child.stdout, self._replies), (child.stderr, None)):
            thread = Thread(target=_pump, args=(stream, queue), daemon=True)
            thread.start()
            self._threads.append(thread)

    def _exchange(self, op, timeout=None, **fields):
        request_id = uuid4().hex
        data = json.dumps(dict(fields, id=request_id, op=op), ensure_ascii=False)
        self._child.stdin.write((data + "\n").encode("utf-8"))
        self._child.stdin.flush()
        try:
            line = self._replies.get(timeout=g2_timeout() if timeout is None else timeout)
        except Empty as exc:
            raise TimeoutError("AGLink 常驻探针响应超时") from exc
        try:
            report = json.loads(line or b"")
        except ValueError as exc:
            raise ConnectionError("AGLink 常驻探针连接中断或回执无效") from exc
        if not isinstance(report, dict) or report.get("id") != request_id:
            raise ConnectionError("AGLink 常驻探针请求号不符")
        if "error" in report:
            raise ValueError("AGLink 原厂符号生成失败，请检查编译保存状态及驱动。" + str(report["error"]))
        if (report.get("module_verified") is not True or type(report.get("activation")) is not int
                or report["activation"] < 0):
            raise ValueError("AGLink 原厂初始化或驱动模块核验失败")
        for warning in report.get("warnings", ()):
            logging.warning("G2: %s", warning)
        return report

    def request(self, exe, pin, vendor, *, staged=None, output=None):
        key = (exe, pin, vendor)
        with self._lock:
            for attempt in range(2):
                try:
                    if self.pid is None or self._key != key:
                        self._stop()
                        self._start(key)
                    if staged is None:
                        return self._exchange("ping")
                    # Every request operates exclusively on a private temporary snapshot.
                    out = output.with_name(uuid4().hex + ".aglink")
                    report = self._exchange("generate", input=str(staged), output=str(out))
                except OSError as exc:
                    self._stop()
                    if attempt:
                        raise RuntimeError(f"AGLink 常驻探针重建后仍失败。{exc}") from exc
                    logging.warning("G2 detached worker lost: %s. Restarting once.", exc)
                    continue
                except BaseException:
                    self._stop()
                    raise
                if report.get("load") == "0xFFFA0075" and not os.path.lexists(out):
                    return report
                tree = Path(str(out) + ".tree")
                if (out.is_symlink() or tree.is_symlink()
                        or hashlib.sha256(out.read_bytes()).hexdigest() != report.get("cache_sha256")
                        or hashlib.sha256(tree.read_bytes()).hexdigest() != report.get("tree_sha256")):
                    raise ValueError("AGLink 和原生符号树摘要与探针回执不符")
                tree.rename(Path(str(output) + ".tree"))
                out.rename(output)
                return report

    def _stop(self):
        child = self._child
        if child:
            if child.poll() is None:
                try:
                    self._exchange("shutdown", timeout=0.5)
                    child.wait(timeout=1)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    child.kill()
                    child.wait()
            for thread in self._threads:
                thread.join()
            self._threads.clear()
            for stream in (child.stdin, child.stdout, child.stderr):
                stream.close()
            self._child = None
        if self._work:
            self._work.cleanup()
            self._work = None
        self._key = self._replies = None

    def close(self):
        with self._lock:
            self._stop()
