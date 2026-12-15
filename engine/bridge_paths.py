"""Resolve the local mcgs-engineering distribution, independent of the CWD."""
from __future__ import annotations

from functools import lru_cache
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import shutil


def powershell_executable() -> str:
    if override := os.environ.get("MCGS_PWSH"):
        return override
    shell = shutil.which("pwsh.exe") or shutil.which("pwsh") or shutil.which("powershell.exe")
    if not shell and os.environ.get("SystemRoot"):
        fallback = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        if fallback.is_file():
            return str(fallback)
    return shell or "pwsh"


def _bundled_root() -> Path:
    return Path(__file__).resolve().parents[1] / "bridges" / "mcgs-engineering"


@lru_cache(maxsize=1)
def _bundle_verifier():
    # Only load the verifier shipped alongside this engine. A pointer may
    # choose a data directory, never the Python code authenticating that data.
    script = _bundled_root() / "scripts/turnkey_bundle.py"
    spec = spec_from_file_location("_mcgs_bundle_verifier", script)
    if not spec or not spec.loader:
        raise ValueError("缺少内置桥接清单校验程序")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def portable_bundle(skill=None) -> Path | None:
    """Return the verified local ZIP payload, or None for a classic installation."""
    root = Path(skill) if skill is not None else bridge_root()
    pointer = root / "turnkey-location.json"
    if not os.path.lexists(pointer):
        if (root / "bundle/bundle.json").is_file():
            raise ValueError("便携桥接包缺少 turnkey-location.json，请重新解压完整安装包。")
        return None
    try:
        if pointer.is_symlink() or pointer.is_junction() or not pointer.is_file():
            raise ValueError("Invalid delivery pointer")
        value = json.loads(pointer.read_bytes())["bundle_root"]
        if isinstance(value, str) and Path(value).is_absolute():
            return None
        verifier = _bundle_verifier()
        selected = verifier.pointer_root(pointer, value)
        bundle, info = verifier.verify_complete(selected)
        if not verifier.is_portable(info) or verifier.skill_directory(bundle, info) != root.resolve():
            raise ValueError("Invalid portable distribution")
        return bundle
    except (KeyError, OSError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError(f"便携桥接包路径或发布摘要校验失败，请重新解压完整安装包。{exc}") from exc


def driver_directory(platform: str) -> Path:
    """Return an untrusted path. The native adapter validates the directory and files."""
    key, product = {"mcgs_stu": ("MCGS_STU_DRIVERS", "McgsStu"),
                    "mcgs_pro": ("MCGS_PRO_DRIVERS", "McgsPro")}[platform]
    if key in os.environ:
        return Path(os.environ[key])
    return Path(os.environ.get("SystemDrive", "C:") + "/") / product / "Program" / "Drivers"


def bridge_root(explicit: str | os.PathLike | None = None) -> Path:
    """A configured directory is authoritative, even when incomplete.

    Never mix scripts from one build with a pointer from another. The caller
    must still validate the required files, delivery digests and capabilities.
    """
    configured = explicit or os.environ.get("MCGS_ENGINEERING_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    bundled = _bundled_root()
    if os.path.lexists(bundled / "turnkey-location.json") or (bundled / "bundle/bundle.json").is_file():
        return bundled.resolve()
    installed = Path.home() / ".codex" / "skills" / "mcgs-engineering"
    if (installed / "scripts").is_dir() or not (bundled / "scripts").is_dir():
        return installed.resolve()
    return bundled.resolve()
