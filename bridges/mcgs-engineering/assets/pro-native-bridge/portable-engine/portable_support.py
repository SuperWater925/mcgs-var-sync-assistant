"""Shared release/target DATA contracts for the precompiled portable engine.

This module never starts an editor, generates target C#, or invokes a compiler.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import sys
import zipfile
import zlib

ROOT = Path(__file__).resolve().parent.parent
CONTRACT = "mcgs-portable-engine/v1"
BINDING_SCHEMA = "mcgs-portable-engine-binding/v1"
PORTABLE_FIELDS = {"portable_engine_contract", "portable_binding_file", "portable_binding_sha256"}
SHA = re.compile(r"[a-f0-9]{64}")


def need(value, message):
    if not value:
        raise ValueError(message)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def preparation_input_sha256(stage=None, abi_catalog=None, module_overrides=None):
    """Fingerprint the inputs that produce a portable ABI binding on this machine."""
    from capstone import __version__ as decoder_version

    adapter = ROOT / "abi-adapter"
    source_stage = Path(stage or ROOT / "delivery/source")
    catalog = Path(abi_catalog or adapter / "catalogs/reference.json.gz")
    sources = {
        "source_manifest": source_stage / "source-and-dependency-manifest.json",
        "reference_catalog": catalog,
        "source_addresses": adapter / "catalogs/source-addresses.json",
        "profile_field_modules": adapter / "catalogs/profile-field-modules.json",
        "materialize": ROOT / "portable-engine/materialize.py",
        "portable_support": Path(__file__),
        "path_rewriter": ROOT / "delivery/bind_common_delivery.v5.py",
        "delivery_file_support": ROOT / "delivery/delivery_file_support.py",
        "delivery_config": ROOT / "delivery/device-entry-v2/native_delivery_config.py",
    }
    sources.update((file.relative_to(ROOT).as_posix(), file) for file in adapter.glob("*.py"))
    if _plain_entry(source_stage / _PUBLIC_INDEX):
        sources["public_proofs"] = source_stage / _PUBLIC_INDEX
        sources["public_verifier"] = _BUNDLE_VERIFIER
    checksums = {name: digest(file.read_bytes()) for name, file in sorted(sources.items())}
    if _plain_entry(source_stage / SOURCE_PACK):
        with (source_stage / SOURCE_PACK).open("rb") as stream:
            checksums["source_pack"] = hashlib.file_digest(stream, "sha256").hexdigest()
    overrides = sorted((name, str(Path(path).resolve())) for name, path in (module_overrides or {}).items())
    return digest(encoded({"schema": 1, "decoder": decoder_version, "sources": checksums,
                           "module_overrides": overrides}))


def write_new(file, raw):
    file = Path(file)
    file.parent.mkdir(parents=True, exist_ok=True)
    with file.open("xb") as stream:
        stream.write(raw)
        stream.flush()


def binder_module():
    for folder in (ROOT / "delivery", ROOT / "delivery/device-entry-v2", ROOT / "abi-adapter", ROOT / "bootstrap"):
        if str(folder) not in sys.path:
            sys.path.insert(0, str(folder))
    spec = importlib.util.spec_from_file_location("mcgs_portable_legacy_binder", ROOT / "delivery/bind_common_delivery.v5.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def source_key(row, kind="a"):
    return kind + ":" + PureWindowsPath(row["source"]).name + ":" + str(row["start"]) + ":" + str(row["end"])


SOURCE_PACK = "pro-source-pack.zip"
_PUBLIC_INDEX = "pro-source-public.json"
# Always get verifier code from this distribution, never from the chosen data stage.
_BUNDLE_VERIFIER = ROOT.parent.parent / "scripts/turnkey_bundle.py"
# The published inventory is ~7 MiB, with no individual file over 1 MiB.
_MAX_FILE = 8 << 20
_MAX_TOTAL = 32 << 20


def _plain_entry(path, directory=False):
    """Only a genuinely absent file may fall back to the archive."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    need(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
         and (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode),
         "Unexpected link or file type in Pro delivery: " + path.name)
    return True


def _source_name(name):
    # Paths are manifest keys, never destinations. Reject aliases on all OSes,
    # including backslashes that ZipInfo can silently translate on Windows.
    need(isinstance(name, str) and name.startswith(("sources/", "artifacts/"))
         and not re.search(r'[\\:\x00-\x1f<>|"?*]', name), "Invalid Pro source path")
    for part in name.split("/"):
        need(part and not part.endswith((".", " "))
             and not re.fullmatch(r"(CON|PRN|AUX|NUL|CLOCK\$|COM[1-9]|LPT[1-9])(?:\..*)?", part, re.I),
             "Invalid Pro source path component")
    return name


def _source_inventory(manifest, sources_only):
    expected, folded = {}, set()
    sections = [("sources", "sources", "name")]
    if not sources_only:
        sections.append(("owned_artifacts", "artifacts", "task_relative_file"))
    for key, directory, field in sections:
        for row in manifest[key]:
            name = _source_name(directory + "/" + row[field])
            need(name.casefold() not in folded and SHA.fullmatch(row["sha256"]),
                 "Duplicate source path or invalid SHA: " + name)
            folded.add(name.casefold())
            expected[name] = row["sha256"]
    need(manifest.get("source_count", len(manifest["sources"])) == len(manifest["sources"]),
         "Pro source manifest count differs")
    return expected


def _packed_inputs(path, expected):
    """Check the whole directory before inflating any data. Never extract paths."""
    need(path.stat().st_size <= 2 * _MAX_TOTAL, "Pro source archive is too large")
    try:
        with zipfile.ZipFile(path, "r") as archive:
            members = {}
            total = 0
            for item in archive.infolist():
                name = _source_name(item.orig_filename)
                need(name == item.filename and name in expected and name not in members,
                     "Unexpected or duplicate Pro source entry: " + name)
                need(stat.S_IFMT(item.external_attr >> 16) in (0, stat.S_IFREG)
                     and not item.external_attr & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DIRECTORY)
                     and not item.flag_bits & 1
                     and item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED),
                     "Unsupported Pro source entry: " + name)
                total += item.file_size
                need(item.file_size <= _MAX_FILE and total <= _MAX_TOTAL, "Pro source inputs exceed limits")
                members[name] = item
            result = {}
            for name, item in members.items():
                raw = archive.read(item)
                need(len(raw) == item.file_size and digest(raw) == expected[name],
                     "Pro source archive checksum differs: " + name)
                result[name] = raw
            return result
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, zlib.error, EOFError) as exc:
        raise ValueError("Invalid Pro source archive: " + str(exc)) from exc


def _public_inventory(stage, manifest):
    """Apply the publisher's proof map to a private copy until every byte is verified."""
    contract = stage / "source-and-dependency-manifest.json"
    need(_plain_entry(contract), "Missing original Pro source manifest")
    need(_BUNDLE_VERIFIER.is_file(), "Missing bundled public evidence verifier")
    spec = importlib.util.spec_from_file_location("_mcgs_public_verifier", _BUNDLE_VERIFIER)
    need(spec and spec.loader, "Cannot load bundled public evidence verifier")
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    raw = contract.read_bytes()
    candidate = json.loads(raw)
    try:
        original = _source_inventory(candidate, False)
        verifier.apply_public_proofs(stage, candidate)
        expected = _source_inventory(candidate, False)
        changed = {name for name in expected if original[name] != expected[name]}
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Invalid Pro source manifest or public evidence index") from exc
    # Turnkey may have applied the same map already. Do not accept a different
    # source snapshot, nor accumulate more aliases with each validation.
    need(manifest == candidate or manifest == json.loads(raw), "Different Pro source manifest supplied")
    return candidate, expected, changed


def verified_source_files(stage, manifest, *, sources_only=False):
    """Read a single immutable byte snapshot, keyed relative to delivery/source.

    The publisher may have just the C# sources. Target preparation always
    requires the complete manifest, including every profile and review file.
    """
    stage = Path(stage).absolute()
    need(_plain_entry(stage, directory=True), "Missing Pro source directory")
    candidate, changed = None, ()
    if not sources_only and _plain_entry(stage / _PUBLIC_INDEX):
        candidate, expected, changed = _public_inventory(stage, manifest)
    else:
        expected = _source_inventory(manifest, sources_only)
    archive = stage / SOURCE_PACK
    packed = _packed_inputs(archive, expected) if _plain_entry(archive) else {}
    # Check directories once, stopping at the first missing component. In
    # particular, never ask Windows to open a long missing ZIP member path.
    dirs = {stage: True}
    result = {}
    total = 0
    for name, sha in expected.items():
        parts = name.split("/")
        parent = stage
        for part in parts[:-1]:
            parent /= part
            if parent not in dirs:
                dirs[parent] = _plain_entry(parent, directory=True)
            if not dirs[parent]:
                break
        file = parent / parts[-1]
        if dirs[parent] and _plain_entry(file):
            with file.open("rb") as stream:
                size = os.fstat(stream.fileno()).st_size
                need(size <= _MAX_FILE, "Pro source input exceeds limit: " + name)
                raw = stream.read(size + 1)
            need(len(raw) == size and digest(raw) == sha, "Pro source checksum differs: " + name)
        else:
            need(name in packed, "Missing Pro source input: " + name)
            raw = packed[name]
        total += len(raw)
        need(total <= _MAX_TOTAL, "Pro source inputs exceed limits")
        result[name] = raw
    if candidate is not None:
        for name in changed:
            evidence = json.loads(result[name])
            help_info = evidence.get("local_official_help") if isinstance(evidence, dict) else None
            need(isinstance(help_info, dict) and help_info.get("path") == "",
                 "Public Pro evidence must have a cleared local help path: " + name)
        # Keep compile-time pins available to downstream dependency resolution.
        # Never change the original manifest on disk, even for a failed read.
        declared_aliases(candidate, {})
        manifest["owned_artifacts"] = candidate["owned_artifacts"]
    return result


def reference_aliases(stage, manifest, common_pins):
    """Target preparation requires the complete matching set of local profiles."""
    verified_source_files(stage, manifest)
    return declared_aliases(manifest, common_pins)


def declared_aliases(manifest, common_pins):
    """Map compile-time string literals to the runtime keys declared in the manifest."""
    aliases = {}
    for row in manifest["owned_artifacts"]:
        relative = row["task_relative_file"]
        need(SHA.fullmatch(row["sha256"]), "Invalid dependency digest: " + relative)
        # Identical immutable files may occur under several evidence roles.
        # Match the existing dependency DAG's canonical first-content alias.
        aliases.setdefault(row["sha256"], relative)
        for value in row.get("origin_sha256_aliases", []):
            need(isinstance(value, str) and SHA.fullmatch(value), "Invalid owned SHA alias")
            need(value not in aliases or aliases[value] == relative, "Owned SHA alias collision")
            aliases[value] = relative
    known = {row["task_relative_file"] for row in manifest["owned_artifacts"]}
    for value, relative in common_pins.items():
        need(relative in known and (value not in aliases or aliases[value] == relative), "Named owned SHA alias differs: " + relative)
        aliases[value] = relative
    return aliases


def validate_portable_scope(scope, verify_files=True):
    """Optional extension; legacy scopes remain unchanged and return None."""
    present = PORTABLE_FIELDS.intersection(scope)
    if not present:
        return None
    need(present == PORTABLE_FIELDS and scope["portable_engine_contract"] == CONTRACT, "Portable engine scope contract differs")
    file = Path(scope["portable_binding_file"])
    need(file.is_absolute() and file.resolve().is_relative_to(Path(scope["engineering_root"]).resolve()), "Portable binding must be inside its declared engineering payload")
    need(isinstance(scope["portable_binding_sha256"], str) and SHA.fullmatch(scope["portable_binding_sha256"]), "Portable binding requires its actual SHA")
    if not verify_files:
        return None
    raw = file.read_bytes()
    need(digest(raw) == scope["portable_binding_sha256"], "Portable binding bytes differ")
    binding = json.loads(raw.decode("utf-8-sig"))
    need(binding.get("schema") == BINDING_SCHEMA and binding.get("engine_contract") == CONTRACT, "Portable binding schema differs")
    index = Path(binding["profile_index_file"])
    need(index.is_absolute() and index.resolve().is_relative_to((Path(scope["engineering_root"]) / "task-evidence").resolve()), "Portable index escapes evidence root")
    need(SHA.fullmatch(binding["profile_index_sha256"]) and digest(index.read_bytes()) == binding["profile_index_sha256"], "Portable index SHA differs")
    return binding
