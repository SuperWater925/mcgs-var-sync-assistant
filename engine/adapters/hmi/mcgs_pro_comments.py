"""Pro ObjData notes and the corresponding native data-edit field."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from pathlib import Path

from engine.core.comments import checked_comment, normalize_comment
from engine.core.reconciler import protected_name


def require(ok, message):
    if not ok:
        raise ValueError(message)


def comment(value):
    # NativeDataEngineering.Text and NativeDataLogicalCatalog.DataRecord
    # both operate on the number of UTF-16 code units.
    text = normalize_comment(value)
    try:
        text.encode("utf-16le")
    except UnicodeEncodeError:
        raise ValueError("Pro 注释不是有效的 UTF-16 文本") from None
    return checked_comment(text, max_units=4096)


def validate_item(item):
    old, new = item.old_tag, item.new_tag
    require(old and new and old.canonical_key == new.canonical_key == item.canonical_key
            and old.hmi_var_name == item.hmi_var_name and not protected_name(item.hmi_var_name)
            and old.hmi_channel_path
            and old.mcgs_kind == new.mcgs_kind and new.mcgs_kind in (1, 2, 3)
            and old.canonical_type == new.canonical_type and old.access == new.access
            and type(old.hmi_var_id) is int and old.hmi_var_id == item.hmi_var_id
            and 0 <= item.hmi_var_id < 0xffffffff and comment(item.new_comment) == comment(new.comment)
            and normalize_comment(item.old_comment) != comment(new.comment),
            "Pro 注释变更缺少原通道、变量或准确的注释前像")


def check_channel(row, ch):
    require(ch and ch["hmi_channel_path"] == row["path"] and ch["hmi_var_name"] == row["alias"]
            and ch["hmi_var_id"] == row["id"] and ch["mcgs_kind"] == row["kind"]
            and ch["symbolic_path"] == row["symbol"]
            and isinstance(ch.get("comment"), str)
            and normalize_comment(ch["comment"]) == row["before"], "Pro 变量注释、通道或 ID 前像发生变化")


def read_variables(native, raw, objects):
    fmt = native.pro_format()
    plain = native.unwrapped(raw)
    rows = fmt.variables(plain)
    require(fmt.pack_variables(rows) == plain and len(rows) == len(objects)
            and all((r["id"], r["name"], r["kind"]) == (obj.id, obj.name.value, obj.kind)
                    for r, obj in zip(rows, objects)), "Pro 实时库注释前像无法与 ObjData ID、类型和名称逐行对齐")
    return [dict(name=r["name"], native_id=r["id"], native_type=r["kind"], comment=r["note"]) for r in rows]


def set_notes(native, codec, raw, edits):
    """Change only the selected CString notes. Pro headers and all other bytes must round-trip."""
    fmt = native.pro_format()
    plain = native.unwrapped(raw)
    rows = fmt.variables(plain)
    originals = {r["id"]: r for r in rows}
    require(len(originals) == len(rows) and fmt.pack_variables(rows) == plain, "Pro ObjData ID 重复或回环不符")
    expected = {}
    for entry in edits:
        ident = entry["id"]
        row = originals.get(ident)
        require(row and ident not in expected and row["name"] == entry["alias"]
                and row["kind"] == entry["kind"] and not protected_name(row["name"])
                and normalize_comment(row["note"]) == entry["before"], "Pro 注释目标或原值不符")
        row["note"] = expected[ident] = comment(entry["comment"])
    changed = fmt.pack_variables(rows)
    output = native.wrapped_like(raw, changed)
    codec.checked_objdata(output, project_family="Pro")
    actual = fmt.variables(native.unwrapped(output))
    require(len(actual) == len(rows) and [r["id"] for r in actual] == list(originals),
            "Pro 注释修改改变了对象顺序或 ID")
    for row in actual:
        old = originals[row["id"]]
        require(row["note"] == old["note"], "Pro 注释独立解码结果不一致")
        # Restore the exact CString representation, including legacy ANSI,
        # then re-encode all unmodified parts from the independently decoded image.
        if row["id"] in expected:
            source = old["_text_source"]["note"]
            row["note"], row["_text_source"]["note"] = source[0], source
    require(fmt.pack_variables(actual) == plain and native.wrapped_like(raw, plain) == raw,
            "Pro 注释逆向校验失败，禁止修改其他对象字段")
    return output


def online_actions(before, edits, preview):
    """Pin the live data-catalog and S7Plus binding. IDs for ADD only exist after import."""
    actions = []
    require(getattr(before, "status_complete", True), "Pro 通讯状态槽目录不完整")
    variables = dict(before.variables)
    targets = set()
    for row in edits:
        key, path = row["alias"].casefold(), row["path"]
        require(key not in targets and not protected_name(row["alias"]), "Pro 注释目标重复或受保护")
        targets.add(key)
        text = comment(row["comment"])
        if preview and row["id"] is None:
            require(text and key not in variables and path not in before.channels, "Pro 新增注释前像不符")
            continue
        prior = variables[key]
        if preview and path not in before.channels:
            # Import may bind a new channel to a pre-existing object. Its
            # channel identity is checked again after the import and before edit.
            require(not prior.get("is_system") and prior["native_id"] == row["id"]
                    and prior["native_type"] == row["kind"] and prior["name"] == row["alias"]
                    and prior.get("comment") == row["before"], "Pro 复用变量预检前像不符")
            continue
        ch = before.channels[path]
        require(not prior.get("is_system") and prior["native_id"] == row["id"] == ch["var_id"] and type(row["id"]) is int
                and prior["name"] == row["alias"] == ch["var_name"]
                and prior["native_type"] == row["kind"] == ch["var_type"] and row["kind"] in (1, 2, 3)
                and isinstance(prior.get("comment"), str) and prior["comment"] == row["before"],
                "Pro 在线注释目标 ID、通道、类型或原文不符")
        variables[key] = dict(prior, comment=text)
        actions.append(dict(action_id=f"note_{len(actions):06d}", kind="data-edit",
                            target=dict(module_id=2, native_id=row["id"], name=row["alias"]),
                            after=dict(fields=dict(comment=text))))
    return actions, replace(before, variables=variables)


def verify_edits(response, actions, expected, bridge):
    require(response["ok"] is True and response["execution_mode"] == "direct"
            and response["op"] == "engineering-edit-batch"
            and response["native_result_may_be_partial"] is False
            and response["requested_action_count"] == response["completed_action_count"] == len(actions)
            and len(response["direct_action_results"]) == len(actions), "Pro 在线注释操作回执不完整")
    for action, row in zip(actions, response["direct_action_results"], strict=True):
        summary, result = row["direct_summary"], row["result"]
        detail, = result["actions"]
        applied = detail["apply"]
        record = applied["after_record"]
        var = expected.variables[action["target"]["name"].casefold()]
        require(row["action_id"] == action["action_id"] and summary["root"] == bridge.root
                and Path(summary["project_path"]).resolve() == bridge.project
                and summary["disk_sha256"] == bridge.expected_sha and result["ok"] is True
                and result["explicit_child_flushes_requested"] is False and result["root_save_requested"] is False
                and "root_save" not in result and detail["unit"] == applied["kind"] == "data-edit"
                and applied["ok"] is True and applied["module_id"] == 2
                and all(record[key] == var[key] for key in ("native_id", "name", "native_type", "comment")),
                "Pro data-edit 注释内存回执不符")


def run_online(bridge, request, report):
    """Use only installed Pro direct operations, with independent memory and saved catalogs."""
    from pro_s7plus_persistence import save_project, check_project
    from sync_plc_to_hmi_pro_s7plus import catalog, check_saved, configuration_hash

    dry = request["dry_run"]
    stages = report["stages"]
    require(bridge.identity == request["editor"] and bridge.expected_sha == request["expected_sha"]
            and "data-edit" in stages["capabilities"]["compiled_kinds"], "Pro 引擎、工程发生变化或未提供 data-edit")
    device, identity = request["device"], request["identity"]
    before = catalog(bridge, "baseline", device, identity, ready=True)
    actions, expected = online_actions(before, request["edits"], dry)
    report.update(target=before.target, comment_plan=request["edits"], dry_run=dry, committed=False,
                  project_sha256_after=bridge.expected_sha)
    if dry:
        return report
    require(actions and len(actions) == len(request["edits"]), "Pro 注释执行范围不符")
    # The direct engine obtains each full native preimage just before execution.
    # Supplying one shared 'before' would go stale after the first in-memory edit.
    def root85(phase, checks):
        raw = bridge.execute(phase, checks)
        report["original_root85"] = raw["direct_action_results"][0]["result"]["actions"][0]["apply"]
        return raw

    try:
        response = bridge.execute("comments", actions)
        verify_edits(response, actions, expected, bridge)
        memory = catalog(bridge, "memory", device, identity)
        stages["memory"] = expected.check(memory, {})
        populated = {**memory.target, "configuration_sha256": configuration_hash(memory)}
        stages["save"] = save_project(bridge.execute, bridge.project, populated=populated)
        bridge.expected_sha = stages["save"]["project_sha256"]
        stages["root85"] = check_project(root85, bridge.project, bridge.expected_sha)
        bridge.expected_sha = stages["root85"]["project_sha256"]
        saved = catalog(bridge, "saved", device, identity)
        stages["saved"] = check_saved(memory, saved, stages["save"])
    except Exception as exc:
        import hashlib
        state = "已回读修改" if "memory" in stages else "修改结果未确认"
        try:
            with bridge.project.open("rb") as stream:
                current = hashlib.file_digest(stream, "sha256").hexdigest()
            disk = "与前像相同" if current == request["expected_sha"] else "已变化"
        except OSError:
            disk = "无法读取"
        saved_state = "已核验" if "save" in stages else "未确认"
        raise RuntimeError(f"Pro 注释内存{state}，磁盘{disk}，保存{saved_state}。请核对原请求，禁止重放。{exc}") from exc
    report.update(committed=True, project_sha256_after=bridge.expected_sha)
    return report
