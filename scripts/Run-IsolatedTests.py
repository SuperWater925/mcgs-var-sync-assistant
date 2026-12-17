"""Run public tests in a private source tree, directly or from Verify-All."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest


def copy_sources(root: Path, work: Path):
    def exclude(folder, names):
        omit = set()
        directory = Path(folder)
        for name in names:
            path = directory / name
            relative = path.relative_to(root)
            suffix = path.suffix.casefold()
            if (name in {"__pycache__", ".venv", ".git", "local-artifacts", "bin", "obj", "state",
                         "runtime", "vendor", "artifacts", "turnkey-location.json", ".tmp", "logs"}
                    or suffix in {".pyc", ".dll", ".exe", ".pyd", ".pdb", ".mcs", ".mcp"}
                    or (relative.parts[0] == "engine" and path.is_file() and suffix not in {".py", ".cs", ".pyi"})
                    or (relative.parts[0] == "tests" and path.is_file() and suffix != ".py"
                        and relative.parts[1] != "fixtures")):
                omit.add(name)
            elif not path.resolve(strict=True).is_relative_to(root):
                raise ValueError(f"Source path escapes checkout: {relative}")
            elif path.is_dir() and path.resolve() in directory.resolve().parents:
                raise ValueError(f"Recursive directory link: {relative}")
        return omit

    for relative in ("engine", "tests", "bridges/mcgs-engineering"):
        shutil.copytree(root / relative, work / relative, ignore=exclude)


def run(root: Path, work: Path, pattern: str, bridge: bool = False) -> int:
    # No user project, installed bridge, engine service, or developer test switches.
    templates = os.environ.get("PLCMCGSSYNC_BRIDGE_FIXTURES") if bridge else None
    for key in tuple(os.environ):
        if key.startswith(("PLCMCGSSYNC_", "PLC_MCGS_SYNC_", "MCGS_")):
            del os.environ[key]
    source = work / "bridges/mcgs-engineering"
    os.environ.update(HOME=str(work), USERPROFILE=str(work), LOCALAPPDATA=str(work), APPDATA=str(work),
                      PYTHONDONTWRITEBYTECODE="1", TEMP=str(work), TMP=str(work), TMPDIR=str(work),
                      MCGS_ENGINEERING_ROOT=str(source))
    tempfile.tempdir = str(work)
    copy_sources(root, work)
    if templates:
        # Blank factory exports are test data, never publisher inputs.
        directory = Path(templates).resolve(strict=True)
        dest = source / "assets/pro-3.5-cli/assets"
        for name in ("blank-project.json", "blank-project-stu.json"):
            fixture = directory / name
            if fixture.resolve(strict=True) != fixture or not fixture.is_file():
                raise ValueError(f"Expected a regular fixture file: {name}")
            shutil.copyfile(fixture, dest / name)
    os.chdir(work)
    sys.path.insert(0, str(work))
    from engine.bridge_paths import bridge_root

    if not bridge_root().samefile(source) or (source / "turnkey-location.json").exists():
        raise SystemExit("Cannot isolate repository bridge")
    suite = unittest.defaultTestLoader.discover(str(source / "scripts") if bridge else "tests", pattern=pattern)
    discovered = suite.countTestCases()
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    ok = (result.wasSuccessful() and result.testsRun == discovered and discovered > len(result.skipped))
    receipt = dict(schema="PlcMcgsSync.unittest/v1", isolated=True, bridge=bridge, discovered=discovered,
                   tests=result.testsRun, skipped=len(result.skipped), ok=ok)
    print(json.dumps(receipt), file=sys.stderr)
    return 0 if ok else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-p", "--pattern", default="test*.py", help="unittest filename pattern")
    parser.add_argument("--bridge", action="store_true", help="run the bridge suite in its own process")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    sys.dont_write_bytecode = True
    previous = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="PlcMcgsSync-check-") as directory:
        try:
            return run(root, Path(directory).resolve(), args.pattern, args.bridge)
        finally:
            os.chdir(previous)


if __name__ == "__main__":
    raise SystemExit(main())
