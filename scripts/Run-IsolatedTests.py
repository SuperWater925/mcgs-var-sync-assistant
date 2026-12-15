"""Run the public tests with repository sources and no external projects."""
import os
from pathlib import Path
import shutil
import sys
import unittest


def main():
    work = Path.cwd().resolve()
    if (work != Path(__file__).resolve().parent or work.parent.name != "scripts"
            or not work.name.startswith("PlcMcgsSync-")
            or Path(os.environ["LOCALAPPDATA"]).resolve() != work):
        raise SystemExit("Use Verify-All.ps1 to create an isolated test tree")

    # External fixtures and live tests are opt-in outside this headless suite.
    for key in tuple(os.environ):
        if key.startswith("PLCMCGSSYNC_") or key in {"MCGS_STU_DRIVERS", "MCGS_PRO_DRIVERS"}:
            del os.environ[key]
    os.environ.update(USERPROFILE=str(work), HOME=str(work), PYTHONDONTWRITEBYTECODE="1")
    source = work.parents[1] / "bridges" / "mcgs-engineering"
    target = work / "bridges" / "mcgs-engineering"
    if source.resolve() != source or not (source / "scripts/tia_manifest_model.py").is_file():
        raise SystemExit("Missing repository bridge sources")

    def exclude(folder, names):
        omit = set()
        for name in names:
            path = Path(folder) / name
            if (name in {"__pycache__", ".venv", ".git", "local-artifacts", "bin", "obj",
                         "runtime", "vendor", "artifacts", "turnkey-location.json"}
                    or path.suffix.lower() in {".pyc", ".dll", ".exe", ".pyd", ".pdb", ".mcs", ".mcp"}):
                omit.add(name)
            elif path.resolve() != path:
                raise ValueError(f"Unexpected link in bridge sources: {name}")
        return omit

    shutil.copytree(source, target, ignore=exclude)
    os.environ["MCGS_ENGINEERING_ROOT"] = str(target)
    from engine.bridge_paths import bridge_root
    if bridge_root() != target or (target / "turnkey-location.json").exists():
        raise SystemExit("Cannot isolate repository bridge")
    print("Isolated repository bridge verified", file=sys.stderr)
    suite = unittest.defaultTestLoader.discover("tests")
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
