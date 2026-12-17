"""Use isolated S7Plus vendor executables to retrieve cache, tree and DTO evidence."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from mcs_device_s7plus import (
    AGLINK_HEADER, CodecError, S7PlusChannel, S7PlusSelection, SymbolTree, checked_cpu_rename,
    TlvContainer, checked_archive, check_tlv_ids, plc_roots, select_root, selection_cpu, apply_saved_aliases,
    root_catalog, manifest_cpu_selector,
)
from s7plus_aglink import TIA_PROJECT, create_cache, sha256, stage_driver

PROBES = Path(__file__).resolve().with_name("s7plus_probes")
STU_SOURCES = PROBES.parents[2] / "assets" / "stu-native" / "src"
PROBE_DEPENDENCIES = tuple(STU_SOURCES / name for name in (
    "StuS7PlusRoleBinding.cs", "StuS7PlusCompanion.cs",
))
_ESCAPE = {"\\": "\\", "t": "\t", "r": "\r", "n": "\n"}
_METADATA_ENV = {"S7PLUS_PROBE_METADATA": "1"}


def _unescape(text: str) -> str:
    return re.sub(r"\\([\\trn])", lambda match: _ESCAPE[match[1]], text)


def _records(probe: bytes, expected: set[str]) -> tuple[S7PlusChannel, ...]:
    metadata = {}
    rows = []
    counts = []
    for line in probe.decode("utf-8-sig").split("\n"):
        line = line.removesuffix("\r")
        if line.startswith("selected_channel_count="):
            counts.append(int(line.split("=", 1)[1]))
        elif line.startswith("record\t"):
            rows.append(line.split("\t"))
        elif line.startswith("meta\t"):
            fields = line.split("\t")
            if len(fields) != 10 or fields[4] not in ("0", "1"):
                raise CodecError("unexpected native tag metadata record shape")
            path = _unescape(fields[1])
            if path in metadata or any(_unescape(fields[index]) != path for index in (6, 7, 8)):
                raise CodecError(f"duplicate or inconsistent native tag metadata for {path!r}")
            metadata[path] = (fields[4] == "1", _unescape(fields[5]))
    if counts != [len(rows)] or set(metadata) != expected:
        raise CodecError(
            f"incomplete native S7Plus DTO/metadata readback: expected={len(expected)}, "
            f"selected={counts}, records={len(rows)}, metadata={len(metadata)}, "
            f"missing={len(expected.difference(metadata))}, unexpected={len(metadata.keys() - expected)}"
        )
    built = []
    seen = set()
    for ordinal, row in enumerate(rows):
        if len(row) != 12 or int(row[1]) != ordinal:
            raise CodecError("native S7Plus DTO layout or ordinal differs")
        path = _unescape(row[2])
        if path not in metadata or path in seen or _unescape(row[3]) != path:
            raise CodecError(f"unexpected or duplicate native S7Plus channel {path!r}")
        if tuple(row[6:10]) != ("0", "-1", "-1", "1"):
            raise CodecError(f"native DTO flags differ at {path!r}")
        is_array, comment = metadata[path]
        if _unescape(row[5]) != comment:
            raise CodecError(f"native DTO and metadata comments differ at {path!r}")
        kind, access = int(row[11]), int(row[10])
        if kind not in (1, 2, 3) or access not in (0, 1, 2):
            raise CodecError(f"native DTO kind/access differs at {path!r}")
        built.append(S7PlusChannel(path, _unescape(row[4]), kind, access, is_array, comment))
        seen.add(path)
    if seen != expected:
        raise CodecError(f"native S7Plus DTO omits {len(expected - seen)} tree paths")
    return tuple(built)


def _execute(args: list[str], cwd: Path, log: Path, timeout: float, *, metadata=False) -> None:
    try:
        result = subprocess.run(args, cwd=cwd, capture_output=True, timeout=timeout, check=False,
                                env=os.environ | _METADATA_ENV if metadata else None)
    except subprocess.TimeoutExpired as error:
        log.write_bytes(error.stdout or b"")
        log.with_suffix(".stderr.log").write_bytes(error.stderr or b"")
        if metadata:
            raise CodecError(f"{Path(args[0]).name} timed out during detached channel readback; see {log}") from error
        raise CodecError(
            f"{Path(args[0]).name} timed out; the isolated AGLink runtime may be waiting for Activation. "
            f"If a same-snapshot cache was already authorized, use --cache-receipt. See {log}"
        ) from error
    log.write_bytes(result.stdout)
    if result.returncode != 0:
        log.with_suffix(".stderr.log").write_bytes(result.stderr)
        if metadata:
            code = result.returncode & 0xffffffff
            detail = ("native access violation" if code == 0xC0000005 else
                      result.stderr.decode("utf-8-sig", errors="replace").strip())
            raise CodecError(
                f"{Path(args[0]).name} exited {result.returncode} (0x{code:08X}) "
                f"during detached channel readback: {detail}; see {log}"
            )
        raise CodecError(f"{Path(args[0]).name} exited {result.returncode}; see {log}")


def _read_receipt(receipt_path: Path, tia_project: Path | None, cache_path: Path | None) -> tuple[Path, dict]:
    from hashlib import sha256 as digest
    from s7plus_aglink import normalized_files, project_files, validate_success

    def unique_keys(pairs):
        obj = dict(pairs)
        if len(pairs) != len(obj):
            raise ValueError("Duplicate AGLink receipt fields")
        return obj

    raw = receipt_path.read_bytes()
    try:
        receipt = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_keys)
        validate_success(receipt)
    except ValueError as exc:
        raise CodecError(str(exc)) from exc
    item = receipt["cache"]
    file = Path(item["file"])
    if not file.is_absolute():
        file = receipt_path.parent / file
    if not file.is_file() or sha256(file) != item["sha256"] or file.stat().st_size != item["bytes"]:
        raise CodecError("AGLINK cache bytes differ from its receipt")
    with file.open("rb") as stream:
        if stream.read(len(AGLINK_HEADER)) != AGLINK_HEADER:
            raise CodecError("Invalid AGLINK signature")
    if cache_path is not None and sha256(cache_path) != item["sha256"]:
        raise CodecError("explicit AGLINK cache differs from the receipt cache")
    if tia_project is not None:
        if (tia_project.suffix.casefold() != Path(receipt["source"]).suffix.casefold()
                or sha256(tia_project) != receipt["source_sha256"]):
            raise CodecError("cache receipt identifies a different TIA metadata/archive SHA")
        if normalized_files(project_files(tia_project)) != normalized_files(receipt["project_files_sha256"]):
            raise CodecError("cache receipt identifies a different TIA component or marker")
    return (cache_path or file), {
        "cache_receipt": str(receipt_path),
        "cache_receipt_sha256": digest(raw).hexdigest(),
        "cache_source": str(tia_project) if tia_project is not None else receipt["source"],
        "cache_source_sha256": receipt["source_sha256"],
        "cache_snapshot_matched": tia_project is not None,
        "cache_mode": item["mode"],
        "staged_project_pre_post_sha256": receipt["staged_project_pre_post_sha256"],
        "cache_sha256": item["sha256"],
    }


def prepare_selection(
    *, wd_raw: bytes, work_dir: Path, tia_project: Path | None = None, aglink_cache: Path | None = None,
    cache_receipt: Path | None = None, driver_dir: Path | None = None, tia_plc: str | None = None,
    timeout: int = 60, project_family: str = "Stu", selector=None, manifest=None,
    approved_cpu_rename=None,
) -> S7PlusSelection:
    """Read detached G2 outputs while keeping editor, active project and PLC untouched."""
    archive = checked_archive(wd_raw, project_family=project_family).select(selector=selector)
    device = archive.target() if project_family == "Pro" else archive.device
    if device is None:
        raise CodecError("selected WndDevice row contains no S7Plus device")
    if not any((tia_project, aglink_cache, cache_receipt)):
        raise CodecError("Siemens S7Plus needs --tia-project, --aglink-cache, or --cache-receipt")
    tia_project = Path(tia_project).resolve(strict=True) if tia_project is not None else None
    aglink_cache = Path(aglink_cache).resolve(strict=True) if aglink_cache is not None else None
    cache_receipt = Path(cache_receipt).resolve(strict=True) if cache_receipt is not None else None
    if tia_project is not None and not TIA_PROJECT.fullmatch(tia_project.suffix):
        raise CodecError("TIA input must be an isolated project, archive or local session")
    owner = archive.require_selection_source() if project_family == "Pro" else device.driver
    previous_roots = plc_roots(owner.tree)
    default = previous_roots[0].type_name if len(previous_roots) == 1 else None

    if not isinstance(timeout, int) or timeout <= 0:
        raise CodecError("native probe timeout must be a positive integer")
    workspace = Path(work_dir).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="s7plus-native-", dir=workspace))
    run_dir = out / "driver"
    run_dir.mkdir()
    archived_ui = Path(device.ui_path.value)
    if driver_dir is not None:
        vendor = Path(driver_dir).resolve(strict=True)
    elif archived_ui.is_absolute() and archived_ui.is_file():
        vendor = archived_ui.parent.resolve(strict=True)
    else:
        # The saved path belongs to the originating workstation. Never
        # interpret a missing or relative UI path against the working dir.
        from s7plus_aglink import _bundled_g2
        vendor = _bundled_g2()._vendor("mcgs_pro" if project_family == "Pro" else "mcgs_stu")
    staged_hashes = stage_driver(vendor, run_dir, ui=archived_ui.name)
    original_ui_digest = sha256(archived_ui) if driver_dir is None and archived_ui.is_absolute() and archived_ui.is_file() else None
    if cache_receipt is not None:
        cache_path, evidence = _read_receipt(cache_receipt, tia_project, aglink_cache)
    elif aglink_cache is not None:
        cache_path = aglink_cache
        evidence = {
            "cache_mode": "provided_cache",
            "cache_snapshot_matched": False,
            "cache_sha256": sha256(cache_path),
            "cache_source": str(cache_path),
        }
    else:
        receipt = create_cache(tia_project, run_dir, out / "cache", timeout)
        cache_path, evidence = _read_receipt(Path(receipt["workspace"]) / "receipt.json", tia_project, None)
        evidence["cache_mode"] = receipt["cache"]["mode"]
    staged_cache = out / "source.aglink"
    shutil.copyfile(cache_path, staged_cache)
    if sha256(staged_cache) != evidence["cache_sha256"]:
        raise CodecError("AGLINK cache changed during stable staging")
    cache = staged_cache.read_bytes()
    if not cache.startswith(AGLINK_HEADER):
        raise CodecError("replacement does not have the AGLINK signature")

    csc = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Microsoft.NET/Framework/v4.0.30319/csc.exe"
    tree_exe = run_dir / "NativeTreeProbe.exe"
    channel_exe = run_dir / "NativeChannelProbe.exe"
    for executable in (tree_exe, channel_exe):
        source = PROBES / executable.with_suffix(".cs").name
        _execute([str(csc), "/nologo", "/platform:x86", "/reference:System.Core.dll",
                  f"/out:{executable}", str(source), *map(str, PROBE_DEPENDENCIES)],
                 run_dir, out / (executable.stem + "_build.log"), timeout)

    native_inner = out / "native_inner.bin"
    _execute([str(tree_exe), str(run_dir), str(staged_cache), str(native_inner), "0"],
             run_dir, out / "native_tree.log", timeout)
    container = TlvContainer.parse(native_inner.read_bytes())
    check_tlv_ids(container, (3,))
    tree = SymbolTree.parse(container.get(3).payload)
    declared = (manifest or {}).get("plc") or {}
    requested = manifest_cpu_selector(declared, tia_plc)
    if not requested and len(plc_roots(tree)) > 1:
        requested = default
    plc_name = selection_cpu(S7PlusSelection(cache, tree, ()), manifest, requested)
    allow_rename = checked_cpu_rename(owner, cache, approved_cpu_rename, tree)
    if allow_rename:
        # Check the saved cache independently of the editable display tree.
        prior, inner = out / "rename-before.aglink", out / "rename-before.bin"
        prior.write_bytes(owner.cache)
        _execute([str(tree_exe), str(run_dir), str(prior), str(inner), "0"],
                 run_dir, out / "rename_before.log", timeout)
        from mcs_device_s7plus import _cpu_shapes
        saved = SymbolTree.parse(TlvContainer.parse(inner.read_bytes()).get(3).payload)
        if (_cpu_shapes(saved) != _cpu_shapes(owner.tree) or prior.read_bytes() != owner.cache
                or staged_cache.read_bytes() != cache):
            raise CodecError("CPU rename saved tree disagrees with the independently decoded cache")
        evidence["approved_cpu_rename"] = dict(approved_cpu_rename)
    if project_family == "Pro":
        from pro_s7plus_payload import align_tree, decoded_tree_proof, verify_saved_tree
        if owner.project_list and not owner.project_list[0].name:
            # A blank project entry needs independent evidence from the saved cache.
            prior, inner = out / "saved.aglink", out / "saved.bin"
            prior.write_bytes(owner.cache)
            _execute([str(tree_exe), str(run_dir), str(prior), str(inner), "0"],
                     run_dir, out / "saved_tree.log", timeout)
            if prior.read_bytes() != owner.cache:
                raise CodecError("Saved Pro cache changed during CPU verification")
            verify_saved_tree(owner, SymbolTree.parse(TlvContainer.parse(inner.read_bytes()).get(3).payload))
            owner.verify_channels(device.channels)
        prefixes = {}
        tree = align_tree(owner, tree, prefixes, cpu=plc_name, allow_rename=allow_rename,
                          retired=set(), manifest=manifest, discovery=True)
        if staged_cache.read_bytes() != cache:
            raise CodecError("Pro cache changed during native tree decoding")
        evidence.update(decoded_tree_proof(cache, tree))
    else:
        prefixes = apply_saved_aliases(owner, tree, plc_name, allow_rename=allow_rename)
    selected = select_root(tree, plc_name)
    evidence["projected_prefixes"] = prefixes
    container.set_payload(3, tree.encode())
    adjusted = out / "inner_with_baseline_alias.bin"
    adjusted.write_bytes(container.encode())

    query_paths = list(root_catalog(tree, plc_name)[0])
    if len(query_paths) != len(set(query_paths)) or any("\n" in path or "\r" in path for path in query_paths):
        raise CodecError("decoded native tree contains duplicate or unsafe query names")
    query = out / "query_paths.txt"
    query.write_text("\n".join(query_paths) + "\n", encoding="utf-8")
    probe = out / "native_channel_readback.tsv"
    if query_paths:
        _execute([str(channel_exe), str(adjusted), f"@{query}"], run_dir, probe, timeout, metadata=True)
        channels = _records(probe.read_bytes(), set(query_paths))
    else:
        probe.write_bytes(b"")
        channels = ()
    evidence.update({
        "project_family": project_family, "native_driver_directory": str(vendor),
        "native_driver_files_sha256": staged_hashes, "native_driver_override": driver_dir is not None,
        "device_ui_path": device.ui_path.value, "device_ui_sha256": original_ui_digest,
        "native_plc_alias": selected.name,
        "native_probe_dir": str(out), "native_plc": plc_name,
        "tree_sha256": sha256(adjusted),
        "native_channel_readback_sha256": sha256(probe),
        "native_ui_sha256": next(v for k, v in staged_hashes.items() if k.casefold().endswith(".ui")),
        "native_dto_count": len(channels),
    })
    (out / "evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return S7PlusSelection(cache, tree, channels, evidence)
