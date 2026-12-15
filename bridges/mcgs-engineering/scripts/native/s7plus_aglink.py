"""Build an AGLINK cache from an isolated TIA V21 archive via the installed vendor DLL.

This uses a filename alias on staged copies because this exact AGL library's
extension dispatch ends at .ap20. The V21 XML and PLF/IDX bytes are preserved.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
import zipfile

AGLINK_HEADER = b"AGLINK\0\0"
PROBE_SOURCE = Path(__file__).with_name("s7plus_probes") / "AgLinkProbe.cs"
DRIVER_FILES = ("AGLink40.dll", "libcrypto-3.dll", "libssl-3.dll")

def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()

def copy_archive(archive: Path, project: Path) -> None:
    with zipfile.ZipFile(archive) as source:
        for member in source.infolist():
            raw_name = member.filename
            name = PurePosixPath(raw_name)
            if name.is_absolute() or ".." in name.parts or "\\" in raw_name or ":" in raw_name:
                raise ValueError(f"Unsafe archive entry: {raw_name!r}")
            if not name.parts:
                continue
            output = project.joinpath(*name.parts)
            if member.is_dir():
                output.mkdir(parents=True, exist_ok=True)
            else:
                output.parent.mkdir(parents=True, exist_ok=True)
                with source.open(member) as reader, output.open("xb") as writer:
                    shutil.copyfileobj(reader, writer)

def run_command(arguments: list[str], directory: Path, timeout: int) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(arguments, cwd=directory, capture_output=True,
                                timeout=timeout, check=False)
        return subprocess.CompletedProcess(
            arguments, result.returncode, result.stdout.decode("ascii", errors="replace"),
            result.stderr.decode("ascii", errors="replace"),
        )
    except subprocess.TimeoutExpired as error:
        stdout = (error.stdout or b"").decode("ascii", errors="replace")
        stderr = (error.stderr or b"").decode("ascii", errors="replace")
        return subprocess.CompletedProcess(arguments, 124, stdout, stderr + f"Vendor helper timed out after {timeout} seconds.")

def create_cache(source: Path, vendor_dir: Path, work_dir: Path, timeout: int) -> dict:
    suffix = source.suffix.casefold()
    if suffix not in {".zap21", ".ap21", ".ap20"}:
        raise ValueError("Pass a .zap21 backup or an already isolated .ap21/.ap20 project.")
    direct_suffix = ".ap20" if suffix == ".ap20" else ".ap21"
    if suffix != ".zap21" and work_dir.resolve().is_relative_to(source.resolve().parent):
        raise ValueError("Place the workspace outside the isolated input project.")

    work_dir.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix="aglink-v21-", dir=work_dir.resolve()))
    project = workspace / "project"
    staged_driver = workspace / "driver"
    staged_driver.mkdir()
    source_hash = sha256(source)
    if suffix == ".zap21":
        project.mkdir()
        copy_archive(source, project)
        entries = sorted(project.glob("*.ap21"))
        if len(entries) != 1:
            raise ValueError(f"Expected one root .ap21 entry, found {len(entries)}.")
        original = entries[0]
    else:
        shutil.copytree(source.resolve().parent, project)
        original = project / source.name
    for name in DRIVER_FILES:
        shutil.copyfile(vendor_dir / name, staged_driver / name)
    dll_hash = sha256(staged_driver / "AGLink40.dll")

    original_safe_name = project / ("S7PlusInput" + direct_suffix)
    if original != original_safe_name:
        with original.open("rb") as reader, original_safe_name.open("xb") as writer:
            shutil.copyfileobj(reader, writer)

    tracked = tuple(dict.fromkeys((original, original_safe_name, project / "System/PEData.plf", project / "System/PEData.idx")))
    preimage = {str(path.relative_to(project)): sha256(path) for path in tracked}
    if source_hash != preimage[str(original.relative_to(project))] and suffix != ".zap21":
        raise RuntimeError("Source metadata changed while the isolated project was copied.")
    storage = ("System/PEData.plf", "System/PEData.idx")
    source_storage = {component: sha256(source.resolve().parent / component) for component in storage} if suffix != ".zap21" else {}
    for component, source_digest in source_storage.items():
        if source_digest != sha256(project / component):
            raise RuntimeError(f"Source {component} changed while the isolated project was copied.")

    csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework/v4.0.30319/csc.exe"
    probe = workspace / "AgLinkProbe.exe"
    compile_result = run_command([str(csc), "/nologo", "/platform:x86", f"/out:{probe}", str(PROBE_SOURCE)], workspace, timeout)
    if compile_result.returncode != 0:
        raise RuntimeError(f"Failed to build probe: {compile_result.stdout}{compile_result.stderr}")

    output = workspace / "latest.aglink"
    direct = run_command([str(probe), "project", str(staged_driver), str(original_safe_name), str(output), "0"], workspace, timeout)
    compatible = None
    mode = "direct_ap20" if direct_suffix == ".ap20" else "direct_ap21"
    if direct_suffix == ".ap21" and direct.returncode == 3 and not output.exists() and "0xFFFA0075" in direct.stdout:
        alias = project / "S7PlusInput.ap20"
        with original_safe_name.open("rb") as reader, alias.open("xb") as writer:
            shutil.copyfileobj(reader, writer)
        preimage[alias.name] = sha256(alias)
        tracked += (alias,)
        if preimage[alias.name] != preimage[original_safe_name.name]:
            raise ValueError("Alias metadata hash differs from V21 source.")
        mode = "alias_ap20"
        compatible = run_command([str(probe), "project", str(staged_driver), str(alias), str(output), "0"], workspace, timeout)
    actual = compatible if compatible is not None else direct
    postimage = {str(path.relative_to(project)): sha256(path) for path in tracked}
    if (sha256(source) != source_hash or preimage != postimage
            or any(sha256(source.resolve().parent / component) != source_digest
                   for component, source_digest in source_storage.items())):
        raise RuntimeError("Source or staged input bytes changed during the vendor probe.")
    receipt = {
        "source": str(source.resolve()),
        "source_sha256": source_hash,
        "workspace": str(workspace),
        "aglink_dll_sha256": dll_hash,
        "staged_project_pre_post_sha256": preimage,
        mode if compatible is None else "direct_ap21": {
            "returncode": direct.returncode, "stdout": direct.stdout, "stderr": direct.stderr,
        },
        "alias_ap20": {"returncode": compatible.returncode, "stdout": compatible.stdout, "stderr": compatible.stderr} if compatible is not None else None,
        "cache": {
            "mode": mode,
            "file": str(output),
            "exists": output.is_file(),
            "sha256": sha256(output) if output.is_file() else None,
            "bytes": output.stat().st_size if output.is_file() else None,
        },
    }
    (workspace / "receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    native_succeeded = actual.returncode == 0 and re.search(r"load=0x00000000 root_nonnull=True", actual.stdout)
    if not native_succeeded or not output.is_file():
        if actual.returncode == 124:
            raise RuntimeError(
                f"AGLink helper timed out; the runtime can wait on an Activation dialog. "
                f"Use a previously authorized --cache-receipt for the same project snapshot. "
                f"Read {workspace / 'receipt.json'}"
            )
        raise RuntimeError(f"Native cache generation failed. Read {workspace / 'receipt.json'}")
    with output.open("rb") as cache:
        if cache.read(len(AGLINK_HEADER)) != AGLINK_HEADER:
            raise RuntimeError(f"Invalid AGLINK signature at {output}")
    return receipt

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("driver_dir", type=Path)
    parser.add_argument("work_dir", type=Path)
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()
    print(json.dumps(create_cache(args.source, args.driver_dir, args.work_dir, args.timeout), ensure_ascii=True, indent=2))
