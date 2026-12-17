"""Low-overhead iFA save detection for .fasln and compiled .inoapp projects."""
from __future__ import annotations

from collections.abc import Callable, Iterable
import json
import math
import os
from pathlib import Path
from time import monotonic

from .watcher import ProjectWatcher


_EXTENSIONS = {".fasln", ".inoapp"}
_EXPORTS = {".json", ".xml"}


def _ordered(paths: Iterable[str | Path]) -> tuple[Path, ...]:
    unique = set()
    for value in paths:
        path = Path(value)
        if path.suffix.casefold() not in _EXTENSIONS | _EXPORTS:
            raise ValueError(f"Unsupported iFA watch target: {path}")
        unique.add(path)
    return tuple(sorted(unique, key=lambda path: (str(path).casefold(), str(path))))


def discover_ifa_files(directory: Path, *, max_entries=None, recursive=True):
    """Scan a selected project tree once, following internal links without loops.

    The root itself may be a share, a junction or a cloud directory. Never
    follow a path out of that root on the strength of a discovered entry.
    """
    limit = int(max_entries if max_entries is not None else
                os.environ.get("MCGS_IFA_SCAN_ENTRIES", 250_000))
    if limit <= 0:
        raise ValueError("汇川目录扫描条目上限必须为正整数")
    root = directory.resolve()
    visited = set()
    pending = [root]
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        try:
            listing = os.scandir(current)
        except (FileNotFoundError, NotADirectoryError):
            continue
        with listing:
            for entry in listing:
                limit -= 1
                if limit < 0:
                    raise OSError("汇川目录过大，请指定子目录或调高 MCGS_IFA_SCAN_ENTRIES")
                try:
                    is_dir = recursive and entry.is_dir()
                    if not is_dir and Path(entry.name).suffix.casefold() not in _EXTENSIONS:
                        continue
                    if not is_dir and not entry.is_file():
                        continue
                    path = Path(entry.path).resolve(strict=True)
                except (FileNotFoundError, NotADirectoryError, RuntimeError):
                    continue
                if not path.is_relative_to(root):
                    continue
                if is_dir:
                    pending.append(path)
                elif path.suffix.casefold() in _EXTENSIONS:
                    yield path


def _discover(project: Path, max_entries=None) -> tuple[Path, ...]:
    suffix = project.suffix.casefold()
    if suffix in _EXPORTS and not project.is_dir():
        return (project,)
    if suffix in _EXTENSIONS and not project.is_dir():
        paths = {project}
        for path in discover_ifa_files(project.parent, max_entries=max_entries,
                                       recursive=suffix == ".fasln"):
            if path.suffix.casefold() == ".inoapp":
                paths.add(path)
        return _ordered(paths)
    return _ordered(discover_ifa_files(project, max_entries=max_entries))


class IfaProjectWatcher(ProjectWatcher):
    """Reuse the TIA debounce and single-flight queue, replacing only its input.

    Pass targets to disable discovery entirely. Otherwise bounded directory
    refreshes catch new build names, even when both mtime and size are unchanged.
    No OpenApi connection is made by default. An optional zero-argument probe
    should have a short timeout and return JSON-compatible revision metadata,
    or None if unavailable. Probe failures never suppress disk notifications.
    """

    def __init__(
        self,
        project_path: str | Path,
        callback: Callable[[], None],
        *,
        debounce_seconds: float = 2.0,
        poll_interval: float = 0.5,
        on_error: Callable[[Exception], None] | None = None,
        openapi_probe: Callable[[], object] | None = None,
        probe_interval: float = 2.0,
        discovery_interval: float = 5.0,
        targets: Iterable[str | Path] | None = None,
        max_entries: int | None = None,
    ):
        super().__init__(project_path, callback, debounce_seconds=debounce_seconds,
                         poll_interval=poll_interval, on_error=on_error)
        for interval in (probe_interval, discovery_interval):
            if not math.isfinite(interval) or interval < 0:
                raise ValueError("iFA intervals must be finite and nonnegative")
        if openapi_probe is not None and not callable(openapi_probe):
            raise TypeError("openapi_probe must be callable")
        # A live-only binding has no disk source. Path("") would watch the
        # entire working directory, including unrelated projects.
        if not project_path and targets is None:
            targets = ()
        self.project = Path(project_path)
        self.max_entries = max_entries
        self.targets = _discover(self.project, max_entries) if targets is None else _ordered(targets)
        self.discovery_interval = discovery_interval
        self._next_discovery = monotonic() + discovery_interval if targets is None else math.inf
        self.openapi_probe = openapi_probe
        self.probe_interval = probe_interval
        self._next_probe = 0.0
        self._last_revision: str | None = None
        self._changes = 0
        self._probe_failed = False
        self._pending_error: Exception | None = None

    def _probe(self) -> None:
        try:
            metadata = self.openapi_probe()
            if metadata is not None:
                revision = json.dumps(metadata, sort_keys=True, allow_nan=False)
                if self._last_revision is not None and self._last_revision != revision:
                    self._changes += 1
                self._last_revision = revision
            self._probe_failed = False
        except Exception as error:
            if not self._probe_failed:
                self._pending_error = error
            self._probe_failed = True

    def _sample(self) -> tuple:
        now = monotonic()
        if now >= self._next_discovery:
            self._next_discovery = now + self.discovery_interval
            self.targets = _discover(self.project, self.max_entries)
        disk = super()._sample()
        if self.openapi_probe is not None and now >= self._next_probe:
            self._next_probe = now + self.probe_interval
            self._probe()
        # start() acquires the lifecycle lock while sampling the baseline. A
        # user error handler may inspect or stop the watcher, so defer until free.
        if self._pending_error is not None and not self._lock.locked():
            error, self._pending_error = self._pending_error, None
            self._report(error)
        return self.targets, disk, self._changes
