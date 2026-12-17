"""Verify Pro direct persistence, a fresh Root85 check, and optional Close/Open.

The caller binds the editor, scope and request IDs and retains the raw receipts.
Each callback submits once. A failed receipt may follow a real native write.
"""
import hashlib
from pathlib import Path, PureWindowsPath
import re

from pro_s7plus_catalog import tag_driver


ROOT85 = "project-check-original-root85"
_ACKS = ("run_original_root85", "confirm_project_already_saved", "allow_original_worker_ui",
         "allow_original_worker_persistence", "preserve_original_warnings_and_exceptions",
         "accept_unknown_error_warning_counts")


def save_actions():
    # Direct execution creates an independent plan for each explicit flush.
    # Only root-flush requests the batch-level RootSave.
    return [
        {"action_id": "save_device", "kind": "device-tree-flush", "target": {"module_id": 1},
         "after": {"allow_original_native_save_projection": True, "configuration_unchanged": True}},
        {"action_id": "save_data", "kind": "data-flush", "target": {"module_id": 2}, "after": {}},
        {"action_id": "save_root", "kind": "root-flush", "target": {}, "after": {}},
    ]


def check_actions():
    return [{"action_id": "root85", "kind": ROOT85, "target": {"whole_project": True},
             "after": dict.fromkeys(_ACKS, True)}]


def _require(condition, reason):
    if not condition:
        raise ValueError("Pro persistence evidence: " + reason)


def _expect(row, **fields):
    _require(isinstance(row, dict), "missing receipt object")
    for key, expected in fields.items():
        value = row.get(key)
        # Native integer zero must not accept JSON false, and vice versa.
        _require(type(value) is type(expected) and value == expected, "missing or unexpected " + key)
    return row


def _same_path(value, expected):
    _require(isinstance(value, str) and Path(value).is_absolute()
             and Path(value).resolve() == expected.resolve(), "project or snapshot path mismatch")


def _sha(value):
    _require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value), "invalid SHA-256")
    return value


def _document(value):
    _require(isinstance(value, str) and re.fullmatch(r"0x[0-9a-fA-F]{8}", value) and int(value, 16),
             "missing current project document")
    return value


def _file(path, expected=None):
    _require(path.suffix.lower() == ".mcp" and path.is_file(), "expected an existing MCP file")
    before = path.stat()
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    after = path.stat()
    _require(before.st_size > 0 and before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns
             and before.st_ino == after.st_ino, "MCP is empty or changed during readback")
    if expected is not None:
        _require(_sha(expected) == digest, "MCP SHA-256 differs from the native receipt")
    return {"project_sha256": digest, "byte_length": after.st_size}


def _direct(receipt, actions, project):
    """Use the sequential per-action results, not the flattened apply/flush list."""
    count = len(actions)
    _expect(receipt, ok=True, execution_mode="direct", op="engineering-edit-batch",
            requested_action_count=count, completed_action_count=count, native_result_may_be_partial=False)
    _same_path(receipt.get("actual_project"), project)
    rows = receipt.get("direct_action_results")
    _require(isinstance(rows, list) and len(rows) == count, "incomplete direct results")
    results = []
    document = None
    for row, action in zip(rows, actions):
        kind = action["kind"]
        _expect(row, action_id=action["action_id"])
        summary = _expect(row.get("direct_summary"))
        _same_path(summary.get("project_path"), project)
        if document is None:
            document = _document(summary.get("root"))
        else:
            _expect(summary, root=document)
        _sha(summary.get("disk_sha256"))
        saving = kind != ROOT85
        result = _expect(row.get("result"), ok=True, explicit_child_flushes_requested=saving,
                         root_save_requested=kind == "root-flush")
        if kind != "root-flush":
            _require("root_save" not in result, "unexpected RootSave")
        reports = result.get("actions")
        _require(isinstance(reports, list) and len(reports) == (2 if saving else 1),
                 "missing or duplicated native report for " + kind)
        applied = _expect(_expect(reports[0], unit=kind).get("apply"), ok=True, kind=kind)
        if saving:
            _expect(_expect(reports[1], unit=kind).get("flush"), ok=True, root_save_called=False)
        results.append((summary, result, reports[1]["flush"] if saving else applied))
    return results


def verify_store(target, configuration, probe):
    """New UI names require a live STORE preflight from the same device and build."""
    uid = target["uid"]
    _require(tag_driver(uid), "unsupported Pro S7Plus STORE driver")
    proof = probe.get("store_preflight")
    if "store_preflight" not in probe and PureWindowsPath(uid).name.casefold() == "siemens_s7plus_1200_1500_tag.ui":
        # Older engines have a literal STORE allowlist containing only this filename.
        _require(probe.get("uid", uid) == uid and probe.get("configuration_sha256", configuration) == configuration,
                 "legacy STORE driver or configuration mismatch")
        return None
    _expect(proof, uid=uid, configuration_sha256=_sha(configuration), supported=True, write_attempted=False)
    path = probe.get("driver_path")
    _require(probe.get("uid") == uid and probe.get("configuration_sha256") == configuration
             and isinstance(proof.get("file_version"), str)
             and re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", proof["file_version"])
             and any(int(n) for n in proof["file_version"].split("."))
             and tag_driver(path) and PureWindowsPath(path).name.casefold() == PureWindowsPath(uid).name.casefold()
             and (not PureWindowsPath(uid).is_absolute() or PureWindowsPath(path) == PureWindowsPath(uid)),
             "invalid S7Plus STORE version, configuration or UID")
    _sha(proof.get("image_sha256"))
    return proof


def save_project(execute, project: Path, *, populated=None) -> dict:
    """Flush both modules, save the root once and independently hash its output."""
    before = _file(project)
    actions = save_actions()
    if populated is not None:
        _require(tag_driver(populated.get("uid")), "unsupported Pro S7Plus STORE driver")
        _sha(populated.get("configuration_sha256"))
        actions[0]["after"]["verify_populated_s7plus"] = {
            **populated, "project_sha256": before["project_sha256"]}
    receipt = execute("save", actions)
    (first, _, device), (second, _, data), (third, batch, _) = _direct(receipt, actions, project)
    _expect(first, disk_sha256=before["project_sha256"])
    device_sha = _sha(device.get("own_persistence_storage_sha256"))
    _expect(device, module_id=1, native_save_called_once=True, native_save_normally_returned=True,
            complete_native_save_postimage_verified=True, unrelated_storage_rebase=False,
            storage_sha256_after_complete_postimage=device_sha)
    # The driver may finish writing during full native postimage verification.
    # Only that verified boundary can become the next document's preimage.
    returned_sha = _sha(device.get("storage_sha256_immediately_after_native_return"))
    if returned_sha != device_sha:
        _expect(device, own_save_boundary_completion=(
            "normal C0DocDev.SaveData return plus complete exact tree/cache postimage, before any cleanup/setter"))
    _expect(second, disk_sha256=device_sha)
    dirty = data.get("dirty_before")
    _require(type(dirty) is int and dirty in (0, 1), "invalid data dirty_before")
    _expect(data, module_id=2, native_save_called=bool(dirty), native_return=bool(dirty), dirty_after=0)
    if not dirty:
        _expect(third, disk_sha256=device_sha)
    root = _expect(batch.get("root_save"), ok=True, native_save_return_verified=True, root_modified=0,
                   root_document=third["root"],
                   write_attempted=True, sha256_before=third["disk_sha256"])
    _expect(receipt, root_save_requested=True, root_save=root)
    _same_path(root.get("path"), project)
    _require(type(root.get("native_return")) is int and root["native_return"] != 0, "RootSave failed")
    evidence = {}
    projection = device.get("s7plus_store_projection")
    if projection is not None:
        _require(populated is not None, "unrequested G2 projection")
        _expect(projection, native_cache_verified=True, configuration_before=populated["configuration_sha256"])
        for key in ("configuration_before", "configuration_after", "cache_before", "cache_after"):
            _sha(projection.get(key))
        evidence["s7plus_store_projection"] = projection
    return {**_file(project, _sha(root.get("sha256_after"))), **evidence, "device_storage_sha256": device_sha,
            "device_return_sha256": returned_sha, "device_write_settled_during_verification": returned_sha != device_sha,
            "data_save_called": bool(dirty), "root_save_verified": True}


def check_project(execute, project: Path, expected_sha256: str) -> dict:
    """Run a separate Root85 request on the saved project and require a full zero-error report."""
    _file(project, _sha(expected_sha256))
    actions = check_actions()
    receipt = execute("root85", actions)
    [(summary, result, check)] = _direct(receipt, actions, project)
    _expect(summary, disk_sha256=expected_sha256, root_modified=0)
    _expect(check, original_full_project_worker_called=True, original_worker_call_entered=True,
            original_worker_returned=True, original_worker_return_int32=0, native_check_passed=True,
            bridge_flush_or_root_save_called=False, project_sha256_before_worker=expected_sha256,
            error_warning_counts_known=True, all_error_warning_records_covered=True, error_count=0)
    after_sha = _sha(check.get("project_sha256_after_worker"))
    before = _expect(check.get("state_before"), root=summary["root"], root_modified=0,
                     project_sha256=expected_sha256)
    after = _expect(check.get("state_after"), root=summary["root"], root_compile_valid_raw=1,
                    root_modified=0, project_sha256=after_sha)
    _same_path(before.get("actual_project"), project)
    _same_path(after.get("actual_project"), project)
    warnings = check.get("warning_count")
    _require(type(warnings) is int and warnings >= 0, "missing or invalid warning_count")
    for report in (result, receipt):
        _expect(report, native_configuration_check_completed=True, native_configuration_check_passed=True,
                native_configuration_check_verified=True, native_configuration_check_return_int32=0,
                error_warning_counts_known=True, error_count=0, warning_count=warnings, root_save_requested=False)
    _expect(result, all_error_warning_records_covered=True)
    _expect(after, error_warning_counts_known=True, error_count=0, warning_count=warnings)
    diagnostic = _expect(check.get("original_diagnostic_report"), same_check_operation_verified=True,
                         source="original-Root85-ObjectErrorDlg-completed-report", error_count=0, warning_count=warnings)
    rows = diagnostic.get("all_native_rows")
    _require(isinstance(rows, list) and len(rows) == warnings, "incomplete Root85 diagnostic rows")
    for row in rows:
        _expect(row, severity="warning")
        cells = row.get("native_cells")
        _require(isinstance(cells, list) and cells and all(isinstance(cell, str) for cell in cells),
                 "missing Root85 warning details")
    # The original worker may compact or persist independently of the bridge.
    return {**_file(project, after_sha), "project_sha256_before_worker": expected_sha256,
            "native_check_passed": True, "error_count": 0, "warning_count": warnings, "warnings": rows}


def reopen_project(reopen, project: Path, closed_copy: Path, expected_sha256: str) -> dict:
    """Verify Close/Open and both on-disk images. The caller still checks cold catalogs."""
    _file(project, _sha(expected_sha256))
    _require(closed_copy.suffix.lower() == ".mcp" and not closed_copy.exists() and not closed_copy.is_symlink()
             and closed_copy.resolve() != project.resolve(), "closed snapshot needs a new separate MCP path")
    result = _expect(reopen("reopen", closed_copy), ok=True, op="engineering-project-close-reopen-original",
                     close_entered=True, close_returned=True, close_confirmed_empty=True, open_entered=True,
                     open_returned=True, open_confirmed_same_project=True, lifecycle_completed=True,
                     normal_project_closed_then_reopened_verified=True, native_outcome_unknown=False,
                     old_context_used_after_close=False)
    _same_path(result.get("actual_project"), project)
    before = _expect(result.get("state_before"), root_modified=0, project_sha256=expected_sha256)
    _same_path(before.get("actual_project"), project)
    _expect(result.get("closed_globals"), current_root="0x00000000", canonical_root="0x00000000")
    snapshot = _expect(result.get("closed_snapshot"), source_opened_with_write_delete_denied=True,
                       copy_created_new_and_flushed=True)
    _same_path(snapshot.get("file"), closed_copy)
    copy = _file(closed_copy, _sha(snapshot.get("sha256")))
    _expect(snapshot, byte_length=copy["byte_length"])
    _require(not closed_copy.samefile(project) and not closed_copy.is_symlink(), "invalid closed snapshot")
    opened_sha = _sha(result.get("original_open_disk_sha256"))
    after = _expect(result.get("state_after"), root_modified=0, project_sha256=opened_sha)
    _same_path(after.get("actual_project"), project)
    root = _document(after.get("root"))
    _expect(after, object_root=root)
    _expect(result, open_returned_document=root, original_open_changed_physical_sha=opened_sha != expected_sha256)
    _expect(after.get("globals"), current_root=root, canonical_root=root)
    return {**_file(project, _sha(result.get("project_sha256_after_summary"))),
            "closed_copy": str(closed_copy), "closed_copy_sha256": copy["project_sha256"],
            "closed_copy_bytes": copy["byte_length"], "original_open_disk_sha256": opened_sha,
            "closed_copy_matches_before_close": copy["project_sha256"] == expected_sha256,
            "original_open_changed_physical_sha": result["original_open_changed_physical_sha"],
            "normal_project_closed_then_reopened_verified": True}
