"""Separate persisted mode preferences from evidence about an individual operation."""
from engine.adapters.hmi.driver_registry import evaluate_driver_compatibility

READ_ONLY = "该驱动暂不支持自动写入，仅支持只读比对与导出变更表"


def writable(binding, *, required=False):
    decision = evaluate_driver_compatibility(binding.plc_platform, binding.hmi_platform,
                                             binding.hmi_driver, binding.hmi_mode)
    if not decision["compatible"]:
        raise ValueError(decision["reason"])
    allowed = decision["real_write_supported"] is True
    if required and not allowed:
        raise ValueError(READ_ONLY)
    return allowed


def mode_of(binding):
    if not writable(binding):
        return "read_only"
    driver = evaluate_driver_compatibility(binding.plc_platform, binding.hmi_platform,
                                           binding.hmi_driver, binding.hmi_mode)["resolved_driver"]
    if driver == "inovance_freetag" and binding.hmi_mode in ("online_stu", "offline_mcs"):
        return binding.hmi_mode + "_freetag"
    return binding.hmi_mode


def evidence(config, route=None, receipt=None, *, committed=False):
    """Only native bridges that verified errors==0 and saved the project attest compilation."""
    route = route or config
    raw = receipt or {}
    mode = mode_of(route)
    verified = bool(committed and mode in ("online_stu", "online_stu_freetag", "online_pro")
                    and raw.get("native_compile_verified") is True and raw.get("simulated") is not True
                    and type(raw.get("errors")) is int and raw["errors"] == 0 and raw.get("dry_run") is not True
                    and raw.get("committed") is not False and raw.get("mocked") is not True)
    fields = dict(hmi_mode=config.hmi_mode, execution_mode=mode,
                  real_write_supported=writable(config), native_compile_verified=verified)
    return dict(fields, receipt={**raw, **fields})


def public_evidence(data):
    # Native receipts can carry paths to private exports, connection material
    # or raw snapshots. Only copy reviewed fields to the ledger and IPC.
    keys = ("hmi_mode", "execution_mode", "real_write_supported", "native_compile_verified")
    safe = {k: data[k] for k in keys if k in data}
    raw = data.get("receipt") or {}
    receipt = {k: raw[k] for k in (
        "run_id", "backup_id", "project_sha256", "source_sha256", "published", "committed", "dry_run",
        "errors", "new_errors", "warnings", "table_count", "channel_count", "variable_count", "before_channel_count",
        "before_variable_count", "added_channel_count", "allocated_object_count", "preflight_passed",
        "independent_readback", "zero_dangling_channels", "dangling_channel_count", "references_rechecked",
        "all_unlisted_fields_unchanged", "all_written_values_reread_equal", "all_original_rows_preserved",
        "variable_ids_unchanged", "driver", "device_row", "device_name", "checked_device_rows",
        "removed_var_ids", "removed_var_names", "removed_paths", "changed_paths", "renamed_variables",
        "updated_group_ids", "updated_variables",
        "proofs", "accepted_ids", "mixed_batch", "restored_sha256", "first_import", "initialized_symbol_store",
        "requires_clean_reopen", "same_process_reopened", "catalog_readback",
        "deleted_variable_count", "deleted_channel_count", "remaining_device_edges",
        "survivor_ids_verified", "survivor_channel_identity_verified",
        "closed_sha256", "closed_tables_checked", "closed_logically_equivalent",
        "reopened_sha256", "reopened_tables_checked", "before_open_sha256",
        "project_closed", "project_reopened", "comment_count", "comment_edits", "native_comment_saves"
    ) if k in raw}
    for group, fields in (
        ("timings_ms", ("route_ms", "verify_ms", "tia_ms", "collect_ms", "ready_ms", "s7_cache_ms",
                        "snapshot_ms", "diff_ms", "apply_ms", "total_ms", "dispatch_ms", "stable_ms",
                        "preflight_ms", "backup_ms", "commit_ms", "route_recheck_ms", "inspect_ms",
                        "delete_ms", "compile_ms", "save_ms", "readback_ms", "delete_check_ms", "capabilities_ms",
                        "device_catalog_ms", "data_catalog_ms", "dry_sync_ms", "write_sync_ms",
                        "sync_queue_ms", "native_plan_ms", "native_import_ms", "native_compile_ms", "native_save_ms",
                        "g2_symbols_ms", "g2_tree_ms", "g2_total_ms", "parallel_ms", "hmi_branch_ms",
                        "join_ms", "preimage_ms", "fingerprints_ms", "catalog_reuse_count",
                        "caps_reuse_count", "revision_retries", "native_memory_ms", "native_after_ms", "freshness_ms")),
        ("collection", ("elapsed_ms", "connect_ms", "collection_ms", "reused_connection", "exported_count",
                        "reused_count", "removed_count", "xml_cache_hits", "ir_cache_hit")),
    ):
        values = raw.get(group)
        if isinstance(values, dict):
            receipt[group] = {k: values[k] for k in fields if type(values.get(k)) in (int, float, bool)}
    return dict(safe, receipt={**receipt, **safe})
