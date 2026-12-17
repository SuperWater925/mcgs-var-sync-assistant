"""Independently read a SmokeTest run. Does not open Portal or write bytecode."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_ENV = "TIA_MANIFEST_SCRIPTS"


def manifest_scripts(override: Path | None) -> Path:
    configured = os.environ.get(SCRIPTS_ENV)
    directory = override or (Path(configured) if configured else REPO_ROOT / "bridges" / "mcgs-engineering" / "scripts")
    return directory.expanduser().resolve()


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def require(ok: bool, message: str):
    if not ok:
        raise ValueError(message)


def verify(run: Path, scripts: Path, engine: bool) -> dict:
    sys.path.insert(0, str(scripts.resolve()))
    from tia_manifest_model import build_manifest

    raw = run / "raw"
    receipt = read(raw / "collector_receipt.json")
    full, reused = read(run / "full.json"), read(run / "incremental.json")
    require(full["cache_index"] == reused["cache_index"], "The unmodified index changed")
    final = run / "repair.json" if (run / "repair.json").is_file() else run / "incremental.json"
    require(receipt == read(final), "The final receipt differs from stdout")
    require(receipt["project_before"] == receipt["project_after"], "Project revision changed")
    xml = {p.relative_to(raw).as_posix(): p for p in raw.rglob("*.xml")}
    require(bool(xml) or not any(receipt["capture"].get(key) for key in
                                  ("db_inventory", "tag_table_inventory", "udt_inventory")),
            "No exported XML files for nonempty inventory")
    require(xml.keys() == receipt["cache_index"].keys(), "XML file set differs from cache")
    for relative, path in xml.items():
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        require(receipt["cache_index"][relative]["sha256"] == digest, relative)

    model = build_manifest(raw, project=receipt["project"], capture=receipt["capture"])
    coverage = model["coverage"]
    counts = coverage["inventory_comparison"]
    for key in ("db_inventory", "tag_table_inventory", "udt_inventory"):
        item = counts[key]
        require(not item["missing_names"] and not item["extra_names"], key)
    expected = sum(any(isinstance(value, bool) for value in flags.values())
                   for tags in read(raw / "tag_attributes.json").values() for flags in tags.values())
    require(coverage["plc_tags_with_native_flag_readback"] == expected, "Incomplete flag readback")
    result = {
        "sha256_checks": len(xml),
        "inventory": counts,
        "parsed_tag_permissions": expected,
        "tag_count": len(model["tags"]),
        "technology_count": len(read(raw / "technology" / "typed_inventory.json")),
        "unresolved_counts": coverage["unresolved_counts"],
    }
    if engine:
        sys.path.insert(0, str(REPO_ROOT))
        from engine.adapters.plc.tia_portal import SimaticML, _validate

        reader = SimaticML()
        _validate(receipt, "export")
        tags, rows, _, warnings = reader.read(raw, receipt, {}, force_full=False)
        tags2, rows2, hits, _ = reader.read(raw, receipt, {}, force_full=False)
        require(len(tags) == len(tags2) and len(rows) == len(rows2) == hits == len(xml), "Engine XML cache mismatch")
        result["track_b"] = {
            "ir_count": len(tags), "blocks": len(rows), "second_xml_hits": hits,
            "eligibility": dict(Counter(t.eligibility for t in tags)), "warnings": warnings,
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path, help="Directory printed by SmokeTest.ps1")
    parser.add_argument("--scripts", type=Path, help=(
        f"Directory containing tia_manifest_model.py (default: {SCRIPTS_ENV}, then bridges/mcgs-engineering/scripts/)"
    ))
    parser.add_argument("--engine", action="store_true", help="Also check engine schema and XML cache")
    args = parser.parse_args()
    scripts = manifest_scripts(args.scripts)
    if not (scripts / "tia_manifest_model.py").is_file():
        parser.error(f"Missing tia_manifest_model.py in {scripts}. Set --scripts or {SCRIPTS_ENV} to its directory.")
    print(json.dumps(verify(args.run.resolve(), scripts, args.engine), ensure_ascii=False, indent=2))
