"""Generate AGLink cache evidence in a detached project and driver workspace."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import subprocess
import sys
import tempfile
from typing import NamedTuple
import zipfile

AGLINK_HEADER = b"AGLINK\0\0"
TIA_PROJECT = re.compile(r"\.(ap|als|ams|zap)([0-9]+)(?:_[0-9]+)?", re.I)
STORAGE = re.compile(r"System/PEData[^/:]*\.(?:plf|idx)", re.I)


def tia_major(path):
    suffix = Path(path).suffix
    found = TIA_PROJECT.fullmatch(suffix)
    if not found:
        raise ValueError(f"Expected a TIA project, local session or archive, got {suffix!r}")
    return int(found[2])


def stage_driver(source, target, *, ui=None):
    """Stage the selected companion UI and DLL set, checking each copy against its input."""
    source = Path(source).resolve(strict=True)
    candidates = sorted(f for f in source.iterdir() if f.is_file())
    files = [f for f in candidates if f.suffix.casefold() == ".dll"]
    if ui is not None or any(f.suffix.casefold() == ".ui" for f in candidates):
        from mcs_device_s7plus import is_s7plus_ui
        interfaces = [f for f in candidates if is_s7plus_ui(f.name)]
        hits = [f for f in interfaces if ui and f.name.casefold() == ui.casefold()] or interfaces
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


def project_files(source: Path) -> dict:
    """Read the actual marker and all sibling PEData, independently of the probe copies."""
    if not source.suffix.casefold().startswith(".zap"):
        return {p.relative_to(source.parent).as_posix(): sha256(p)
                for p in (source, *storage_files(source.parent))}
    with zipfile.ZipFile(source) as package:
        entries = [(PurePosixPath(item.filename), item) for item in package.infolist() if not item.is_dir()]
        projects = [(path, item) for path, item in entries if TIA_PROJECT.fullmatch(path.suffix)
                    and not path.suffix.casefold().startswith(".zap")]
        if len(projects) != 1:
            raise ValueError("Expected one TIA marker in the archive")
        marker, metadata = projects[0]
        selected = [(marker.name, metadata)]
        for path, item in entries:
            if path.parent.parent == marker.parent and STORAGE.fullmatch(f"{path.parent.name}/{path.name}"):
                selected.append(("System/" + path.name, item))
        if len({key.casefold() for key, _ in selected}) != len(selected):
            raise ValueError("Duplicate storage in TIA archive")
        result = {}
        for key, item in selected:
            with package.open(item) as stream:
                result[key] = hashlib.file_digest(stream, "sha256").hexdigest()
        return result


def normalized_files(files):
    if not isinstance(files, dict):
        raise ValueError("Missing TIA fingerprints")
    result = {}
    for name, digest in files.items():
        if not isinstance(name, str):
            raise ValueError("Invalid TIA fingerprint name")
        key = name.replace("\\", "/").casefold()
        if key in result or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid or duplicate TIA fingerprint")
        result[key] = digest
    return result


def _marker(files):
    markers = [key for key in files if not STORAGE.fullmatch(key)]
    if (len(markers) != 1 or "/" in markers[0] or not TIA_PROJECT.fullmatch(Path(markers[0]).suffix)
            or Path(markers[0]).suffix.startswith(".zap")):
        raise ValueError("Missing or ambiguous TIA project marker")
    return markers[0]


def expected_staging(files, alias, archive=None):
    """Only verified byte-identical probe names may supplement the input snapshot."""
    result = normalized_files(files)
    marker = _marker(result)
    result["s7plusinput" + Path(marker).suffix] = result[marker]
    if alias:
        result["s7plusinput.ap20"] = result[marker]
    if archive is not None:
        outer = normalized_files(archive)
        if len(outer) != 1:
            raise ValueError("Expected exactly one TIA archive fingerprint")
        name = next(iter(outer))
        if ("/" in name or ":" in name or _reserved(name)
                or not re.fullmatch(r"\.zap[0-9]+(?:_[0-9]+)?", Path(name).suffix)):
            raise ValueError("Invalid TIA archive fingerprint name")
        result.update(outer)
    return result


def _probe_record(result, marker, output):
    record = dict(returncode=result.returncode, stdout=result.stdout, stderr=result.stderr,
                  output_exists=os.path.lexists(output))
    if result.stdout.startswith("{"):
        record["probe"] = "G2SymbolProbe"
        record["input"] = marker.name
        record["output_bytes"] = output.stat().st_size if output.is_file() else None
        record["tree_exists"] = os.path.lexists(str(output) + ".tree")
    return record


def _g2_report(record, suffix):
    """A one-shot G2 job returns JSON, including on an unsupported extension."""
    if (not isinstance(record, dict) or record.get("probe") != "G2SymbolProbe"
            or record.get("input") != "S7PlusInput" + suffix.casefold()
            or "error" in record or type(record.get("returncode")) is not int
            or record["returncode"] != 0 or record.get("stderr") != "" or record.get("tree_exists") is not False
            or not isinstance(record.get("stdout"), str)):
        return {}

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate G2 report field")
        return obj

    try:
        data = json.loads(record["stdout"], object_pairs_hook=unique)
    except ValueError:
        return {}
    if (not isinstance(data, dict) or "error" in data or data.get("module_verified") is not True
            or type(data.get("activation")) is not int or data["activation"] < 0
            or type(data.get("returncode", 0)) is not int or data.get("returncode", 0) != 0):
        return {}
    return data


def _probe_lines(record, exit_code, suffix):
    if (not isinstance(record, dict) or "error" in record or type(record.get("returncode")) is not int
            or record["returncode"] != exit_code or not isinstance(record.get("stdout"), str)
            or record.get("stderr") != ""):
        return []
    lines = record["stdout"].splitlines()
    if lines and (header := re.fullmatch(r"mode=project input=(.+) options=0", lines[0])):
        if PureWindowsPath(header[1]).name.casefold() != "s7plusinput" + suffix.casefold():
            return []
        lines = lines[1:]
    return lines


def _can_retry_alias(marker, record):
    if isinstance(record, dict) and "probe" in record:
        data = _g2_report(record, Path(marker).suffix)
        return (tia_major(marker) >= 21 and data.get("load") == "0xFFFA0075"
                and data.get("root_nonnull") is False and data.get("output_exists", False) is False
                and record.get("output_exists") is False and record.get("output_bytes") is None
                and not data.keys() & {"children", "save", "free", "output_bytes", "cache_sha256", "tree_sha256"})
    lines = _probe_lines(record, 3, Path(marker).suffix)
    return (tia_major(marker) >= 21 and len(lines) == 1 and record.get("output_exists") is False
            and re.fullmatch(r"load=0xFFFA0075 root_nonnull=False(?: name=[^=]*)?", lines[0], re.I) is not None)


def validate_success(receipt):
    """Apply the same branch, snapshot and native completion checks before publish and reuse."""
    if not isinstance(receipt, dict) or receipt.get("success") is not True or "error" in receipt:
        raise ValueError("AGLink receipt does not attest success")
    item = receipt.get("cache")
    if (not isinstance(item, dict) or item.get("exists") is not True or not isinstance(item.get("file"), str)
            or type(item.get("bytes")) is not int or item["bytes"] <= len(AGLINK_HEADER)
            or not isinstance(item.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", item["sha256"])):
        raise ValueError("Missing or invalid AGLink output evidence")
    files = normalized_files(receipt.get("project_files_sha256"))
    marker = _marker(files)
    source = receipt.get("source")
    if not isinstance(source, str) or not TIA_PROJECT.fullmatch(Path(source).suffix):
        raise ValueError("Missing TIA source")
    source_name = PureWindowsPath(source).name.casefold()
    archive = None
    if Path(source_name).suffix.startswith(".zap"):
        archive = {source_name: receipt.get("source_sha256")}
    elif source_name != marker or receipt.get("source_sha256") != files[marker]:
        raise ValueError("AGLink source does not match the project marker")
    mode = item.get("mode")
    direct = "direct_" + Path(marker).suffix[1:]
    alias = mode == "alias_ap20"
    if (mode not in (direct, "alias_ap20") or {k for k in receipt if k.startswith("direct_")} != {direct}
            or (alias and not _can_retry_alias(marker, receipt[direct]))
            or (not alias and receipt.get("alias_ap20") is not None)):
        raise ValueError("Inconsistent AGLink branch evidence")
    if normalized_files(receipt.get("staged_project_pre_post_sha256")) != expected_staging(files, alias, archive):
        raise ValueError("AGLink staged TIA component fingerprints differ")
    record = receipt.get(mode)
    if isinstance(receipt[direct], dict) and "probe" in receipt[direct]:
        data = _g2_report(record, ".ap20" if alias else Path(marker).suffix)
        components = normalized_files(receipt.get("driver_files_sha256"))
        if (not components.get("aglink40.dll") or components["aglink40.dll"] != receipt.get("aglink_dll_sha256")
                or sum(name.endswith(".ui") for name in components) != 1
                or data.get("load") != "0x00000000" or data.get("root_nonnull") is not True
                or type(data.get("children")) is not int or not 0 < data["children"] <= 0xFFFFFFFF
                or any(type(data.get(k)) is not int or data[k] != 0 for k in ("save", "free"))
                or data.get("output_exists", True) is not True or data.get("cache_sha256", item["sha256"]) != item["sha256"]
                or record.get("output_exists") is not True or type(record.get("output_bytes")) is not int
                or record["output_bytes"] != item["bytes"]):
            raise ValueError("Incomplete or failed G2 activation, load, children, save or release")
        return
    # Keep validating already published standalone AGLink receipts.
    if isinstance(record, dict) and "probe" in record:
        raise ValueError("Inconsistent AGLink probe branches")
    lines = _probe_lines(record, 0, ".ap20" if alias else Path(marker).suffix)
    if (len(lines) != 4 or record.get("output_exists") is not True
            or not re.fullmatch(r"load=0x00000000 root_nonnull=True(?: name=[^=]*)?", lines[0])
            or not (count := re.fullmatch(r"child_count=0x00000000 count=([1-9][0-9]{0,9})", lines[1]))
            or int(count[1]) > 0xFFFFFFFF
            or lines[2] != f"save=0x00000000 output_exists=True output_bytes={item['bytes']}"
            or lines[3] != "free=0x00000000"):
        raise ValueError("Incomplete or failed AGLink load, children, save or release")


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


def _bundled_g2():
    """Find the matching engine even when native_tool.py is run from another CWD."""
    script = Path(__file__).resolve()
    bridge = script.parents[2]
    root = bridge.parent.parent
    module = root / "engine/adapters/hmi/s7_cache.py"
    missing = ("The bundled S7Plus G2 engine is unavailable. Use the complete portable distribution "
               "or supply a verified --cache-receipt for the same snapshot. "
               "The standalone bridge will not start bare AGLink.")
    if (root / "bridges/mcgs-engineering" != bridge or not module.is_file()
            or not (module.parent / "G2SymbolProbe.cs").is_file()):
        raise RuntimeError(missing)
    sys.path.insert(0, str(root))
    try:
        from engine.adapters.hmi import s7_cache
    except ImportError as error:
        raise RuntimeError(missing) from error
    finally:
        sys.path.pop(0)
    if Path(s7_cache.__file__).resolve() != module or s7_cache._skill_root() != bridge:
        raise RuntimeError(missing)
    return s7_cache


class _ProbeCommand(NamedTuple):
    probe: tuple[Path, str] | None
    operation: str
    driver: Path
    marker: Path | None = None
    output: Path | None = None
    components: dict | None = None


def run_command(command: _ProbeCommand, directory: Path, timeout: int):
    """Build once with the staged UI/DLL pins and run only that noninteractive x86 worker."""
    if command.operation == "build":
        engine = _bundled_g2()
        if engine._driver_hashes(command.driver) != command.components:
            raise ValueError("Staged G2 driver changed before probe compilation")
        return engine._probe(directory / "probes", components=command.components)
    if command.operation != "project" or not command.probe:
        raise ValueError("Expected a compiled G2 project probe")
    exe, digest = command.probe
    if sha256(exe) != digest:
        raise RuntimeError("G2 probe identity changed before generation")
    arguments = [exe, command.driver, command.marker, command.output]
    try:
        result = subprocess.run(arguments, cwd=directory, capture_output=True,
                                timeout=timeout, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                env={**os.environ, "TEMP": str(directory), "TMP": str(directory)})
        stdout = result.stdout.decode("utf-8-sig", errors="replace").strip()
        stderr = result.stderr.decode("utf-8-sig", errors="replace")
        if not stdout.startswith("{"):
            stderr += "Missing G2 JSON response."
        return subprocess.CompletedProcess(arguments, result.returncode, stdout, stderr)
    except subprocess.TimeoutExpired as error:
        stdout = (error.stdout or b"").decode("utf-8-sig", errors="replace")
        stderr = (error.stderr or b"").decode("utf-8-sig", errors="replace")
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
        # Expose exactly the marker and storage covered by project_files().
        (project / "System").mkdir(parents=True)
        for path in (source, *storage_files(source.parent)):
            shutil.copyfile(path, project / path.relative_to(source.parent))
        original = project / source.name
    direct_suffix = original.suffix.casefold()
    # prepare_selection already selected the device UI. Preserve it across the
    # second staging boundary, including every DLL in that same directory.
    dll_hashes = stage_driver(vendor_dir, staged_driver)
    dll_hash = next((v for k, v in dll_hashes.items() if k.casefold() == "aglink40.dll"), None)

    original_safe_name = project / ("S7PlusInput" + direct_suffix)
    if original != original_safe_name:
        with original.open("rb") as reader, original_safe_name.open("xb") as writer:
            shutil.copyfileobj(reader, writer)

    files = project_files(source)
    tracked = [original, original_safe_name]

    def staged_files():
        result = {path.relative_to(project).as_posix(): sha256(path)
                  for path in dict.fromkeys((*tracked, *storage_files(project)))}
        if archive:
            result[source.name] = sha256(source)
        return result

    preimage = staged_files()
    if (normalized_files(preimage) != expected_staging(files, False, {source.name: source_hash} if archive else None)
            or not archive and files[original.name] != source_hash):
        raise RuntimeError("Source or staged input bytes changed during the isolated copy.")

    probe = run_command(_ProbeCommand(None, "build", staged_driver, components=dll_hashes), workspace, timeout)
    output = workspace / "candidate.aglink"

    def invoke(marker):
        result = run_command(_ProbeCommand(probe, "project", staged_driver, marker, output), workspace, timeout)
        return _probe_record(result, marker, output)

    direct = invoke(original_safe_name)
    compatible = None
    mode = direct_mode = "direct_" + direct_suffix[1:]
    if _can_retry_alias(original, direct):
        alias = project / "S7PlusInput.ap20"
        with original_safe_name.open("rb") as reader, alias.open("xb") as writer:
            shutil.copyfileobj(reader, writer)
        preimage[alias.name] = sha256(alias)
        tracked.append(alias)
        if preimage[alias.name] != files[original.name] or staged_files() != preimage:
            raise ValueError("Alias metadata hash differs from source.")
        mode = "alias_ap20"
        compatible = invoke(alias)
    exists = not output.is_symlink() and output.is_file()
    receipt = {
        "success": True,
        "source": str(source.resolve()),
        "source_sha256": source_hash,
        "project_files_sha256": files,
        "workspace": str(workspace),
        "aglink_dll_sha256": dll_hash, "driver_files_sha256": dll_hashes,
        "staged_project_pre_post_sha256": preimage,
        direct_mode: direct,
        "alias_ap20": compatible,
        "cache": {
            "mode": mode,
            "file": str(output),
            "exists": exists,
            "sha256": sha256(output) if exists else None,
            "bytes": output.stat().st_size if exists else None,
        },
    }
    try:
        validate_success(receipt)
        if staged_files() != preimage or project_files(source) != files:
            raise ValueError("Source or staged input bytes changed during the vendor probe.")
        if {p.name: sha256(p) for p in staged_driver.iterdir()
                if p.is_file() and p.suffix.casefold() in (".ui", ".dll")} != dll_hashes:
            raise ValueError("Staged driver changed during the vendor probe.")
        with output.open("rb") as cache:
            if cache.read(len(AGLINK_HEADER)) != AGLINK_HEADER:
                raise ValueError("Invalid AGLINK signature")
    except (ValueError, OSError) as error:
        diagnostic = workspace / "failure.json"
        receipt.update(success=False, error=str(error))
        if exists:
            try:
                receipt["cache"]["file"] = str(output.rename(workspace / "failed.bin"))
            except OSError as exc:
                receipt["quarantine_error"] = str(exc)
        diagnostic.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if receipt[mode]["returncode"] == 124:
            raise RuntimeError(
                f"AGLink G2 helper timed out after {timeout}s; check driver compatibility and Activation. "
                f"Use a previously authorized --cache-receipt for the same project snapshot. "
                f"Read {diagnostic}"
            ) from error
        raise RuntimeError(f"Native cache generation failed. {error}. Read {diagnostic}") from error
    published = output.rename(workspace / "latest.aglink")
    receipt["cache"]["file"] = str(published)
    pending = workspace / "receipt.tmp"
    pending.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pending.rename(workspace / "receipt.json")
    return receipt

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("driver_dir", type=Path)
    parser.add_argument("work_dir", type=Path)
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()
    print(json.dumps(create_cache(args.source, args.driver_dir, args.work_dir, args.timeout), ensure_ascii=True, indent=2))
