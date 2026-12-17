"""Isolated entry point for the two Python CLI paths of mcgs-engineering."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
from pathlib import Path


def dispatcher(script) -> Path:
    """The hot client only needs a stable file identifying its script tree."""
    marker = Path(script)
    if marker.name == "run.ps1" and not os.path.lexists(marker):
        from engine.bridge_paths import portable_bundle
        if portable_bundle(marker.parent) is not None:
            marker = marker.with_name("turnkey-location.json")
    return marker.resolve(strict=True)


def direct_argv(script, *args) -> list[str]:
    """Use the same client parser and arguments, without starting PowerShell."""
    args = [str(arg) for arg in args]
    _target(args)
    return [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
            str(Path(script).resolve()), *args]


def _target(args):
    if args[:3] == ["native-engineering", "--family", "stu"]:
        return "stu_native_client", args[3:]
    if args[:2] == ["sync-plc-online", "sync"]:
        return "sync_plc_to_hmi_online", args[1:]
    if args[:2] == ["sync-plc-online", "call"] and args.count("--op") == 1:
        i = args.index("--op") + 1
        if i < len(args) and args[i] in {"device-catalog", "data-catalog", "project-save"}:
            return "sync_plc_to_hmi_online", args[1:]
    raise ValueError("不支持的 Stu 工程工具命令")


SESSION_KEYS = ("process_id", "thread_id", "creation_filetime", "engine_sha256",
                "engineering_delivery_scope_sha256")


def _bytes(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(_bytes(value)).hexdigest()


def file_sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def seal(key, records):
    """Bind the verified client's in-memory results to this invocation only."""
    return hmac.digest(key, _bytes(records), "sha256").hex()


def check_reuse(reuse, records, selected, devices=(), *, target=None, detaching=()):
    """Only pre-delete planning supplies a target and exact (id, path) detach set."""
    if not reuse:
        return
    from engine.core.reconciler import protected_name

    if not isinstance(reuse, dict) or not reuse.keys() <= selected.keys():
        raise RuntimeError("原地复用清单与选点不一致")
    from engine.adapters.hmi.stu_bindings import protected_ids
    protected = protected_ids(devices, records)
    names = {}
    pending = set(detaching)
    for name, triple in reuse.items():
        if (protected_name(name) or not name or not isinstance(triple, (list, tuple))
                or len(triple) != 3 or not all(type(n) is int for n in triple)):
            raise RuntimeError("原地复用目标受保护或缺少变量编号、索引、类型")
        ident, index, kind = triple
        if (not 0 <= ident < 0xffffffff or ident in protected or not 0 <= index < len(records) or kind not in (1, 2, 3)
                or type(selected[name]) is not int or selected[name] != kind or name.casefold() in names):
            raise RuntimeError(f"原地复用变量 {name} 编号、索引或类型不符")
        row = records[index]
        fields = (row.get("native_id"), row.get("index"), row.get("native_type"))
        if (row.get("is_system") or row.get("name") != name or fields != tuple(triple)
                or not all(type(n) is int for n in fields)):
            raise RuntimeError(f"原地复用变量 {name} 的名称、编号、索引或类型发生变化")
        names[name.casefold()] = ident
    ids = set(names.values())
    for device in devices:
        # Non-tag parent rows in the vendor's device catalog have no channel fields.
        if (device.get("is_tag_device") is False and "channels" not in device
                and device.get("channel_count", 0) == device.get("bound_channel_count", 0) == 0
                and device.get("channel_obj_ids", []) == []):
            continue
        channels = device.get("channels")
        count = device.get("channel_count")
        if (not isinstance(channels, list) or type(count) is not int or count != len(channels)
                or any(not isinstance(ch, dict) or not isinstance(ch.get("var_name"), str) for ch in channels)
                or "bound_channel_count" in device and (type(device["bound_channel_count"]) is not int
                    or device["bound_channel_count"] != sum(bool(ch["var_name"]) for ch in channels))):
            raise RuntimeError("待复用变量的设备目录不完整")
        objects = device.get("channel_obj_ids")
        if "channel_obj_ids" in device and (not isinstance(objects, list) or len(objects) != count):
            raise RuntimeError("待复用变量的设备通道对象编号不完整")
        for position, ch in enumerate(channels):
            ident = names.get(ch["var_name"].casefold())
            obj_id = objects[position] if objects is not None else ch.get("obj_id", 0)
            if type(obj_id) is not int or ch.get("obj_id", obj_id) != obj_id:
                raise RuntimeError("待复用变量的设备通道对象编号不符")
            if ident is None and not (obj_id and obj_id in ids):
                continue
            key = ident, ch.get("tag_name")
            if (device is not target or key not in pending or ch.get("ch_index") == -2
                    or obj_id not in (0, ident)):
                raise RuntimeError("待复用变量仍有设备通道绑定或绑定身份不符")
            pending.remove(key)
    if pending:
        raise RuntimeError("待复用变量的原通道未精确匹配")


def matches_project_rows(plan, cpu, *, require_owner=False):
    """A single legacy root is unambiguous. Multiple roots require per-leaf ownership."""
    from engine.adapters.hmi.stu_bindings import cpu_key, root_alias
    from engine.core.naming import native_root
    roots = plan.get("root_aliases")
    rows = plan.get("channels")
    if not isinstance(roots, dict) or not isinstance(rows, list) or not all(isinstance(k, str) for k in roots):
        return False
    key = cpu_key(roots, cpu)
    alias = root_alias(roots, cpu)
    if not key or not alias or plan.get("selected_project_keys", [key]) != [key]:
        return False
    legacy = not require_owner and len(roots) == 1 and "selected_project_keys" not in plan
    for row in rows:
        if not isinstance(row, dict):
            return False
        if not isinstance(row.get("tag"), str) or not native_root(row["tag"], owner=alias):
            return False
        if legacy and "project_key" not in row:
            continue
        if row.get("project_key") != key:
            return False
    return True


def publication_released(plan, *, required=False):
    """Every prepared plan must release both detached resources before reuse."""
    if "publish_cache_release_error" in plan or "publish_detached_release_error" in plan:
        return False
    if not required and "publish_disposition" not in plan and "publish_detached_released" not in plan:
        return True
    return plan.get("publish_disposition") == "prepared" and plan.get("publish_detached_released") is True


def _check_review_target(review, plan):
    path = review.get("device_options", {}).get("full_path")
    if plan.get("device") != review["device"] or path and plan.get("full_path") != path:
        raise RuntimeError("原厂回执设备父路径与审批不符，禁止保存或重放")
    if not matches_project_rows(plan, review["cpu"]):
        raise RuntimeError("原厂逐行 CPU 归属与审批不符，禁止保存或重放")


def _pre_write(review, receipts, project):
    """Gate the actual import, after the skill's own read-only checks."""
    from engine.adapters.hmi.stu_bindings import aliases_match, creation_matches, device_candidates, same_cpu
    caps, devices, *pages, plan = receipts
    if (not pages or caps["op"] != "capabilities" or devices["op"] != "device-catalog"
            or plan["op"] != "device-s7plus-plan" or any(p["op"] != "data-catalog" for p in pages)
            or any(row["ok"] is not True or row["read_only"] is not True
                   or row.get("write_attempted", False) is not False
                   or [row[k] for k in SESSION_KEYS] != review["session"] for row in receipts)):
        raise RuntimeError("写前会话或预检顺序与扫描结果不符")
    if not publication_released(plan):
        raise RuntimeError("预检发布资源未确认释放，禁止导入")
    rows = []
    for i, page in enumerate(pages):
        if (page["offset"] != len(rows) or page["data_module_dirty"] != 0
                or page["data_count"] != review["count"]):
            raise RuntimeError("写前实时库分页或保存状态发生变化")
        rows.extend(page["records"])
        if page["next_offset"] != (None if i == len(pages) - 1 else len(rows)):
            raise RuntimeError("写前实时库分页不完整")
    if (devices["device_doc_dirty"] != 0 or digest(devices["devices"]) != review["devices"]
            or len(rows) != review["count"] or digest(rows) != review["records"]):
        raise RuntimeError("写前设备或实时库与扫描前像不符，请重新扫描")
    _check_review_target(review, plan)
    reuse = review.get("reuse") or {}
    requested = review["selected"]
    check_reuse(reuse, rows, {v[0]: v[1] for v in requested.values()}, devices["devices"])
    names = {r["name"].casefold() for r in rows}
    if (len(names) != len(rows) or any((c["var_name"].casefold() in names) != (c["var_name"] in reuse)
                                      for c in plan["channels"])):
        raise RuntimeError("写前选点与原有变量重名或已复用的原变量缺失，禁止覆盖")
    if review.get("fast") is True or reuse:
        targets = device_candidates(devices["devices"], review["device"], review.get("device_options"))
        if (len(targets) != 1 or targets[0]["is_tag_device"] is not True
                or not (len(devices["devices"]) == devices["device_count"] == devices["total_device_count"])
                or plan.get("status") != "planned" or plan.get("operation_phase") != "complete"
                or plan.get("aglink_loaded") is not True or plan.get("native_result_may_be_partial") is not False
                or plan.get("write_attempted") is not False or plan.get("selected_existing_bindings_preserved") != 0
                or plan.get("naming_conflicts") != [] or plan.get("unsupported_types") != []):
            raise RuntimeError("写前原厂预检未通过，存在选点冲突、类型不支持或设备目录不完整")
        existing = {c["tag_name"].casefold() for c in targets[0]["channels"]}
        if (not (len(existing) == len(targets[0]["channels"]) == targets[0]["channel_count"]
                 == review["channel_count"]) or any(c["tag"].casefold() in existing for c in plan["channels"])):
            raise RuntimeError("写前选点与原有通道或绑定重叠，禁止覆盖")
    actual = {c["tag"]: [c["var_name"], c["native_type"], c["rw_dir"]] for c in plan["channels"]}
    if (plan["device"] != review["device"] or not same_cpu(plan["live_project_key"], review["cpu"])
            or review["aliases"] is not None and not aliases_match(plan["root_aliases"], review["aliases"], review["cpu"])
            or plan["apply_available"] is not True or plan["cache_sha256"] != review["cache_sha"]
            or not (plan["channels_before_count"] == review["channel_count"] == plan["existing_channels_preserved"])
            or not (len(requested) == len(plan["channels"]) == plan["selected_count"]
                    == plan["planned_channels_added"])
            or any(type(plan[k]) is not int for k in ("planned_channels_added", "planned_variables_created",
                                                      "selected_count"))
            or plan["planned_variables_created"] != len({v[0].casefold() for v in requested.values()}) - len(reuse)
            or not creation_matches(plan["channels"], reuse)
            or any(type(c["native_type"]) is not int or type(c["rw_dir"]) is not int
                   or c["existing_channel"] is not False
                   for c in plan["channels"]) or actual != requested):
        raise RuntimeError("写前设备、缓存、根别名、类型、方向或选点与审批不符")
    if (file_sha(review["connection"]) != review["connection_sha"]
            or file_sha(review["cache"]) != review["cache_sha"]
            or file_sha(project) != review["project_sha"]):
        raise RuntimeError("写前工程、连接或缓存摘要与审批不符")
    for pin in review.get("pins", []):
        path = Path(pin["path"])
        try:
            path.lstat()
        except FileNotFoundError:
            if pin["sha256"] is None:
                continue
        else:
            if (pin["sha256"] is not None and path.is_file() and not path.is_symlink()
                    and file_sha(path) == pin["sha256"]):
                continue
        raise RuntimeError("写前关联文件存在性或摘要与审批不符，请重新扫描")


def _sync(client, key):
    # The installed command retains its CLI parsing, queue checks, F4, save
    # and readback. Wrap only this isolated interpreter's bridge subclass.
    review_sha = os.environ.pop("PLCMCGSSYNC_STU_REVIEW", "")
    review = None
    if review_sha:
        review = json.loads(Path("review.json").read_bytes())
        if digest(review) != review_sha:
            raise RuntimeError("审批文件摘要不符")
    records, before, checks = {}, [], []

    class ReviewedBridge(client.OnlineStuBridge):
        def call(self, op, project, *args, **kwargs):
            if review and op in ("device-s7plus-plan", "device-s7plus-import"):
                options = dict(kwargs["options"], cpu=review["cpu"])
                path = review.get("device_options", {}).get("full_path")
                if path:
                    if (options.get("device") != "/".join(path)
                            or "full_path" in options and options["full_path"] != list(path)):
                        raise RuntimeError("提交设备完整路径与审批不符")
                    options["full_path"] = list(path)
                kwargs["options"] = options
            if review and op == "device-s7plus-import":
                if review.get("fast") is True:
                    from engine.adapters.hmi.stu_fast_sync import check_freshness
                    checks.extend(check_freshness(review, super().call, project, kwargs["timeout"]))
                    for row in checks:
                        if row["request_id"] in records:
                            raise RuntimeError("写前状态校验请求 ID 重复")
                        records[row["request_id"]] = digest(row)
                _pre_write(review, before, project)
                before.clear()
            if review and review.get("fast") is True:
                from engine.adapters.hmi.stu_fast_sync import dispatch
                receipt = dispatch(review, super().call, op, project, *args, **kwargs)
            else:
                receipt = super().call(op, project, *args, **kwargs)
            if receipt.get("ok") is True:
                if review and op == "device-s7plus-import":
                    _check_review_target(review, receipt)
                request = receipt["request_id"]
                if request in records:
                    raise RuntimeError("原厂队列请求 ID 重复")
                records[request] = digest(receipt)
                if review and receipt.get("read_only") is True and op != "compile":
                    before.append(receipt)
            return receipt

    original = client.OnlineStuBridge
    client.OnlineStuBridge = ReviewedBridge
    try:
        result = client.main()
    finally:
        # A hot client must never carry a previous review, key or request log
        # into the next command (including after argparse/SystemExit).
        client.OnlineStuBridge = original
    if result == 0:
        reused = (review or {}).get("_reused_ids", [])
        if checks:
            records["#reused"] = digest(reused)
        proof = {"seal": seal(key, records), "reused": reused}
        if checks:
            proof["freshness"] = checks
        Path("stu_commands.json").write_bytes(_bytes(proof))
    return result


def _main(script, *args):
    import importlib
    name, tail = _target(list(args))
    scripts = dispatcher(script).parent / "scripts"
    target = scripts / (name + ".py")
    if not target.is_file():
        raise FileNotFoundError(target)
    # -I excludes both the caller's cwd and the trusted client sibling modules.
    sys.path.insert(0, str(scripts))
    sys.argv = [str(target), *tail]
    client = importlib.import_module(name)
    if name == "sync_plc_to_hmi_online":
        key = os.environ.pop("PLCMCGSSYNC_STU_KEY", "")
        if key:
            return _sync(client, bytes.fromhex(key))
    return client.main()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from engine.bridge_paths import portable_bundle
    portable_bundle(Path(sys.argv[1]).parent)
    raise SystemExit(_main(*sys.argv[1:]))
