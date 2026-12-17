"""Pro S7Plus only. Never attach, start an editor, or replay a native write."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
import sys

from pro_s7plus_bridge import CLIENT, ProBridge, digest
from pro_s7plus_catalog import Catalog, channels, data_records, integer, require, target_device
from pro_s7plus_persistence import ROOT85, check_project, reopen_project, save_project
from sync_plc_to_hmi_online import (
    export_verified_cache, read_json, narrow_plan, root_for_tag, tia_major, s7plus_options, s7plus_plan_rows, tia_source_hashes, verify_cache_output,
)

if str(CLIENT) not in sys.path:
    sys.path.insert(0, str(CLIENT))
from s7plus_engineering_client import IMPORT, PLAN, s7plus_action, verify_apply, verify_plan


def selector(kind, **target):
    return {"action_id": kind, "kind": kind, "target": target}


def catalog(bridge, phase, device, identity, *, ready=False, root85=True):
    clean = phase not in ("catalog", "memory") and not (phase == "baseline" and not ready)
    actions = [selector("device-catalog", module_id=1), selector("data-catalog", module_id=2)]
    if clean:
        # Inspect the data-flush preimage only. data-catalog does not expose dirty state.
        actions.append(selector("data-flush", module_id=2))
    if ready and root85:
        actions.append(selector(ROOT85, whole_project=True))
    devices, data, *checks = bridge.inspect(phase, actions, clean=clean)
    if clean:
        dirty = (devices["native_device_document_dirty_int32"], checks[0]["module_dirty"])
        require(all(type(flag) is int and flag == 0 for flag in dirty), "Unsaved Pro device or data changes")
        require(checks[0]["records"] == data["records"], "Data preimage changed during inspection")
    if ready and root85:
        f4 = checks[-1]
        require(f4.get("ready_if_finally_saved") is True
                and f4.get("original_worker_ready_with_existing_window") is True
                and f4.get("calls_full_project_check_in_read") is False,
                "Original Root85 worker is unavailable")
    row, target, peers = target_device(devices, device, identity)
    device = target["path"][-1]
    variables = data_records(data)
    typed = row
    if "channels" not in row:
        # The original raw SChlInfo words contain no PLC direction or symbolic index.
        probe = s7plus_action(PLAN, {"device": device}, target={"module_id": 1, **target})
        [typed] = bridge.inspect(phase + "_probe", [probe], clean=clean)
        verify_plan(typed, probe["target"])
        require(typed.get("uid") == target["uid"] and typed.get("storage_sha256") == bridge.expected_sha,
                "S7Plus channel probe reported another device or MCP")
    # This binding belongs to the device's status slot, independent of its label.
    status_name = typed.get("status_variable_name")
    status_id = typed.get("status_variable_id")
    if status_name:
        status = variables.get(status_name.casefold())
        require(status is not None and integer(status_id, high=0xfffffffe)
                and status["native_id"] == status_id,
                "Pro status binding differs from the variable catalog")
        status["is_system"] = True
    elif integer(status_id, high=0xfffffffe):
        for variable in variables.values():
            if variable["native_id"] == status_id:
                variable["is_system"] = True
                break
    return Catalog(target, peers, row["native_fields"], channels(row, typed, variables), variables)


def verify_source(plan, options, source, cache_out):
    path = Path(source["path"])
    require(plan.get("device") == options["device"] and plan.get("saved", False) is False,
            "Pro plan reported a different device or an unexpected save")
    is_tia = "project_file" in options
    hashes = tia_source_hashes(path) if is_tia else {path.name: digest(path)}
    require(hashes == source["sha256"], "S7Plus source changed during planning")
    if is_tia:
        key = plan.get("live_project_key")
        roots = plan.get("root_aliases")
        selected = plan.get("selected_project_keys") or ([key] if key else [])
        require(isinstance(roots, dict) and isinstance(selected, list)
                and (selected or not plan["channels"])
                and all(isinstance(k, str) and k.strip() and isinstance(roots.get(k), str)
                        and roots[k].strip() for k in selected), "Missing selected PLC root alias")
    else:
        require(plan["cache_sha256"] == hashes[path.name], "Different AGLink cache in native plan")
    if is_tia:
        require(type(plan.get("tia_project_alias_used")) is bool, "Missing TIA project alias evidence")
    if plan.get("tia_project_alias_used") is True:
        require(is_tia and tia_major(path) >= 21 and "cache_out" in options
                and integer(plan.get("native_parser_records"), low=int(bool(plan["channels"])))
                and all(root_for_tag(row["tag"], roots) in selected for row in plan["channels"]),
                "Incomplete native AP21 alias evidence")
    if "cache_out" in options:
        verify_cache_output(plan, Path(options["cache_out"]), plan["cache_sha256"])
    cache = Path(options["cache_out"]) if "cache_out" in options else path
    if cache_out and Path(cache_out) != cache:
        export_verified_cache(cache, Path(cache_out), plan["cache_sha256"])
    return cache


def configuration_hash(catalog):
    return hashlib.sha256(bytes.fromhex(catalog.fields["driver_configuration_blob_hex"])).hexdigest()


def check_saved(memory, saved, save):
    """Only the native G2 cache may be reserialized. Check every other byte independently."""
    from dataclasses import replace

    projection = save.get("s7plus_store_projection")
    if projection is None:
        return memory.check(saved, {})
    native = str(Path(__file__).resolve().parent / "native")
    if native not in sys.path:
        sys.path.insert(0, native)
    from pro_s7plus_payload import ProDriverPayload

    key = "driver_configuration_blob_hex"
    old, new = (ProDriverPayload.parse(bytes.fromhex(row.fields[key])) for row in (memory, saved))
    count = projection.get("checked_channels")
    require(projection.get("native_cache_verified") is True and integer(count, low=1)
            and count == len(memory.channels) == len(old.indices) == len(new.indices)
            and old.project_list == new.project_list and bool(projection.get("cpu"))
            and old.select_cpu(projection["cpu"]).cpu == new.select_cpu(projection["cpu"]).cpu
            and projection.get("configuration_before") == configuration_hash(memory)
            and projection.get("configuration_after") == configuration_hash(saved)
            and projection.get("cache_before") == hashlib.sha256(old.cache).hexdigest()
            and projection.get("cache_after") == hashlib.sha256(new.cache).hexdigest(),
            "G2 native STORE projection evidence differs from independent readback")
    old.cache = new.cache
    require(old.encode() == bytes.fromhex(saved.fields[key]), "G2 STORE changed fields outside TLV 5")
    projected = replace(memory, fields={**memory.fields, key: saved.fields[key]})
    return {**projected.check(saved, {}), "native_cache_verified": True,
            "tlv5_changed": projection["cache_before"] != projection["cache_after"]}


def check_frontend(plan, original, applied):
    snapshots = [item.get("host_location", {}) for item in (plan, original, applied)]
    present = [item.get("frontend_present", False) for item in snapshots]
    require(all(type(v) is bool and v is present[0] for v in present), "G2 frontend presence changed")
    if not present[0]:
        return {"frontend_present": False}
    fingerprint = plan.get("frontend_fingerprint")
    require(isinstance(fingerprint, str) and fingerprint
            and all(item.get("frontend_fingerprint") == fingerprint for item in (original, applied))
            and all(item.get("frontend_snapshot_verified") is True
                    and item.get("frontend_fingerprint") == fingerprint for item in snapshots),
            "G2 frontend preimages are missing or differ")
    evidence = snapshots[-1]
    checks = ("frontend_repeat_store_verified", "frontend_reloaded", "frontend_store_verified")
    hashes = ("frontend_original_store_sha256", "frontend_source_blob_sha256", "frontend_staged_store_sha256")
    require(all(evidence.get(key) is True for key in checks)
            and all(isinstance(evidence.get(key), str) and re.fullmatch("[0-9a-f]{64}", evidence[key])
                    for key in hashes), "Missing G2 reload or repeated STORE evidence")
    staged = evidence["frontend_staged_store_sha256"]
    require(staged == applied.get("configuration_after_sha256")
            and evidence.get("frontend_cache_reencoded") is (staged != evidence["frontend_source_blob_sha256"]),
            "G2 STORE or re-encoding receipt disagrees with the published configuration")
    return {key: evidence[key] for key in (*checks, *hashes, "frontend_present", "frontend_cache_reencoded")}


def check_import(result, plan, before, request):
    require(result.get("execution_mode") == "direct" and result.get("native_result_may_be_partial") is False
            and result.get("root_save_requested") is False and "root_save" not in result
            and all(type(result.get(k)) is int and result[k] == 1 for k in
                    ("requested_action_count", "completed_action_count")), "Partial or unexpected Pro direct import")
    [preimage] = result["direct_inspection"]["action_preimages"]
    original = preimage["before"]
    require(all(preimage.get(k) == request[k] for k in ("action_id", "kind", "target"))
            and original.get("status") == "device_preimage" and original.get("read_only") is True
            and original.get("write_attempted") is False, "Incorrect Pro import preimage")
    [row] = result["direct_action_results"]
    executed = row["result"]
    require(row["action_id"] == IMPORT and executed["ok"] is True
            and executed.get("explicit_child_flushes_requested") is False,
            "Pro import did not finish in memory")
    applied = verify_apply(executed, {**request["target"], **request["after"]})
    identity = ("device", "uid", "storage_sha256", "configuration_sha256", "channels_sha256",
                "channels_before_count", "variables_before_count", "next_variable_id")
    require(all(plan[k] == original[k] == applied[k] for k in identity)
            and applied["changed"] is True and applied["planned_rebindings"] == 0
            and not any(applied.get(key) for key in ("project_saved", "device_module_saved", "data_module_saved"))
            and applied.get("channels") == plan["channels"] and applied.get("cache_sha256") == plan["cache_sha256"],
            "Pro import differs from the verified plan or saved unexpectedly")
    counts = {"channels_added": plan["planned_channels_added"], "variables_created": plan["planned_variables_created"],
              "channels_before_count": len(before.channels), "batch_size": request["after"]["batch_size"],
              "variables_after_count": len(before.variables) + plan["planned_variables_created"],
              "verified_scalar_indices": len(before.channels) + plan["planned_channels_added"],
              "channels_after_count": len(before.channels) + plan["planned_channels_added"],
              "bound_channels_after_count": sum(bool(ch["var_name"]) for ch in before.channels.values())
              + sum(bool(ch["var_name"]) for ch in plan["channels"] if not ch["existing_channel"])}
    require(all(integer(applied.get(k)) and applied[k] == n for k, n in counts.items()),
            "Pro import counts disagree with channel and variable preimages")
    return {**counts, **check_frontend(plan, original, applied),
            "configuration_after_sha256": applied["configuration_after_sha256"]}


def run(args, project, work, report):
    require(project.is_file() and project.suffix.casefold() == ".mcp" and project.stat().st_size > 0,
            "Select an existing Pro MCP copy")
    require(not any((args.resume_report, args.activate_candidate, args.engine_dll, args.locate_live,
                     args.profile_json, args.dry_run and args.close_reopen)),
            "Pro does not support Stu recovery/activation or Close/Open during dry-run")
    isolated_copy = getattr(args, "prepare_empty_g2", None)
    require(isolated_copy is None or not args.dry_run, "--prepare-empty-g2 cannot run during --dry-run")
    options, importing, source = s7plus_options(args, work)
    if source.get("empty_selection"):
        report["write_attempted"] = False
        return "no_changes"
    if args.s7plus_direction_policy == "native":
        if "tags" in options:
            report["requested_directions"] = [
                {"tag": tag["tag"], "rw_dir": tag["rw_dir"]} for tag in options["tags"] if "rw_dir" in tag]
            options["tags"] = importing["tags"] = [
                {k: v for k, v in tag.items() if k != "rw_dir"} for tag in options["tags"]]
        report["direction_policy"] = "native"
    stages = report["stages"]
    stages["source"] = source
    identity = read_json(Path(args.device_path_file)) if args.device_path_file else None
    bridge = ProBridge(args, project, work, report)
    bridge.capabilities(args.dry_run)
    if isolated_copy is None:
        before = catalog(bridge, "baseline", args.device, identity,
                         ready=not (args.dry_run or args.allow_dirty), root85=not args.no_compile)
    else:
        from pro_s7plus_prepare import prepare_empty_g2
        before = prepare_empty_g2(bridge, isolated_copy=isolated_copy, device=args.device,
                                  identity=identity, dry_run=args.dry_run)
    stages["baseline"] = {"target": before.target, "channel_count": len(before.channels),
                          "variable_count": len(before.variables)}
    target = {"module_id": 1, **before.target}
    args.device = report["device"] = options["device"] = importing["device"] = target["path"][-1]
    plan_action = s7plus_action(PLAN, options, target=target)
    [plan] = bridge.inspect("plan", [plan_action])
    if narrow_plan(plan, args, source, options, importing, before.variables):
        prior_digest = plan["cache_sha256"]
        plan_action = s7plus_action(PLAN, options, target=target)
        [plan] = bridge.inspect("selected_plan", [plan_action])
        require(plan["cache_sha256"] == prior_digest, "S7Plus cache changed during selection")
    # A cold-opened G2 can hold a frontend with an otherwise valid, read-only
    # zero-channel plan. Report that block explicitly without attempting STORE.
    preview = (args.dry_run and not before.channels
               and plan.get("apply_available") is False
               and plan.get("host_location", {}).get("frontend_present") is True
               and plan.get("apply_unavailable_reason") ==
               "An active S7Plus frontend may own unsaved settings. Reopen a clean copy before import.")
    verify_plan(plan, plan_action["target"], require_available=not preview)
    expected = s7plus_plan_rows(plan, options, before.channels, before.variables, require_available=not preview)
    require(plan["uid"] == target["uid"] and plan["storage_sha256"] == bridge.expected_sha
            and plan["configuration_sha256"] == configuration_hash(before)
            and plan["variables_before_count"] == len(before.variables),
            "Pro plan and independent device or data catalog differ")
    require(integer(plan.get("planned_rebindings"), high=0)
            and type(plan.get("changed")) is bool and (plan["changed"] or
                not (plan["planned_channels_added"] or plan["planned_variables_created"])),
            "Unexpected Pro rebindings or inconsistent plan delta")
    require(all(integer(row["rw_dir"], high=2) and integer(row["data_type"]) for row in expected.values()),
            "Invalid Pro channel direction or data type")
    cache = verify_source(plan, options, source, importing.pop("cache_out", None))
    if source.get("replace_cache"):
        export_verified_cache(cache, Path(source["replace_cache"]), plan["cache_sha256"], overwrite=True)
    require(digest(project) == bridge.expected_sha, "MCP changed during read-only planning")
    stages["plan"] = {key: plan[key] for key in (
        "cache_sha256", "selected_count", "planned_channels_added", "planned_variables_created",
        "existing_channels_preserved", "selected_existing_bindings_preserved", "changed", "planned_rebindings")}
    stages["plan"]["ap21_alias_staged"] = plan.get("tia_project_alias_used", False)
    stages["plan"]["apply_available"] = plan["apply_available"]
    if preview:
        stages["plan"]["apply_unavailable_reason"] = plan["apply_unavailable_reason"]
        stages["plan"]["requires_empty_g2_preparation"] = True
    if args.dry_run:
        return "planned"
    if not plan["changed"]:
        stages["unchanged"] = before.check(before, expected)
        return "no_changes"
    importing.pop("project_file", None)
    importing["cache_file"] = str(cache)
    require(digest(cache) == plan["cache_sha256"], "AGLink cache changed before import")
    action = s7plus_action(IMPORT, importing, target=target)
    result = bridge.execute("import", [action])
    stages["import"] = check_import(result, plan, before, action)
    memory = catalog(bridge, "memory", args.device, before.target)
    require(configuration_hash(memory) == stages["import"]["configuration_after_sha256"],
            "S7Plus published configuration differs from the independent memory catalog")
    stages["memory"] = before.check(memory, expected)
    require(digest(project) == bridge.expected_sha, "Unexpected persistence before explicit Pro save")
    if args.no_save:
        report.update(saved=False, native_compile_verified=False)
        return "imported_unsaved"
    populated = {**memory.target, "configuration_sha256": configuration_hash(memory)} if memory.channels else None
    stages["save"] = save_project(bridge.execute, project, populated=populated)
    bridge.expected_sha = stages["save"]["project_sha256"]
    if not args.no_compile:
        stages["root85"] = check_project(bridge.execute, project, bridge.expected_sha)
        bridge.expected_sha = stages["root85"]["project_sha256"]
    else:
        report["native_compile_verified"] = False
    saved = catalog(bridge, "saved", args.device, before.target)
    stages["saved"] = check_saved(memory, saved, stages["save"])
    require(digest(project) == bridge.expected_sha, "MCP changed during post-F4 inspection")
    if args.close_reopen:
        snapshot = bridge.snapshot_path()
        stages["reopen"] = reopen_project(bridge.reopen, project, snapshot, bridge.expected_sha)
        bridge.expected_sha = stages["reopen"]["project_sha256"]
        cold = catalog(bridge, "cold", args.device, before.target)
        stages["cold"] = saved.check(cold, {})
        require(digest(project) == bridge.expected_sha, "MCP changed on cold readback")
    return "verified"


def cmd_pro_sync(args):
    work = Path(args.out_dir).expanduser().resolve()
    project = Path(args.project).expanduser().resolve()
    report = {"ok": False, "family": "pro", "driver": args.driver, "project": str(project),
              "device": args.device, "dry_run": args.dry_run, "stages": {}, "errors": [],
              "automatic_retry": False, "simulation_verified": False, "plc_communication_verified": False}
    output = None
    try:
        work.mkdir(parents=True, exist_ok=True)
        if any(work.iterdir()) and args.overwrite:
            import tempfile
            work = Path(tempfile.mkdtemp(prefix="run-", dir=work))
        require(not any(work.iterdir()), "Use an empty --out-dir to preserve previous request evidence")
        output = work / "online_sync_report.json"
        report["status"] = run(args, project, work, report)
        report["ok"] = True
    except Exception as error:
        report["status"] = "failed"
        report["errors"].append(f"{type(error).__name__}: {error}")
        if hasattr(error, "state"):
            report["transport_state"] = error.state
        if report.get("requests"):
            report["last_request"] = report["requests"][-1]
            report["persistence_attempted"] = any(
                item["phase"] in ("prepare_save", "save") for item in report["requests"])
    try:
        report["project_sha256_after"] = digest(project)
    except OSError as error:
        report["errors"].append(str(error))
        report["ok"] = False
        report["status"] = "failed"
    text = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    if output is not None:
        with output.open("x", encoding="utf-8") as stream:
            stream.write(text + "\n")
    print(text)
    return 0 if report["ok"] else 1
