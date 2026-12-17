"""Independently verify this invocation's Stu S7Plus command and native receipts."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from pathlib import Path

from engine.core.errors import user_message
from engine.core.sync_trace import current_scan
from .stu_python import check_reuse, digest, seal
from .stu_bindings import creation_matches, device_candidates, root_alias, same_cpu


def _require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def _load(folder, key):
    path = folder / (key + ".json")
    _require(path.resolve().parent == folder.resolve() and path.is_file(), "原厂阶段回执路径不符")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def failed_phase(folder):
    """A failure beyond 04 can be diagnosed but must never permit a retry."""
    files = {p.stem for p in folder.glob("[0-9]*.json")}
    for key, label in (("09_", "保存后实时库回读"), ("08_", "保存后设备回读"),
                       ("07_", "工程保存"), ("06b_", "保存前通道回读"),
                       ("06_", "原厂 F4 编译"), ("05_", "内存导入")):
        if any(name.startswith(key) for name in files):
            if key == "09_":
                try:
                    def ids(prefix):
                        return {r["name"]: r["native_id"] for name in files if name.startswith(prefix)
                                for r in _load(folder, name)["records"]}
                    old, new = ids("03_data_catalog_before_"), ids("09_data_catalog_after_")
                    drift = sorted(name for name in old.keys() & new.keys() if old[name] != new[name])
                    if drift:
                        first = drift[0]
                        return (f"{label}发现 {len(drift)} 个既有变量 ID 发生变化"
                                f"（{user_message(first)[:64]} {old[first]}→{new[first]}）")
                except (ValueError, TypeError, RuntimeError, OSError, KeyError, AttributeError):
                    pass
            if key == "06_":
                try:
                    compile_result = _load(folder, "06_compile")
                    first = compile_result.get("first_error_message")
                    if isinstance(first, str) and first:
                        label += "（" + user_message(first)[:150] + "）"
                except (ValueError, RuntimeError, OSError, AttributeError):
                    pass
            return label + "阶段未通过核验"
    # Surface the child's pre-import guard, without inferring from missing 05
    # alone that the queue is safe to replay.
    try:
        report = _load(folder, "online_sync_report")
        if report == _load(folder, "stdout") and report.get("ok") is False:
            reason = report["errors"][0]
            if isinstance(reason, str) and reason.startswith("写前"):
                return user_message(reason)[:160]
    except (ValueError, TypeError, RuntimeError, OSError, KeyError, IndexError, AttributeError):
        pass
    return "原厂结果缺失、矛盾或无法确认"


def _device(catalog, name, options=None):
    devices = catalog["devices"]
    targets = device_candidates(devices, name, options)
    _require(len(targets) == 1 and catalog["device_count"] == catalog["total_device_count"] == len(devices),
             "设备目录不完整")
    target, = targets
    rows = target["channels"]
    mapping = {c["tag_name"]: c for c in rows}
    _require(target["is_tag_device"] is True and len(mapping) == len(rows) == target["channel_count"],
             "目标设备或通道目录不完整")
    return mapping, [d for d in devices if d is not target]


def confirm_report(bridge, folder, dry_run, tags, *, key=None, catalogs=None, reuse=None):
    proof_key = key
    report = _load(folder, "online_sync_report")
    _require(report == _load(folder, "stdout") and report["ok"] is True and report["errors"] == []
             and report["dry_run"] is dry_run and report["driver"] == bridge.DRIVER
             and report["device"] == bridge.device and Path(report["project"]) == Path(bridge.project),
             "原厂同步报告与请求或命令输出不符")
    stages = report["stages"]
    seen, records, requests, scopes = set(), {}, set(), set()
    signature = _load(folder, "stu_commands") if proof_key and (folder / "stu_commands.json").exists() else {}
    reused = set(signature.get("reused", ()))
    if reuse or current_scan() and current_scan().fast and not dry_run:
        _require(signature.get("seal") and proof_key and catalogs is not None, "缺少本次原厂队列签名")

    def stage(key, op):
        row = _load(folder, key)
        summary = stages[key]
        seen.add(key)
        # F4 stages are inlined. Other steps have separate file links.
        if op == "compile":
            _require(row == summary, "原厂 F4 回执与汇总不符")
        else:
            _require(Path(summary["receipt"]) == folder / (key + ".json") and summary["ok"] is True
                     and all(summary.get(k) == row.get(k) for k in ("status", "operation_phase")),
                     f"原厂阶段 {key} 与汇总不符")
        bridge._identity(row, op)
        rid, sha = row.get("request_id"), row.get("queue_request_sha256")
        scopes.add(row.get("bridge_bootstrap_scope_sha256"))
        _require(all(bridge._session) and row.get("queue_automatic_retry") is False
                 and len(scopes) == 1 and all(isinstance(value, str) and re.fullmatch("[0-9a-fA-F]{64}", value)
                                             for value in (*bridge._session[3:], *scopes, sha))
                 and all(type(value) is int and value > 0 for value in bridge._session[:3])
                 and isinstance(rid, str) and rid.strip() and rid not in records and sha not in requests,
                 "原厂会话身份、请求 ID、摘要或重试状态不符")
        requests.add(sha)
        records[rid] = digest(row)
        trace = current_scan()
        if rid in reused:
            _require(key.startswith(("01_", "02_", "03_")), "原厂写入或回读请求不得复用")
            if trace:
                field = "caps_reuse_count" if op == "capabilities" else "catalog_reuse_count"
                trace.times[field] = trace.times.get(field, 0) + 1
        elif trace is not None:
            trace.native_dispatch(op, row)
            if key.startswith(("06b_", "08_", "09_")):
                field = "native_memory_ms" if key.startswith("06b_") else "native_after_ms"
                trace.times[field] = round(trace.times.get(field, 0) + row.get("queue_dispatch_elapsed_ms", 0), 3)
        if op in ("capabilities", "device-catalog", "data-catalog", "device-s7plus-plan"):
            _require(row["read_only"] is True and row.get("write_attempted", False) is False,
                     "原厂预检或目录不是只读操作")
        if op == "device-catalog":
            bridge._validate_device_catalog(row)
        return row

    def variables(prefix):
        result, ids, total = {}, set(), None
        while True:
            offset = len(result)
            page = stage(f"{prefix}_{offset:06}", "data-catalog")
            _require(type(page["offset"]) is type(page["data_count"]) is type(page["data_module_dirty"]) is int
                     and isinstance(page["records"], list) and page["offset"] == offset
                     and page["data_module_dirty"] == 0
                     and total in (None, page["data_count"]), "实时库存在未保存修改或分页不一致")
            total = page["data_count"]
            for row in page["records"]:
                name, ident = row["name"].casefold(), row["native_id"]
                _require(type(row["index"]) is type(row["native_type"]) is int
                         and row["index"] == len(result) and name and name not in result
                         and type(ident) is int and ident not in ids, "实时库名称、索引或 ID 不唯一")
                result[name] = row
                ids.add(ident)
            if page["next_offset"] is None:
                _require(len(result) == total, "实时库分页数量不符")
                return result, dict(page, offset=0, records=list(result.values()))
            _require(type(page["next_offset"]) is int and offset < len(result) < total
                     and page["next_offset"] == len(result), "实时库游标不符")

    stage("01_capabilities", "capabilities")
    before = stage("02_device_catalog_before", "device-catalog")
    _require(before["device_doc_dirty"] == 0, "设备文档有未保存修改")
    prior, peers = _device(before, bridge.device, bridge.binding.hmi_options)
    old, before_data = variables("03_data_catalog_before")
    plan_key = "04_device_s7plus_plan"
    plan = stage(plan_key, "device-s7plus-plan")
    summary = stages[plan_key]
    stages[plan_key] = plan
    cpu, cache = bridge.binding.plc_cpu, Path(bridge.cache)
    with cache.open("rb") as stream:
        cache_sha = hashlib.file_digest(stream, "sha256").hexdigest()
    alias = root_alias(plan["root_aliases"], cpu)
    _require(plan["device"] == bridge.device and plan["apply_available"] is True
             and plan["operation_phase"] == "complete" and plan["aglink_loaded"] is True
             and plan["cache_sha256"] == summary["cache_sha256"] == cache_sha
             and same_cpu(plan["live_project_key"], cpu) and same_cpu(summary["live_project_key"], cpu)
             and alias and all(t["tag"].casefold().startswith(alias.casefold() + ".") for t in tags)
             and plan["naming_conflicts"] == plan["unsupported_types"] == [],
             "工程键、CPU、缓存或原厂可写状态不符")
    approved = reuse or {}
    created = len({t["var_name"].casefold() for t in tags}) - len(approved)
    if approved:
        check_reuse(approved, before_data["records"],
                    {r["var_name"]: r["native_type"] for r in plan["channels"]}, before["devices"])
        _require({r["tag"]: r["var_name"] for r in plan["channels"]} ==
                 {t["tag"]: t["var_name"] for t in tags}, "原地复用的通道路径或变量名与请求不符")
    _require(plan["channels_before_count"] == len(prior) == plan["existing_channels_preserved"]
             and all(type(plan[k]) is int for k in ("planned_channels_added", "planned_variables_created",
                                                    "selected_count"))
             and plan["planned_variables_created"] == created
             and plan["planned_channels_added"] == plan["selected_count"] == len(tags) == len(plan["channels"])
             and creation_matches(plan["channels"], approved)
             and all(r["existing_channel"] is False and r["tag"] not in prior
                     and (r["var_name"].casefold() in old) == (r["var_name"] in approved)
                     for r in plan["channels"]), "原厂选点包含未确认的改绑或覆盖")
    if not dry_run:
        if reused or signature.get("freshness"):
            from .stu_fast_sync import confirm_clean
            checks = signature["freshness"]
            for op, row in zip(("device-catalog", "data-catalog"), checks, strict=True):
                bridge._identity(row, op)
                rid, sha = row["request_id"], row["queue_request_sha256"]
                _require(row["read_only"] is True and row.get("write_attempted", False) is False
                         and row["queue_automatic_retry"] is False
                         and row["bridge_bootstrap_scope_sha256"] in scopes and rid not in records
                         and sha not in requests and re.fullmatch("[0-9a-fA-F]{64}", sha),
                         "原厂写前状态回执有误")
                records[rid] = digest(row)
                requests.add(sha)
                trace = current_scan()
                if trace:
                    trace.native_dispatch(op, row)
                    trace.times["freshness_ms"] = round(trace.times.get("freshness_ms", 0)
                                                         + row.get("queue_dispatch_elapsed_ms", 0), 3)
            confirm_clean(before, len(old), *checks)
            records["#reused"] = digest(signature["reused"])
        key = "05_device_s7plus_import"
        applied = stage(key, "device-s7plus-import")
        stages[key] = applied
        _require(all(applied[k] == plan[k] for k in ("device", "channels", "root_aliases", "live_project_key",
                 "cache_sha256", "channels_before_count", "existing_channels_preserved"))
                 and type(applied["channels_added"]) is type(applied["variables_created"]) is int
                 and applied["variables_created"] == created
                 and applied["channels_added"] == len(tags)
                 and applied["channels_after_count"] == len(prior) + len(tags), "实际导入与预检不一致")
        baseline = stage("04c_compile_before", "compile") if "04c_compile_before" in stages else None
        if baseline is not None:
            _require(baseline.get("native_compile_executed") is True and (baseline.get("errors") or baseline.get("compile_valid") == 1),
                     "原厂 F4 的编译前基准无效")
        compile_result = stage("06_compile", "compile")
        bridge._check_compile(compile_result, baseline, stages.get("compile_delta"))
        _require(compile_result["native_compile_executed"] is True
                 and (compile_result["compile_result"] == 0 or baseline and compile_result["errors"])
                 and (compile_result["compile_valid"] == 1 or baseline and compile_result["errors"]),
                 "原厂 F4 未执行或结果无效")
        memory = stage("06b_device_catalog_before_save", "device-catalog")
        stages["07_project_save"] = stage("07_project_save", "project-save")
        # The installed S7Plus client sets save_data=False when it only links
        # existing objects. In that case the entire data catalog must be identical.
        bridge._check_save(stages["07_project_save"], data=created > 0)
        after = stage("08_device_catalog_after", "device-catalog")
        current, after_data = variables("09_data_catalog_after")
        _require(after["device_doc_dirty"] == 0 and len(current) == len(old) + created
                 and all(current.get(k) == value for k, value in old.items()), "保存后原有变量发生变化")
        for catalog in (memory, after):
            actual, other = _device(catalog, bridge.device, bridge.binding.hmi_options)
            _require(other == peers, "保存前后非目标设备或通道发生变化")
            _require(len(actual) == len(prior) + len(tags) and all(actual.get(k) == v for k, v in prior.items()),
                     "原有通道或新增通道数量发生变化")
            for row in plan["channels"]:
                ch = actual[row["tag"]]
                var = current[row["var_name"].casefold()]
                _require(ch["var_name"] == row["var_name"] == var["name"]
                         and ch["var_type"] == var["native_type"] == row["native_type"]
                         and ch["data_type"] == row["data_type"] and ch["rw_dir"] == row["rw_dir"],
                         "保存前后通道绑定、类型或方向不符")
        report["verified_variable_ids"] = {v["name"]: v["native_id"] for v in current.values()}
    _require(seen == {p.stem for p in folder.glob("[0-9]*.json")}
             == {k for k in stages if k[:1].isdigit()}, "回执出现未核验的额外阶段")
    if proof_key and catalogs is not None and signature:
        _require(reused <= records.keys() and hmac.compare_digest(signature["seal"], seal(proof_key, records)),
                 "原厂队列回执签名不符")
        catalogs[False] = before, before_data
        if not dry_run:
            catalogs[True] = after, after_data
    return report
