"""Resolve the local mcgs-engineering distribution, independent of the CWD."""
from __future__ import annotations

import os
from pathlib import Path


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
    installed = Path.home() / ".codex" / "skills" / "mcgs-engineering"
    bundled = Path(__file__).resolve().parents[1] / "bridges" / "mcgs-engineering"
    if (installed / "scripts").is_dir() or not (bundled / "scripts").is_dir():
        return installed.resolve()
    return bundled.resolve()
