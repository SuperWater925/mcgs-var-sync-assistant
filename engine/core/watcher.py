"""Debounced TIA save notifications with a stat-only fallback."""
from __future__ import annotations

import logging
import math
import os
from pathlib import Path
import re
from threading import Event, Lock, Thread, current_thread
from time import monotonic, sleep
from typing import Callable


DEFAULT_DEBOUNCE_SECONDS = 0.12
DEFAULT_POLL_INTERVAL = 0.04


class _DirectoryFeed:
    """Overlapped nonrecursive directory waits. Changes are hints, never saves.

    Keep each buffer and OVERLAPPED alive until completion, even on shutdown.
    Startup arms the first requests and the watcher thread takes ownership.
    stop() just sets a Win32 event.
    """

    def __init__(self, directories):
        import ctypes as ct
        from ctypes import wintypes as wt

        class Overlapped(ct.Structure):
            _fields_ = [("Internal", ct.c_size_t), ("InternalHigh", ct.c_size_t),
                        ("Offset", wt.DWORD), ("OffsetHigh", wt.DWORD), ("hEvent", wt.HANDLE)]

        api = ct.WinDLL("kernel32", use_last_error=True)
        H, D, P, B = wt.HANDLE, wt.DWORD, wt.LPVOID, wt.BOOL
        api.CreateFileW.argtypes = [wt.LPCWSTR, D, D, P, D, D, H]
        api.CreateFileW.restype = H
        api.CreateEventW.argtypes = [P, B, B, wt.LPCWSTR]
        api.CreateEventW.restype = H
        api.ReadDirectoryChangesW.argtypes = [H, P, D, B, D, P, P, P]
        api.GetOverlappedResult.argtypes = [H, P, ct.POINTER(D), B]
        api.CancelIoEx.argtypes = [H, P]
        api.WaitForMultipleObjects.argtypes = [D, ct.POINTER(H), B, D]
        api.WaitForMultipleObjects.restype = D
        for function in (api.SetEvent, api.ResetEvent, api.CloseHandle):
            function.argtypes = [H]
        self.ct, self.api = ct, api
        self.requests = []
        self.stop_event = api.CreateEventW(None, True, False, None)
        if not self.stop_event:
            raise ct.WinError(ct.get_last_error())
        try:
            for directory in directories:
                buf = ct.create_string_buffer(8192)
                # LIST_DIRECTORY, share read/write/delete, backup semantics + overlapped
                handle = api.CreateFileW(str(directory), 1, 7, None, 3, 0x42000000, None)
                if handle == H(-1).value:
                    raise ct.WinError(ct.get_last_error())
                event = api.CreateEventW(None, True, False, None)
                if not event:
                    error = ct.get_last_error()
                    api.CloseHandle(handle)
                    raise ct.WinError(error)
                self.requests.append((handle, buf, Overlapped(hEvent=event)))
                self._arm(*self.requests[-1])
            events = [self.stop_event] + [ov.hEvent for _, _, ov in self.requests]
            self.events = (H * len(events))(*events)
        except BaseException:
            self.close()
            raise

    def _arm(self, handle, buf, ov):
        ct = self.ct
        if not self.api.ResetEvent(ov.hEvent):
            raise ct.WinError(ct.get_last_error())
        # FILE_NAME | SIZE | LAST_WRITE. No subtree or content enumeration.
        if not self.api.ReadDirectoryChangesW(handle, buf, len(buf), False, 0x19,
                                              None, ct.byref(ov), None):
            raise ct.WinError(ct.get_last_error())

    def wait(self, seconds):
        ct = self.ct
        result = self.api.WaitForMultipleObjects(len(self.events), self.events, False,
                                                  math.ceil(seconds * 1000))
        if result in (0, 258):  # stop / timeout
            return
        if not 1 <= result <= len(self.requests):
            raise ct.WinError(ct.get_last_error())
        handle, buf, ov = self.requests[result - 1]
        length = ct.c_ulong()
        if not self.api.GetOverlappedResult(handle, ct.byref(ov), ct.byref(length), False):
            raise ct.WinError(ct.get_last_error())
        # Rearm before resampling known paths. This also handles buffer overflow
        # (successful completion with length zero) without parsing partial names.
        self._arm(handle, buf, ov)

    def wake(self):
        self.api.SetEvent(self.stop_event)

    def close(self):
        ct = self.ct
        for handle, _, ov in self.requests:
            if self.api.CancelIoEx(handle, ct.byref(ov)):
                self.api.GetOverlappedResult(handle, ct.byref(ov), ct.byref(ct.c_ulong()), True)
            self.api.CloseHandle(handle)
            self.api.CloseHandle(ov.hEvent)
        self.api.CloseHandle(self.stop_event)


def _check_read_sharing(path: Path) -> None:
    """Probe a live export input once. Don't read the data or acquire a lock."""
    if os.name != "nt":
        return
    import ctypes as ct
    from ctypes import wintypes as wt
    api = ct.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
    api.CreateFileW.restype = wt.HANDLE
    api.CloseHandle.argtypes = [wt.HANDLE]
    api.CloseHandle.restype = wt.BOOL
    # GENERIC_READ, SHARE_READ | SHARE_WRITE | SHARE_DELETE, OPEN_EXISTING.
    # Never block the editor's own persistent shared writer or rename/replace.
    handle = api.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x80, None)
    if handle == wt.HANDLE(-1).value:
        raise ct.WinError(ct.get_last_error())
    if not api.CloseHandle(handle):
        raise ct.WinError(ct.get_last_error())


def wait_for_saved_project(path: str | Path, *, timeout=None, retry=0.1) -> None:
    """Live TIA watch exports only, after the stat-only watcher has debounced.

    Read sharing alone isn't proof of a saved revision. The collector must
    still reject unsaved or moving projects and verify the before/after view.
    """
    project = Path(path)
    if timeout is None:
        timeout = float(os.environ.get("TIA_SAVE_TIMEOUT", 15))
    data = project.parent / "System" / "PEData.plf"
    inputs = (project, data) if data.exists() or project.suffix.lower().startswith(".ap") else (project,)
    if not math.isfinite(timeout) or timeout < 0 or not math.isfinite(retry) or retry <= 0:
        raise ValueError("无效的保存稳定性检查超时或重试间隔")

    def stamp():
        return tuple((s.st_ino, s.st_mtime_ns, s.st_size) for s in map(os.stat, inputs))

    until = monotonic() + timeout
    previous = None
    pending = False
    while True:
        try:
            before = stamp()
            for source in inputs:
                _check_read_sharing(source)
            if stamp() == before and (not pending or previous == before):
                return
            previous = before
        except OSError as error:
            if not isinstance(error, FileNotFoundError) and getattr(error, "winerror", None) not in (32, 33):
                raise
            previous = None
        pending = True
        remaining = until - monotonic()
        if remaining <= 0:
            raise TimeoutError("博图工程文件尚未保存稳定或写入锁未释放，请保存完成后重新扫描")
        sleep(min(retry, remaining))


class ProjectWatcher:
    """Watch one TIA project and serialize its sync callbacks.

    The cheap polling thread stays responsive during a slow collection. A single
    pending deadline represents every save since the last submitted callback.
    Stopping discards that deadline but never interrupts an in-flight sync.
    """

    def __init__(
        self,
        project_path: str | Path,
        callback: Callable[[], None],
        *,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        on_error: Callable[[Exception], None] | None = None,
    ):
        if not math.isfinite(debounce_seconds) or debounce_seconds < 0:
            raise ValueError("debounce_seconds must be finite and nonnegative")
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("poll_interval must be finite and positive")

        # The quiet-state poller only stats two names in System. During a
        # save burst also observe the explicitly named .apXX project's stamp.
        root = Path(project_path)
        self._ap_file = None
        if re.fullmatch(r"\.(?:ap|als|ams|zap)\d+(?:_\d+)?", root.suffix, re.IGNORECASE):
            self._ap_file = root
            root = root.parent
        self.targets = tuple(root / "System" / name for name in ("PEData.plf", "PEData.idx"))
        self.callback = callback
        self.on_error = on_error
        self.debounce_seconds = debounce_seconds
        self.poll_interval = poll_interval
        self.last_dispatch_ms: int | None = None
        self._lock = Lock()
        self._stop = Event()
        self._poller: Thread | None = None
        self._worker: Thread | None = None
        self._feed: _DirectoryFeed | None = None

    @property
    def backend(self):
        return "ReadDirectoryChangesW" if self._feed else "polling"

    @property
    def running(self) -> bool:
        with self._lock:
            return not self._stop.is_set() and self._poller is not None and self._poller.is_alive()

    def _sample(self) -> tuple[tuple[int, int] | None, ...]:
        result = []
        for path in self.targets:
            try:
                info = os.stat(path)
            except FileNotFoundError:
                result.append(None)
            else:
                result.append((info.st_mtime_ns, info.st_size))
        return tuple(result)

    def start(self) -> ProjectWatcher:
        """Sample before returning, so an immediate first save isn't missed."""
        with self._lock:
            if self._poller and self._poller.is_alive() and not self._stop.is_set():
                return self
            if any(t and t.is_alive() for t in (self._poller, self._worker)):
                raise RuntimeError("Watcher still stopping")
            if type(self) is ProjectWatcher and getattr(os, "name", None) == "nt":
                directories = [self.targets[0].parent]
                if self._ap_file:
                    directories.append(self._ap_file.parent)
                try:
                    self._feed = _DirectoryFeed(directories)
                except (OSError, AttributeError):
                    logging.debug("TIA notification unavailable, using polling", exc_info=True)
            try:
                initial = self._sample()
                self._stop.clear()
                self._poller = Thread(target=self._run, args=(initial,), daemon=True, name="TIA-watch")
                self._poller.start()
            except BaseException:
                self._release_feed()
                raise
        return self

    def stop(self, wait: bool = False) -> None:
        """Cancel pending syncs. Use wait=True outside callback locks to drain."""
        with self._lock:
            self._stop.set()
            if self._feed:
                self._feed.wake()
            threads = self._poller, self._worker
        if wait:
            for thread in threads:
                if thread and thread is not current_thread():
                    thread.join()

    def _report(self, error: Exception) -> None:
        if self.on_error:
            try:
                self.on_error(error)
            except Exception:
                logging.exception("TIA watcher error handler failed")
        else:
            logging.exception("TIA watcher failed")

    def _sync(self) -> None:
        try:
            self.callback()
        except Exception as error:
            self._report(error)

    def _release_feed(self):
        if self._feed:
            self._feed.close()
            self._feed = None

    def _run(self, initial):
        try:
            self._poll(initial)
        finally:
            with self._lock:
                self._release_feed()

    def _wait(self, deadline, failed):
        # Even on a notification-capable volume, resample periodically to
        # recover from a replaced directory, dropped events or a stale handle.
        delay = self.poll_interval
        if deadline is not None:
            remaining = deadline - monotonic()
            # An expired deadline with a busy worker should not busy-spin.
            delay = min(delay, remaining if remaining > 0 else 0.02)
        if self._feed:
            try:
                self._feed.wait(1.0 if deadline is None and not failed else min(1.0, delay))
                return self._stop.is_set()
            except OSError:
                logging.debug("TIA notification lost, using polling", exc_info=True)
                with self._lock:
                    self._release_feed()
                return self._stop.is_set()
        return self._stop.wait(delay)

    def _poll(self, previous: tuple) -> None:
        deadline = first_change = project_stamp = None
        failed = False
        while not self._wait(deadline, failed):
            try:
                current = self._sample()
                active = deadline is not None or previous != current
                stamp = None
                if active and self._ap_file is not None:
                    try:
                        info = os.stat(self._ap_file)
                        stamp = info.st_mtime_ns, info.st_size
                    except FileNotFoundError:
                        pass  # Save-as/replace or detached fixture.
            except OSError as error:
                # A transient access error is not evidence that a file vanished.
                if not failed:
                    self._report(error)
                failed = True
                continue
            now = monotonic()
            if active and (failed or previous != current or project_stamp != stamp):
                if first_change is None:
                    first_change = now
                project_stamp = stamp
                previous = current
                deadline = now + self.debounce_seconds
            failed = False
            if deadline is None or now < deadline:
                continue
            with self._lock:
                if self._stop.is_set():
                    return
                if self._worker and self._worker.is_alive():
                    continue
                self.last_dispatch_ms = round((now - first_change) * 1000)
                self._worker = Thread(target=self._sync, daemon=True, name="TIA-sync")
                self._worker.start()
                deadline = first_change = project_stamp = None


class SingleFileWatcher(ProjectWatcher):
    """Reuse the serialized debounce loop for a single tabular or XML source."""

    def __init__(self, project_path, callback, **options):
        super().__init__(project_path, callback, **options)
        self.targets = (Path(project_path),)
