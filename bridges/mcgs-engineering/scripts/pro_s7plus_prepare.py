"""Explicit one-shot native preparation for an isolated, saved, empty Pro G2 copy."""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import sys

from pro_s7plus_bridge import digest
from pro_s7plus_catalog import integer, require
from pro_s7plus_persistence import save_actions, save_project

_BLOB = "driver_configuration_blob_hex"


def _payload(snapshot):
    # Load the offline codec only for this explicit operation.
    native = str(Path(__file__).resolve().parent / "native")
    if native not in sys.path:
        sys.path.insert(0, native)
    from pro_s7plus_payload import ProDriverPayload

    require(not snapshot.channels and snapshot.fields["records"] == [], "Expected zero G2 host channels")
    data = bytes.fromhex(snapshot.fields[_BLOB])
    parsed = ProDriverPayload.parse(data)
    require(not parsed.indices and len(parsed.project_list) == 1 and parsed.project_list[0].name.strip()
            and parsed.scalar_paths(), "Expected one initialized G2 CPU tree with no channel selections")
    return parsed


def _check_projection(before, after, old, new):
    # ProDriverPayload.encode also rebuilds both framing lengths when TLV 5 shrinks.
    prior = old.cache
    require(prior == new.cache or len(new.cache) == 1, "Unexpected G2 cache replacement")
    old.cache = new.cache
    require(old.encode() == bytes.fromhex(after.fields[_BLOB]),
            "G2 settings, CPU, symbol tree or other configuration changed")
    fields = {**before.fields, _BLOB: after.fields[_BLOB]}
    # Match CDevDll's FieldsProjection during native STORE, including the
    # first save after a cold open. No other flag transition is permitted.
    if "flags_uint32" in fields or "field114_byte" in fields:
        flags, mode = fields.get("flags_uint32"), fields.get("field114_byte")
        require(integer(flags, high=0xffffffff) and integer(mode, high=255), "Invalid Pro STORE flags")
        fields["flags_uint32"] = flags | 0x01000000 if mode else flags & 0xf0ffffff
    projected = replace(before, fields=fields)
    verified = projected.check(after, {})
    return {**verified, "flags_before": before.fields.get("flags_uint32"),
            "flags_after": fields.get("flags_uint32"), "tlv5_changed": prior != new.cache,
            "tlv5_bytes_before": len(prior), "tlv5_bytes_after": len(new.cache),
            "tlv5_sha256_before": sha256(prior).hexdigest(), "tlv5_sha256_after": sha256(new.cache).hexdigest(),
            "empty_marker": new.cache.hex() if len(new.cache) == 1 else None}


def _inspect(bridge, phase, device, identity, *, frontend):
    from sync_plc_to_hmi_pro_s7plus import PLAN, catalog, configuration_hash, s7plus_action, verify_plan

    snapshot = catalog(bridge, phase, device, identity, ready=True)
    payload = _payload(snapshot)
    # A future device-catalog may include typed rows but omit frontend state.
    action = s7plus_action(PLAN, {"device": device}, target={"module_id": 1, **snapshot.target})
    [probe] = bridge.inspect(phase + "_frontend", [action], clean=True)
    verify_plan(probe, action["target"])
    config = configuration_hash(snapshot)
    require(probe.get("ok") is True and probe.get("uid") == snapshot.target["uid"]
            and probe["channel_count"] == 0 and integer(probe.get("channels_before_count"), high=0)
            and integer(probe.get("variables_before_count")) and probe["variables_before_count"] == len(snapshot.variables)
            and probe.get("configuration_sha256") == config
            and probe.get("storage_sha256") == bridge.expected_sha == digest(bridge.project),
            "Empty G2 probe disagrees with the saved catalog or project")
    require(probe.get("host_location", {}).get("frontend_present") is frontend,
            "Expected a loaded G2 frontend before save" if frontend else "G2 frontend was not released")
    return snapshot, payload, config


def prepare_empty_g2(bridge, *, isolated_copy, device, identity=None, dry_run):
    """Return a fresh saved Catalog. Call after capabilities, before any source plan.

    isolated_copy is the absolute MCP path explicitly supplied with --prepare-empty-g2.
    Only the user can attest that this is a disposable copy. Never retry after a failure.
    """
    require(dry_run is False and bridge.report.get("dry_run") is False,
            "--prepare-empty-g2 cannot run during --dry-run")
    require(isinstance(isolated_copy, (str, Path)) and isolated_copy,
            "--prepare-empty-g2 requires the absolute path of an isolated MCP copy")
    project = bridge.project
    path = Path(isolated_copy)
    require(path.is_absolute() and path.suffix.casefold() == ".mcp" and path.is_file()
            and not path.is_symlink() and path.stat().st_nlink == 1
            and path.resolve(strict=True) == project == path and digest(project) == bridge.expected_sha,
            "Select the exact isolated MCP copy explicitly and verify its SHA-256")
    stages = bridge.report["stages"]
    require("prepare_empty_g2" not in stages, "Refusing to replay G2 preparation")
    stage = stages["prepare_empty_g2"] = {"isolated_copy": str(path), "project_sha256_before": bridge.expected_sha,
                                        "save_attempted": False, "verified": False}
    before, old, config = _inspect(bridge, "prepare_before", device, identity, frontend=True)
    stage.update(target=before.target, configuration_sha256_before=config)

    def execute(phase, actions):
        require(phase == "save" and actions == save_actions() and not stage["save_attempted"]
                and digest(project) == bridge.expected_sha == stage["project_sha256_before"],
                "Changed G2 preparation request or MCP")
        actions[0]["after"]["prepare_empty_s7plus"] = {
            **before.target, "project_sha256": bridge.expected_sha, "configuration_sha256": config}
        stage["save_attempted"] = True
        receipt = bridge.execute("prepare_save", actions)
        flush = receipt["direct_action_results"][0]["result"]["actions"][1]["flush"]
        require(flush.get("saved_empty_s7plus_frontend_released") is True
                and flush.get("complete_native_save_postimage_verified") is True,
                "Missing verified native empty G2 release")
        return receipt

    saved = stage["save"] = save_project(execute, project)
    require(saved["data_save_called"] is False, "Unexpected Pro data document change during G2 preparation")
    bridge.expected_sha = saved["project_sha256"]
    after, new, after_config = _inspect(bridge, "prepare_after", device, before.target, frontend=False)
    stage.update(configuration_sha256_after=after_config, **_check_projection(before, after, old, new))
    require(digest(project) == bridge.expected_sha, "Prepared MCP changed after verification")
    stage["verified"] = True
    return after
