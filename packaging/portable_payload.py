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


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def encoded(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def read(path: Path):
    return json.loads(path.read_bytes())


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


def write_pointer(skill: Path, release: str | None = None) -> None:
    root = skill / "bundle"
    transport = root / "engine/bridge"
    inventory = read(transport / "portable-bridge-manifest.json")
    files = set()
    for row in inventory["artifacts"]:
        checked(transport, row["file"], row["sha256"])
        folded = row["file"].casefold()
        if folded in files:
            raise ValueError("Duplicate bridge artifact")
        files.add(folded)
    for key in ("client_file", "bridge_file", "hook_file"):
        if inventory["identity"][key].casefold() not in files:
            raise ValueError(f"Missing bridge component: {key}")
    release = release or inventory.get("release") or inventory["contract"]
    business = root / "engine/business"
    pro = read(business / "portable-engine-manifest.json")
    stu = read(business / "stu/stu-engine-manifest.json")
    pro_name, stu_name = "engine/business/" + pro["file"], "engine/business/stu/" + stu["file"]
    checked(root, pro_name, pro["sha256"])
    checked(root, stu_name, stu["sha256"])
    assets = skill / "assets/pro-native-bridge"
    inputs = {}
    for key, path in (("source_manifest_sha256", "delivery/source/source-and-dependency-manifest.json"),
                      ("source_catalog_sha256", "abi-adapter/catalogs/source-addresses.json")):
        checked(assets, path, pro[key])
        inputs[key] = pro[key].lower()
    sources = sorted((row["file"], row["sha256"]) for row in stu["sources"])
    if not sources or len({name.casefold() for name, _ in sources}) != len(sources):
        raise ValueError("Missing or duplicate Stu source records")
    for name, sha in sources:
        checked(skill, name, sha)
    fingerprint = hashlib.sha256(encoded(sources)).hexdigest()
    bundle = dict(schema="mcgs-turnkey-bundle/v1", portable=True, release=release,
                  bridge_artifacts="engine/bridge", business_engine=pro_name,
                  business_engines=dict(stu=stu_name), products=[])
    pointer = dict(schema=1, bundle_root="bundle", release=release, receiver_compilation_required=False,
                   packaged_engine_sha256=pro["sha256"].lower(), source_contract=inputs,
                   stu_engine_sha256=stu["sha256"].lower(), stu_engine_source_sha256=fingerprint)
    (root / "bundle.json").write_bytes(encoded(bundle))
    (skill / "turnkey-location.json").write_bytes(encoded(pointer))


def verify_delivery(repository: Path, skill: Path):
    # Use the publisher-side verifier. Neither the staged DLLs nor user-provided
    # Python files in the selected delivery are imported by this check.
    script = repository / "bridges/mcgs-engineering/scripts/turnkey_bundle.py"
    spec = importlib.util.spec_from_file_location("_delivery_verifier", script)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    return verifier.verify_complete(skill / "bundle")


def main(output: Path, repository: Path, staging: Path):
    configure_python(output / "runtime/python")
    skill = output / "bridges/mcgs-engineering"
    pro = Path("assets/pro-native-bridge/delivery/source")
    pack_sources(skill / pro, repository / "bridges/mcgs-engineering" / pro, staging / "pro-assets/delivery/source")
    template = staging / "bundle/bundle.json"
    write_pointer(skill, read(template).get("release") if template.is_file() else None)
    verify_delivery(repository, skill)


if __name__ == "__main__":
    main(*(Path(arg).resolve(strict=True) for arg in sys.argv[1:]))
