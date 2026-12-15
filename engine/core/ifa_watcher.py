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
_MAX_ENTRIES = 4096
_MAX_DEVICES = 128
_MAX_TARGETS = 512


def _ordered(paths: Iterable[str | Path]) -> tuple[Path, ...]:
    unique = set()
    for value in paths:
        path = Path(value)
        if path.suffix.casefold() not in _EXTENSIONS:
            raise ValueError(f"Unsupported iFA watch target: {path}")
        unique.add(path)
        if len(unique) > _MAX_TARGETS:
            raise OSError("Too many iFA files to monitor; specify explicit targets")
    return tuple(sorted(unique, key=lambda path: (str(path).casefold(), str(path))))


def _discover(project: Path) -> tuple[Path, ...]:
    """Inspect only the solution root, PLC/ and its immediate device directories."""
    suffix = project.suffix.casefold()
    root = project.parent if suffix in _EXTENSIONS else project
    paths = {project} if suffix in _EXTENSIONS else set()
    remaining = _MAX_ENTRIES

    def entries(directory: Path):
        nonlocal remaining
        try:
            listing = os.scandir(directory)
        except (FileNotFoundError, NotADirectoryError):
            return
        with listing:
            for entry in listing:
                remaining -= 1
                if remaining < 0:
                    raise OSError("iFA discovery limit exceeded; specify explicit targets")
                if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                    continue
                yield entry

    def files(directory: Path, extensions: set[str]) -> None:
        for entry in entries(directory):
            if Path(entry.name).suffix.casefold() in extensions and entry.is_file(follow_symlinks=False):
                paths.add(Path(entry.path))

    if suffix == ".inoapp":
        # A rebuild changes the hash embedded in the file name. Stay within
        # the supplied device's directory, even for multi-device solutions.
        if root.parent.name.casefold() == "plc":
            files(root, {".inoapp"})
            files(root.parent.parent, {".fasln"})
        elif root.name.casefold() == "plc":
            files(root, {".inoapp"})
            files(root.parent, {".fasln"})
        else:
            files(root, _EXTENSIONS)
        return _ordered(paths)

    devices = []
    for entry in entries(root):
        name = entry.name.casefold()
        if name == "plc" and entry.is_dir(follow_symlinks=False):
            for child in entries(Path(entry.path)):
                if child.is_dir(follow_symlinks=False):
                    devices.append(Path(child.path))
                    if len(devices) > _MAX_DEVICES:
                        raise OSError("Too many iFA devices; specify explicit targets")
                elif child.name.casefold().endswith(".inoapp") and child.is_file(follow_symlinks=False):
                    paths.add(Path(child.path))
        elif (name.endswith(".inoapp") or (suffix != ".fasln" and name.endswith(".fasln"))):
            if entry.is_file(follow_symlinks=False):
                paths.add(Path(entry.path))
    for device in devices:
        files(device, {".inoapp"})
    return _ordered(paths)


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
    ):
        super().__init__(project_path, callback, debounce_seconds=debounce_seconds,
                         poll_interval=poll_interval, on_error=on_error)
        for interval in (probe_interval, discovery_interval):
            if not math.isfinite(interval) or interval < 0:
                raise ValueError("iFA intervals must be finite and nonnegative")
        if openapi_probe is not None and not callable(openapi_probe):
            raise TypeError("openapi_probe must be callable")
        self.project = Path(project_path)
        self.targets = _discover(self.project) if targets is None else _ordered(targets)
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
            self.targets = _discover(self.project)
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
