"""Integration test inputs are opt-in. Never search real projects or engine state."""
import os
from pathlib import Path

from engine.bridge_paths import bridge_root


def sample(key: str) -> Path:
    """Return the selected sample or a non-existent path for an unset key."""
    value = os.environ.get("PLCMCGSSYNC_TEST_" + key, "").strip()
    if value:
        return Path(value).expanduser().absolute()
    # This module is a regular file. No child can resolve to a real sample.
    return Path(__file__).resolve() / key


def native_enabled() -> bool:
    """Do not load an installed runtime just because one exists on this host."""
    return any(os.environ.get("PLCMCGSSYNC_" + key) == "1" for key in
               ("TEST_NATIVE", "M4_REAL", "TRACKM_REAL", "TRACKU_REAL"))


def fake_pro_delivery(case, *, set_root=True):
    """Exercise real file/digest checks against inert test data in a temporary tree."""
    import hashlib
    import json
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from engine.adapters.hmi import native_aliases

    root = Path(case.enterContext(TemporaryDirectory())).resolve()
    bundle = root / "example-release"
    folder = bundle / "engine/business"
    folder.mkdir(parents=True)
    stub = folder / "McgsEngineering.Portable.dll"
    stub.write_bytes(b"unit test data, not an executable")
    sha = hashlib.sha256(stub.read_bytes()).hexdigest()
    contract = {}
    for key, relative in native_aliases._PRO_INPUTS.items():
        record = root / "assets/pro-native-bridge" / relative
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_bytes(key.encode())
        contract[key] = hashlib.sha256(record.read_bytes()).hexdigest()
    pointer = dict(schema=1, bundle_root=str(bundle), release=bundle.name,
                   source_contract=contract, packaged_engine_sha256=sha)
    (root / "turnkey-location.json").write_text(json.dumps(pointer), encoding="utf8")
    (bundle / "bundle.json").write_text(json.dumps(dict(
        release=bundle.name, business_engine=stub.relative_to(bundle).as_posix())), encoding="utf8")
    (folder / "portable-engine-manifest.json").write_text(json.dumps(dict(
        schema="mcgs-portable-engine-release/v1", file=stub.name, sha256=sha, **contract)), encoding="utf8")
    if set_root:
        case.enterContext(patch.dict(os.environ, MCGS_ENGINEERING_ROOT=str(root)))
    return pointer


__all__ = ["bridge_root", "fake_pro_delivery", "native_enabled", "sample"]
