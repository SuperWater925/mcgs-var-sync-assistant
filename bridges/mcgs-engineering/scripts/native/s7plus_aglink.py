"""Generate AGLink cache evidence in a detached project and driver workspace."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import subprocess
import tempfile
import zipfile

AGLINK_HEADER = b"AGLINK\0\0"
PROBE_SOURCE = Path(__file__).resolve().with_name("s7plus_probes") / "AgLinkProbe.cs"
TIA_PROJECT = re.compile(r"\.(ap|als|ams|zap)(\d+)(?:_\d+)?", re.I)


def tia_major(path):
    suffix = Path(path).suffix
    found = TIA_PROJECT.fullmatch(suffix)
    if not found:
        raise ValueError(f"Expected a TIA project, local session or archive, got {suffix!r}")
    return int(found[2])


def stage_driver(source, target, *, ui=None):
    """Stage the current directory's DLL set, checking each copy against its input."""
    source = Path(source).resolve(strict=True)
    candidates = sorted(f for f in source.iterdir() if f.is_file())
    files = [f for f in candidates if f.suffix.casefold() == ".dll"]
    if ui is not None:
        from mcs_device_s7plus import is_s7plus_ui
        interfaces = [f for f in candidates if is_s7plus_ui(f.name)]
        hits = [f for f in interfaces if f.name.casefold() == ui.casefold()] or interfaces
        if len(hits) != 1:
            raise ValueError(f"Identify one S7Plus UI module in {source}")
        files.append(hits[0])
    hashes = {}
    for entry in files:
        dest = target / entry.name
        digest = sha256(entry)
        shutil.copyfile(entry, dest)
        if sha256(dest) != digest or sha256(entry) != digest:
            raise ValueError(f"Driver file changed during staging: {entry.name}")
        hashes[entry.name] = digest
    return hashes


def storage_files(project):
    system = project / "System"
    return sorted(p for p in system.glob("PEData*") if p.is_file() and p.suffix.casefold() in {".plf", ".idx"})


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()

def _reserved(part):
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(part)
    return PureWindowsPath(part).is_reserved()


def copy_archive(archive: Path, project: Path) -> None:
    with zipfile.ZipFile(archive) as source:
        for member in source.infolist():
            raw_name = member.filename
            name = PurePosixPath(raw_name)
            if (name.is_absolute() or "\\" in raw_name or ":" in raw_name
                    or any(part.endswith((" ", ".")) or _reserved(part)
                           for part in name.parts)):
                raise ValueError(f"Unsafe archive entry: {raw_name!r}")
            if not name.parts:
                continue
            output = project.joinpath(*name.parts)
            if not output.resolve().is_relative_to(project.resolve()):
                raise ValueError(f"Archive entry escapes staging directory: {raw_name!r}")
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
    tia_major(source)
    archive = suffix.startswith(".zap")
    source = source.resolve(strict=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix="aglink-", dir=work_dir.resolve()))
    project = workspace / "project"
    staged_driver = workspace / "driver"
    staged_driver.mkdir()
    source_hash = sha256(source)
    if archive:
        project.mkdir()
        copy_archive(source, project)
        entries = [entry for entry in project.rglob("*") if entry.is_file()
                   and TIA_PROJECT.fullmatch(entry.suffix) and not entry.suffix.casefold().startswith(".zap")]
        if len(entries) != 1:
            raise ValueError(f"Choose an archive with one identifiable project, found {len(entries)}.")
        original = entries[0]
        project = original.parent
    else:
        def ignore(directory, names):
            parent = Path(directory)
            ancestors = {parent.resolve()}
            while parent != source.parent:
                parent = parent.parent
                ancestors.add(parent.resolve())
            ignored = set()
            for name in names:
                child = (Path(directory) / name).resolve()
                if (not child.is_relative_to(source.parent) or child in ancestors
                        or child.is_relative_to(workspace)):
                    ignored.add(name)
            return ignored
        shutil.copytree(source.parent, project, ignore=ignore)
        original = project / source.name
    direct_suffix = original.suffix.casefold()
    dll_hashes = stage_driver(vendor_dir, staged_driver)
    dll_hash = next((v for k, v in dll_hashes.items() if k.casefold() == "aglink40.dll"), None)

    original_safe_name = project / ("S7PlusInput" + direct_suffix)
    if original != original_safe_name:
        with original.open("rb") as reader, original_safe_name.open("xb") as writer:
            shutil.copyfileobj(reader, writer)

    tracked = tuple(dict.fromkeys((original, original_safe_name, *storage_files(project))))
    preimage = {str(path.relative_to(project)): sha256(path) for path in tracked}
    if source_hash != preimage[str(original.relative_to(project))] and not archive:
        raise RuntimeError("Source metadata changed while the isolated project was copied.")
    source_storage = {} if archive else {
        item.relative_to(source.parent): sha256(item) for item in storage_files(source.parent)}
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
    mode = direct_mode = "direct_" + direct_suffix[1:]
    if (tia_major(original) >= 21 and direct.returncode and not output.exists()
            and "0xfffa0075" in (direct.stdout + direct.stderr).casefold()):
        alias = project / "S7PlusInput.ap20"
        with original_safe_name.open("rb") as reader, alias.open("xb") as writer:
            shutil.copyfileobj(reader, writer)
        preimage[alias.name] = sha256(alias)
        tracked += (alias,)
        if preimage[alias.name] != preimage[original_safe_name.name]:
            raise ValueError("Alias metadata hash differs from source.")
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
        "aglink_dll_sha256": dll_hash, "driver_files_sha256": dll_hashes,
        "staged_project_pre_post_sha256": preimage,
        direct_mode: {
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
    native_succeeded = actual.returncode == 0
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
