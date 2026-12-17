"""Assemble an offline portable payload from checked publisher inputs.

Never import the staged bridge or execute staged binaries. All output lives in
the builder's private workspace. Paths in generated records are relative.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys
import zipfile


REPOSITORY = Path(__file__).resolve().parents[1]
RELEASE = "v0.1.4"
BRIDGE_CONTRACT = "assets/pro-native-bridge/portable-bridge/contract.json"
BRIDGE_MATERIALIZER = "assets/pro-native-bridge/portable-bridge/materialize.py"
PACKAGE_INDEX = "references/package-files.sha256.json"


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def encoded(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def read(path: Path):
    return json.loads(path.read_bytes())


def _manifest(path: Path) -> dict:
    """Read release component declarations without JSON's last-key-wins behavior."""
    def fields(pairs):
        record = {}
        for key, value in pairs:
            if key in record:
                raise ValueError(f"Duplicate component field in {path.name}: {key}")
            if not re.fullmatch("[a-z][a-z0-9_.-]*", key):
                raise ValueError(f"Noncanonical component field in {path.name}: {key}")
            record[key] = value
        for key, value in record.items():
            if ((key == "sha256" or key.endswith("_sha256"))
                    and (not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value))):
                raise ValueError(f"Expected lowercase SHA-256 in {path.name}: {key}")
        return record

    document = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=fields)
    if not isinstance(document, dict):
        raise ValueError(f"Invalid component manifest: {path.name}")
    return document


def checked(root: Path, name: str, sha: str | None = None) -> Path:
    if (not isinstance(name, str) or re.search(r'[\\:\x00-\x1f<>|?*"]', name)
            or any(not p or p.endswith((".", " ")) or re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", p, re.I)
                   for p in name.split("/"))):
        raise ValueError(f"Invalid relative path: {name}")
    base = root.resolve(strict=True)
    target = (base / name).resolve(strict=True)
    if not target.is_relative_to(base) or not target.is_file():
        raise ValueError(f"File outside delivery: {name}")
    if sha is not None and digest(target) != sha.lower():
        raise ValueError(f"Checksum mismatch: {name}")
    return target


def configure_python(directory: Path) -> None:
    """Use the ABI of the staged interpreter, not the build host's version."""
    names = {p.stem.lower() for p in directory.glob("python3*._pth")}
    if not names:
        names = {p.stem.lower() for p in directory.glob("python3*.zip")}
    matched = False
    for name in sorted(names):
        match = re.fullmatch(r"python3(\d+)[a-z]*", name)
        if not match or int(match[1]) < 11:
            continue
        stdlib = name + ".zip"
        if not (directory / stdlib).is_file():
            stdlib = "python3" + match[1] + ".zip"
        if not (directory / stdlib).is_file() or not (directory / (name + ".dll")).is_file():
            continue
        paths = [stdlib, ".", "Lib/site-packages", "../../", "../../bridges/mcgs-engineering/scripts"]
        (directory / (name + "._pth")).write_text("\n".join(paths) + "\n", encoding="utf8", newline="\n")
        matched = True
    if not matched or not (directory / "python.exe").is_file():
        raise ValueError("Expected a Python 3.11+ embeddable interpreter, DLL and standard library")


def public_proof(raw: bytes) -> bytes:
    if b"local_official_help" not in raw:
        return raw
    data = json.loads(raw)
    help_info = data.get("local_official_help") if isinstance(data, dict) else None
    if not isinstance(help_info, dict) or not help_info.get("path"):
        return raw
    help_info["path"] = ""
    return encoded(data)


def pack_sources(delivery: Path, repository: Path, external: Path) -> None:
    contract = delivery / "source-and-dependency-manifest.json"
    manifest = read(contract)
    if manifest.get("source_count", len(manifest["sources"])) != len(manifest["sources"]):
        raise ValueError("Invalid source count")
    entries, seen = {}, set()
    for section, prefix, key, base in (
        ("sources", "sources", "name", repository),
        ("owned_artifacts", "artifacts", "task_relative_file", external),
    ):
        for row in manifest[section]:
            name = prefix + "/" + row[key]
            if name.casefold() in seen:
                raise ValueError(f"Duplicate Pro source path: {name}")
            seen.add(name.casefold())
            entries[name] = (base, row["sha256"].lower())
    redacted = []
    with zipfile.ZipFile(delivery / "pro-source-pack.zip", "x") as archive:
        for name, (base, expected) in sorted(entries.items()):
            raw = checked(base, name).read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected:
                raise ValueError(f"Checksum mismatch: {name}")
            if name.startswith("artifacts/") and name.lower().endswith(".json"):
                clean = public_proof(raw)
                if clean != raw:
                    redacted.append(dict(path=name, origin_sha256=expected, sha256=hashlib.sha256(clean).hexdigest()))
                    raw = clean
            # Explicit timestamp and permissions make the inner archive reproducible.
            member = zipfile.ZipInfo(name)
            member.create_system = 0
            member.external_attr = 0x20
            archive.writestr(member, raw)
    if redacted:
        index = dict(schema="mcgs-public-proof/v1", source_manifest_sha256=digest(contract), files=redacted)
        (delivery / "pro-source-public.json").write_bytes(encoded(index))


def _component(directory: Path, row: dict, *, length: str | None = None) -> str:
    """Check the exact basename, digest and every declared size before publishing."""
    if not isinstance(row, dict):
        raise ValueError("Invalid component record")
    name, sha = row.get("file"), row.get("sha256")
    if (not isinstance(name, str) or "/" in name
            or not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha)):
        raise ValueError(f"Invalid component name or SHA-256: {name}")
    size = checked(directory, name, sha).stat().st_size
    if not size:
        raise ValueError(f"Empty component: {name}")
    # The bridge uses bytes, Pro v1 uses size and Stu currently publishes only a digest.
    for field in ("bytes", "size"):
        if field == length or field in row:
            if type(row.get(field)) is not int or row[field] != size:
                raise ValueError(f"Component byte count mismatch ({field}): {name}")
    return name


def _release_bundle(repository: Path, skill: Path, release: str | None):
    """Bind both manifests to the publisher's contract, independent of staged Python."""
    root = skill / "bundle"
    transport = root / "engine/bridge"
    inventory = _manifest(transport / "portable-bridge-manifest.json")
    trusted = checked(repository / "bridges/mcgs-engineering", BRIDGE_CONTRACT)
    contract = _manifest(checked(skill, BRIDGE_CONTRACT, digest(trusted)))
    # Compare all fields, including every GUID, role, mapping offset and prefix.
    # JSON types matter here: Python's True == 1 == 1.0 would accept another schema.
    if (type(inventory.get("schema")) is not int or inventory["schema"] != 1
            or inventory.get("contract") != contract["release"]
            or json.dumps(inventory.get("identity"), sort_keys=True) != json.dumps(contract, sort_keys=True)
            or inventory.get("receiver_compilation_required") is not False
            or inventory.get("vendor_files_included") is not False):
        raise ValueError("Transport identity differs from the release contract")
    rows = inventory.get("artifacts")
    names = {contract[key] for key in ("client_file", "bridge_file", "hook_file")}
    if not isinstance(rows, list) or len(rows) != 3:
        raise ValueError("Expected exactly three bridge artifacts")
    files = {}
    for row in rows:
        name = row.get("file") if isinstance(row, dict) else None
        if not isinstance(name, str) or name not in names or name in files:
            raise ValueError("Missing, duplicate or unexpected bridge artifact")
        _component(transport, row, length="bytes")
        files[name] = row
    hook, artifact = inventory.get("native_hook"), files[contract["hook_file"]]
    if (not isinstance(hook, dict) or type(hook.get("bytes")) is not int
            or hook.get("file", artifact["file"]) != artifact["file"]
            or ("size" in hook and (type(hook["size"]) is not int or hook["size"] != artifact["bytes"]))
            or hook["bytes"] != artifact["bytes"] or hook.get("sha256") != artifact["sha256"]):
        raise ValueError("Native hook differs from its bridge artifact")
    release = release or RELEASE
    business = root / "engine/business"
    pro = _manifest(business / "portable-engine-manifest.json")
    stu = _manifest(business / "stu/stu-engine-manifest.json")
    if (pro.get("schema") != "mcgs-portable-engine-release/v1"
            or pro.get("engine_contract") != "mcgs-portable-engine/v1" or stu.get("family") != "stu"):
        raise ValueError("Unexpected business engine contract")
    pro_name = "engine/business/" + _component(business, pro, length="size")
    stu_name = "engine/business/stu/" + _component(business / "stu", stu)
    if not all(name.lower().endswith(".dll") for name in (pro_name, stu_name)):
        raise ValueError("Expected business engine DLLs")
    bundle = dict(schema="mcgs-turnkey-bundle/v1", portable=True, release=release,
                  bridge_artifacts="engine/bridge", business_engine=pro_name,
                  business_engines=dict(stu=stu_name), products=[])
    return bundle, pro, stu


def write_pointer(skill: Path, release: str | None = None) -> None:
    bundle, pro, stu = _release_bundle(REPOSITORY, skill, release)
    assets = skill / "assets/pro-native-bridge"
    inputs = {}
    for key, path in (("source_manifest_sha256", "delivery/source/source-and-dependency-manifest.json"),
                      ("source_catalog_sha256", "abi-adapter/catalogs/source-addresses.json")):
        if key not in pro:
            raise ValueError(f"Missing Pro source contract: {key}")
        checked(assets, path, pro[key])
        inputs[key] = pro[key]
    verifier = _delivery_verifier(REPOSITORY, skill)
    fingerprint = verifier.verify_stu_sources(skill, stu, require_index=True)
    pointer = dict(schema=1, bundle_root="bundle", release=bundle["release"], receiver_compilation_required=False,
                   packaged_engine_sha256=pro["sha256"], source_contract=inputs,
                   stu_engine_sha256=stu["sha256"], stu_engine_source_sha256=fingerprint)
    (skill / "bundle/bundle.json").write_bytes(encoded(bundle))
    (skill / "turnkey-location.json").write_bytes(encoded(pointer))


def _delivery_verifier(repository: Path, skill: Path):
    # Rebuilding both staging manifests must not authorize a reduced input set.
    if not (skill / PACKAGE_INDEX).is_file():
        raise ValueError("Missing Stu package index")
    checked(skill, PACKAGE_INDEX, digest(checked(repository / "bridges/mcgs-engineering", PACKAGE_INDEX)))
    # Use the publisher-side verifier. Neither the staged DLLs nor user-provided
    # Python files in the selected delivery are imported by this check.
    script = REPOSITORY / "bridges/mcgs-engineering/scripts/turnkey_bundle.py"
    spec = importlib.util.spec_from_file_location("_delivery_verifier", script)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    return verifier


def _verify_materializer(repository: Path, skill: Path) -> None:
    # The loader is outside bundle/. Require its exact path in both publisher
    # inputs, independently of the staged files and their outer manifest.
    allowed = read(Path(__file__).with_name("Portable-AllowList.json"))
    sources = allowed.get("bridgeSources")
    if (allowed.get("schema") != "PlcMcgsSync.payload/v1" or not isinstance(sources, list)
            or sources.count(BRIDGE_MATERIALIZER) != 1):
        raise ValueError(f"Missing release allow-list entry: {BRIDGE_MATERIALIZER}")
    index = read(repository / "bridges/mcgs-engineering" / PACKAGE_INDEX)
    record = next((row for row in index["files"] if row["file"] == BRIDGE_MATERIALIZER), None)
    path = skill.resolve() / BRIDGE_MATERIALIZER
    if (not record or not path.is_file() or path.resolve() != path
            or path.stat().st_size != record["bytes"] or not path.read_text("utf-8-sig").strip()
            or digest(path) != record["sha256"]):
        raise ValueError(f"Missing, empty or unindexed release module: {BRIDGE_MATERIALIZER}")


def verify_delivery(repository: Path, skill: Path):
    verifier = _delivery_verifier(repository, skill)
    root = skill / "bundle"
    metadata = _manifest(root / "bundle.json")
    pointer = _manifest(skill / "turnkey-location.json")
    if metadata.get("release") != RELEASE or pointer.get("release") != RELEASE:
        raise ValueError("Portable bundle and pointer must target " + RELEASE)
    expected, _, _ = _release_bundle(repository, skill, RELEASE)
    if metadata != expected:
        raise ValueError("Portable bundle does not select the verified components")
    verified = verifier.verify_complete(root, strict_release=True)
    _verify_materializer(repository, skill)
    return verified


def prepare_pro_sources(delivery: Path, repository: Path, external: Path) -> None:
    """Accept one publisher format. verify_delivery checks the resulting archive in full."""
    names = ("pro-source-pack.zip", "pro-source-public.json")
    if not any((external / name).exists() for name in names):
        pack_sources(delivery, repository, external)
        return
    if (external / "artifacts").exists() or not all((external / name).is_file() for name in names):
        raise ValueError("Expected the public Pro archive and proof together, without raw artifacts")
    # Pre-sanitized evidence is immutable. Also bind every shipped source to this checkout.
    for row in read(delivery / "source-and-dependency-manifest.json")["sources"]:
        checked(repository, "sources/" + row["name"], row["sha256"])
    for name in names:
        with (delivery / name).open("xb") as target:
            target.write(checked(external, name).read_bytes())


def main(output: Path, repository: Path, staging: Path):
    configure_python(output / "runtime/python")
    skill = output / "bridges/mcgs-engineering"
    pro = Path("assets/pro-native-bridge/delivery/source")
    prepare_pro_sources(skill / pro, repository / "bridges/mcgs-engineering" / pro, staging / "pro-assets/delivery/source")
    template = staging / "bundle/bundle.json"
    if template.is_file() and _manifest(template).get("release") != RELEASE:
        raise ValueError("Bridge staging release must match " + RELEASE)
    write_pointer(skill, RELEASE)
    verify_delivery(repository, skill)


if __name__ == "__main__":
    main(*(Path(arg).resolve(strict=True) for arg in sys.argv[1:]))
