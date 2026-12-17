"""Translate Siemens symbol options to Pro inspection and direct-edit actions.

Only input normalization is shared with Stu. The Pro queue freezes the action
and binds its hash to one request under the caller's configured delivery scope.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import sys
import uuid

# Support both the packaged scripts entry and the asset entry run directly.
_SCRIPTS = str(Path(__file__).resolve().parents[3] / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
from stu_native_client import (
    DEVICE_S7PLUS_IMPORT_COMMAND as IMPORT,
    DEVICE_S7PLUS_PLAN_COMMAND as PLAN,
    s7plus_plan_counts_match,
    s7plus_specification,
    sha256_text,
    valid_s7plus_text,
    validate_device_s7plus_options,
)


def s7plus_action(command, options, *, target=None):
    """Keep the full read-only selection in both Pro preimages."""
    if command not in (PLAN, IMPORT):
        raise ValueError("Expected a device-s7plus-plan or device-s7plus-import action")
    options = validate_device_s7plus_options(options, importing=command == IMPORT, family="pro")
    if options.get("save"):
        raise ValueError("Pro requires save=false and separate persistence and Root85 actions")
    if target is None:
        target = {}
    if not isinstance(target, dict) or target.keys() - {"module_id", "path", "uid"}:
        raise ValueError("Pro device identity accepts only module_id, path and uid")
    module_id = target.get("module_id", 1)
    if type(module_id) is not int or module_id != 1:
        raise ValueError("Expected Pro device module 1")
    if "path" in target or "uid" in target:
        path, uid = target.get("path"), target.get("uid")
        if (not isinstance(path, list) or not path
                or not all(valid_s7plus_text(name, 256) for name in path)
                or not valid_s7plus_text(uid, 32767)
                or not re.search(r"s7[ _.-]*(?:plus|\+).*\.ui$", PureWindowsPath(uid).name, re.I)
                or options.get("device", path[-1]).casefold() not in
                {path[-1].casefold(), "/".join(path).casefold()}):
            raise ValueError("Expected the complete Pro device path and matching S7Plus driver UID")
        options["device"] = path[-1]
    action = {"action_id": command, "kind": command}
    if command == IMPORT:
        action["after"] = {key: options.pop(key) for key in ("batch_size", "save")}
    action["target"] = {"module_id": 1, **target, **options}
    return action


def _verified_device(receipt, selector):
    actual = receipt.get("device")
    expected = selector.get("device")
    if not valid_s7plus_text(actual, 256):
        return False
    if expected and expected.casefold() != actual.casefold() and expected.rsplit("/", 1)[-1].casefold() != actual.casefold():
        return False
    uid = selector.get("uid")
    return not uid or "uid" not in receipt or str(receipt["uid"]).casefold() == uid.casefold()


def verify_plan(before, target, *, require_available=True):
    if (not _verified_device(before, target) or before.get("read_only") is not True
            or before.get("write_attempted") is not False or before.get("saved") is not False
            or before.get("native_result_may_be_partial") is not False):
        raise ValueError("Unexpected device or write in a Pro S7Plus plan")
    if not ({"project_file", "cache_file"} & target.keys()):
        if (before.get("status") != "driver_probed" or before.get("operation_phase") != "complete"
                or not isinstance(before.get("channels"), list) or type(before.get("channel_count")) is not int
                or before["channel_count"] != len(before["channels"])):
            raise ValueError("Expected a read-only driver probe")
        return
    empty_preview = target.get("tags") == [] and not target.get("path_prefixes")
    if (before.get("status") != "planned"
            or (empty_preview and (before.get("channels") != [] or before.get("changed", False) is not False))
            or not s7plus_plan_counts_match(before, require_available=require_available and not empty_preview)
            or before.get("naming_conflicts") != [] or before.get("unsupported_types") != []):
        reason = before.get("apply_unavailable_reason")
        raise ValueError("Incomplete or conflicting Pro S7Plus plan" + (f" ({reason})" if reason else ""))


def verify_apply(executed, options):
    actions = executed.get("actions")
    if (not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict)
            or actions[0].get("unit") != IMPORT or not isinstance(actions[0].get("apply"), dict)):
        raise ValueError("Expected exactly one S7Plus import result")
    applied = actions[0]["apply"]
    if (applied.get("ok") is not True or applied.get("status") != "imported_unsaved"
            or applied.get("saved") is not False or applied.get("batch_size") != options["batch_size"]
            or type(applied.get("changed")) is not bool or applied.get("write_attempted") is not applied["changed"]
            or applied.get("tree_published") is not applied["changed"] or applied.get("read_only") is not False
            or applied.get("bindings_verified") is not True or applied.get("native_result_may_be_partial") is not False
            or not _verified_device(applied, options)):
        raise ValueError("The S7Plus import did not verify the requested target, bindings and save state")
    counts = ("channels_before_count", "channels_after_count", "channels_added", "variables_created",
              "bound_channels_after_count", "batch_size")
    if (not s7plus_plan_counts_match(applied) or not applied["channels"] or options.get("tags") == []
            or any(type(applied.get(key)) is not int or applied[key] < 0 for key in counts)
            or applied["planned_channels_added"] != applied["channels_added"]
            or applied["planned_variables_created"] != applied["variables_created"]
            or applied["channels_after_count"] != applied["channels_before_count"] + applied["channels_added"]
            or applied["bound_channels_after_count"] > applied["channels_after_count"]):
        raise ValueError("Inconsistent S7Plus import counts")
    return applied


def _verify_source_result(result, options, cache_sha):
    if not ({"cache_file", "project_file"} & options.keys()):
        return
    digest = result.get("cache_sha256")
    if not sha256_text(digest) or (cache_sha is not None and digest != cache_sha):
        raise ValueError("Missing or different S7Plus cache digest")
    rows = result.get("channels")
    if not isinstance(rows, list) or (not rows and result.get("changed")):
        raise ValueError("Missing S7Plus selection")
    requested = {row["tag"]: row for row in options.get("tags", [])}
    prefixes = tuple(prefix.rstrip(".") for prefix in options.get("path_prefixes", []))
    seen = set()
    for row in rows:
        tag = row.get("tag") if isinstance(row, dict) else None
        if not isinstance(tag, str) or not tag or tag in seen:
            raise ValueError("Invalid or duplicate S7Plus tag in result")
        seen.add(tag)
        if tag in requested:
            expected = requested[tag]
            if any(type(row.get(k)) is not type(v) or row[k] != v for k, v in expected.items()):
                raise ValueError("Requested S7Plus tag binding or direction differs")
        elif ("tags" in options or prefixes) and not any(tag == p or tag.startswith(p + ".") for p in prefixes):
            raise ValueError("Unexpected S7Plus tag in result")
    if requested.keys() - seen:
        raise ValueError("Missing requested S7Plus tag")


def _verify_receipt(action, project, receipt, cache_sha, project_sha):
    """Do not accept the queue envelope alone, especially on a partial inspection."""
    from engineering_session import editor_identity

    if action["kind"] == PLAN:
        inspect = receipt
        if (receipt.get("op") != "engineering-edit-inspect"
                or receipt.get("inspection_completed") is not True
                or receipt.get("write_attempted") is not False
                or receipt.get("all_requested_features_available") is not True
                or receipt.get("partial_inspection") is not False
                or receipt.get("unsupported_actions") != []):
            raise ValueError("The Pro engine did not return a complete read-only S7Plus inspection")
    else:
        inspect = receipt.get("direct_inspection")
        results = receipt.get("direct_action_results")
        if (receipt.get("op") != "engineering-edit-batch"
                or receipt.get("execution_mode") != "direct"
                or receipt.get("native_result_may_be_partial") is not False
                or not all(type(receipt.get(key)) is int and receipt[key] == 1
                           for key in ("requested_action_count", "completed_action_count"))
                or not isinstance(results, list) or len(results) != 1
                or not isinstance(results[0], dict) or results[0].get("action_id") != action["action_id"]
                or not isinstance(results[0].get("result"), dict)
                or results[0]["result"].get("ok") is not True):
            raise ValueError("The Pro engine did not confirm the requested S7Plus import")
    if not isinstance(inspect, dict):
        raise ValueError("Missing Pro inspection")
    identity = editor_identity(inspect, str(project))
    if (any(type(value) is not int or value <= 0 for value in identity[:3])
            or not isinstance(identity[4], str) or not re.fullmatch("[a-fA-F0-9]{64}", identity[4])):
        raise ValueError("Invalid Pro editor identity")
    if "actual_project" in receipt and receipt["actual_project"] != inspect["actual_project"]:
        editor_identity({**inspect, "actual_project": receipt["actual_project"]}, str(project))
    rows = inspect.get("action_preimages")
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or any(rows[0].get(key) != action[key] for key in ("action_id", "kind", "target"))
            or not isinstance(rows[0].get("before"), dict) or not rows[0]["before"]
            or rows[0]["before"].get("ok") is False):
        raise ValueError("Missing or mismatched Pro S7Plus device preimage")
    if action["kind"] == PLAN:
        verify_plan(rows[0]["before"], action["target"])
        _verify_source_result(rows[0]["before"], action["target"], cache_sha)
    else:
        if (receipt.get("root_save_requested") is not False or "root_save" in receipt
                or results[0]["result"].get("explicit_child_flushes_requested") is not False):
            raise ValueError("Pro import attempted an unexpected project save")
        before = rows[0]["before"]
        if (before.get("status") != "device_preimage" or not _verified_device(before, action["target"])
                or before.get("write_attempted") is not False or before.get("read_only") is not True):
            raise ValueError("Missing original Pro S7Plus device preimage")
        options = {**action["target"], **action["after"], "device": before["device"]}
        if before.get("uid"):
            options["uid"] = before["uid"]
        applied = verify_apply(results[0]["result"], options)
        windows = applied.get("verified_status_windows")
        if (type(windows) is not int or windows <= 0 or not sha256_text(project_sha)
                or before.get("storage_sha256") != project_sha or applied.get("storage_sha256") != project_sha):
            raise ValueError("Missing native Pro status window evidence for the original MCP")
        _verify_source_result(applied, options, cache_sha)


def submit_s7plus(command, project, options, *, request_id=None, timeout=30, target=None):
    """Submit exactly once. Preserve native diagnostics and queue identity on failure."""
    # Validate before importing the delivery client or staging a queue request.
    action = s7plus_action(command, options, target=target)
    import edit_batch_client as batch
    from native_service import dispatch

    project = batch.input_file(project)
    if project.suffix.casefold() != ".mcp" or not project.stat().st_size:
        raise ValueError("A Pro S7Plus command requires a non-empty .MCP project")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError("Timeout must be finite and nonnegative")
    transport = batch.load_client()
    if request_id is not None and (not isinstance(request_id, str) or not request_id
                                   or request_id.upper() in transport.RESERVED):
        raise ValueError("Invalid request id")
    specification = {"actions": [action]}
    if command == IMPORT:
        # Pro file persistence and Root85 are separate requests after readback.
        specification.update(commit=False, save_scope={"root_save": False})
    message = {"method": "inspect" if command == PLAN else "execute",
               "project": str(project), "specification": specification,
               "id": request_id or "s7plus_" + uuid.uuid4().hex, "timeout": timeout}
    # This local digest is only a receipt cross-check. The native write gate
    # reads and verifies the actual editor-bound project independently.
    project_sha = cache_sha = None
    if command == IMPORT:
        with project.open("rb") as stream:
            project_sha = hashlib.file_digest(stream, "sha256").hexdigest()
    normalized = action["target"]
    if "cache_file" in normalized:
        with Path(normalized["cache_file"]).open("rb") as stream:
            cache_sha = hashlib.file_digest(stream, "sha256").hexdigest()
    try:
        receipt = dispatch(message)["result"]
    except (transport.SubmissionError, transport.QueueTimeout) as error:
        return {"ok": False, "automatic_retry": False, "error_type": type(error).__name__,
                "error": str(error), "transport_state": error.state}
    if receipt.get("ok") is True:
        try:
            _verify_receipt(action, project, receipt, cache_sha, project_sha)
        except ValueError as error:
            return {"ok": False, "automatic_retry": False, "error_type": "IncompleteS7PlusReceipt",
                    "error": str(error), "request_id": receipt.get("request_id"),
                    "queue_request_sha256": receipt.get("queue_request_sha256"), "native_receipt": receipt}
    return receipt


def main(argv):
    import edit_batch_client as batch

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("command", choices=(PLAN, IMPORT))
    parser.add_argument("--project", required=True)
    parser.add_argument("--spec", help="S7Plus driver options as JSON. Omit only for a device probe.")
    parser.add_argument("--device-path-file", help="JSON object with path and uid for an exact Pro device")
    parser.add_argument("--out", help="New receipt file under the configured runtime")
    parser.add_argument("--id")
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args(argv)
    output = batch.owned_file(args.out, False) if args.out else None
    if output is not None:
        if not output.is_relative_to(batch.RUNTIME):
            raise ValueError("The result file must stay under runtime_root")
        if os.path.lexists(args.out) or os.path.lexists(output):
            raise FileExistsError(output)
    options = s7plus_specification(args.spec, importing=args.command == IMPORT)
    if output is not None and "cache_out" in options and Path(options["cache_out"]) == output:
        raise ValueError("The result file and cache_out must differ")
    target = None
    if args.device_path_file:
        target, _ = batch.read_json(batch.input_file(args.device_path_file))
        if target.keys() != {"path", "uid"}:
            raise ValueError("Device identity requires exactly path and uid")
        target["module_id"] = 1
    receipt = submit_s7plus(args.command, args.project, options, request_id=args.id,
                            timeout=args.timeout, target=target)
    if output is not None:
        batch.write_new(output, receipt)
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    if receipt.get("error_type") == "IncompleteS7PlusReceipt":
        return 2
    return 0 if receipt.get("ok") is True else 1
