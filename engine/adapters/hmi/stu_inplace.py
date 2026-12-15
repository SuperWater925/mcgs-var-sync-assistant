"""Native proofs for replacing a Stu channel without removing its ObjData row."""
from __future__ import annotations

import re
from unicodedata import category

from engine.core.reconciler import protected_name
from .stu_delete_proof import _FALSE, _TRUE, _index, _label, _require, _scalar, _targets


def valid_name(name):
    """Mirror StuReferencedRename.VariableRenameName, a .NET UTF-16 regex.

    A supplementary letter is a pair of surrogates to that regex, so Python's
    Unicode-aware isidentifier() would be too permissive here.
    """
    if not isinstance(name, str) or not 1 <= len(name) <= 64:
        return False
    for i, char in enumerate(name):
        group = category(char)
        if ord(char) > 0xffff or not (char == "_" or group.startswith("L")
                                     or i and (group.startswith("M") or group == "Nd")):
            return False
    return True


def _envelope(receipt, op):
    # StuBridge._call has already tied the ID to this request and checked the
    # process, engine, scope and project. Require a traceable queue receipt too.
    _require(isinstance(receipt, dict) and receipt.get("ok") is True and receipt.get("op") == op
             and _label(receipt.get("request_id")) and isinstance(receipt.get("queue_request_sha256"), str)
             and re.fullmatch("[0-9a-fA-F]{64}", receipt["queue_request_sha256"])
             and all(receipt.get(k, False) is False for k in (
                 "automatic_retry", "project_closed", "project_reopened",
                 "native_result_may_be_partial", "native_outcome_unknown")),
             f"Stu {op} 缺少原请求或会话核验证据，禁止重放")


def validate_detach(response, device, channels, indices, before):
    """Verify the exact old channel set. Channel-only receipts omit scalar counts."""
    _require(isinstance(indices, dict) and before is not None, "缺少原生设备目录或通道索引")
    variables = [dict(name=name, native_id=ident) for _, name, ident, _, _ in channels]
    _, _, paths, positions = _targets(variables, channels, device, before, indices)
    r = response
    _envelope(r, "device-channel-delete")
    _require(r.get("status") == "deleted_unsaved" and r.get("operation_phase") == "complete"
             and all(r.get(k) is True for k in _TRUE)
             and all(r.get(k) is False for k in _FALSE)
             and r.get("project_saved", False) is False
             and r.get("device_module_dirty") is True and r.get("data_module_dirty") is False
             and r.get("root_module_dirty") is True and r.get("removed_variables") == []
             and r.get("registered_incoming_edges") == [] and r.get("external_references") == []
             and r.get("dangling_bindings") == [] and not r.get("remaining_edges_detail")
             and type(r.get("remaining_device_edges")) is int and not r["remaining_device_edges"],
             "Stu 未确认只移除设备通道且保留全部实时库变量，禁止重放")
    removed = r.get("removed_channels")
    _require(isinstance(removed, list) and len(removed) == len(paths), "Stu 解绑通道数量不符，禁止重放")
    for row in removed:
        _require(isinstance(row, dict) and row.get("device") == device and _label(row.get("tag_name"))
                 and _index(row.get("ch_index")) and _index(row.get("vector_index")),
                 "Stu 解绑通道的设备或索引缺失，禁止重放")
        path = row["tag_name"]
        _require(path in paths and paths.pop(path)[1] == row.get("var_name")
                 and positions[path] == row["vector_index"] and indices[path] == row["ch_index"],
                 "Stu 解绑的路径、变量名或原始通道位置不符，禁止重放")


def _record(row, name, ident, index, kind):
    _require(isinstance(row, dict) and row.get("name") == name
             and all(type(row.get(k)) is int and row[k] == value
                     for k, value in (("index", index), ("native_id", ident), ("native_type", kind)))
             and all(isinstance(row.get(k), str) and "\0" not in row[k]
                     for k in ("comment", "unit", "initial_text")),
             f"变量 {name} 的原始行号、ID、类型或内容核验失败，禁止重放")
    return row


def _empty(state, path):
    return (isinstance(state, dict) and type(state.get("status")) is int
            and state == dict(target_linker=path, first_reference_linker="", status=0))


def rename_one(bridge, *, old_name, new_name, native_id, index, kind):
    """Rename an already detached row. The native operation itself saves to disk.

    The batch owns the next disk pin, F4 and independent full readback. Never
    pin the previous file hash after issuing this self-saving operation.
    """
    _require(_label(old_name) and not protected_name(old_name)
             and valid_name(new_name) and not protected_name(new_name)
             and old_name.casefold() != new_name.casefold() and _scalar(kind)
             and _index(native_id) and native_id <= 0x7fffffff and _index(index) and index <= 0x7fffffff,
             "Stu 原地改名要求合法且不同的变量名、原始行号、ID 和标量类型")
    sha = bridge.expected
    bridge.pin(sha)
    proof = bridge.references(var_id=native_id, name=old_name, native_type=kind)
    _envelope(proof, "data-reference-inspect")
    original = _record(proof.get("record"), old_name, native_id, index, kind)
    state = proof.get("before_reference")
    path = state.get("target_linker") if isinstance(state, dict) else None
    edges = proof.get("registered_incoming_edges")
    _require(proof.get("read_only") is True and proof.get("write_attempted", False) is False
             and isinstance(edges, list)
             and _label(path) and (path == old_name or path.endswith("." + old_name)),
             f"未核实变量 {old_name} 的原生引用路径，已中止原地改名")
    if not _empty(state, path) or edges != []:
        sources = [str(e["source"]) for e in edges or () if isinstance(e, dict) and e.get("source")]
        where = "、".join(dict.fromkeys(sources)) or state.get("first_reference_linker") or "引用信息不完整"
        raise ValueError(f"变量 {old_name} 的引用尚未清除（{where}），请先核对画面、策略或设备绑定。工程保持打开")
    spec = dict(name=old_name, native_id=native_id, native_type=kind, after=new_name,
                expected_reference=state)
    bridge.pin(sha)
    try:
        r = bridge._call("data-rename-referenced", spec=spec)
        _envelope(r, "data-rename-referenced")
        replacement = path[:-len(old_name)] + new_name
        row = _record(r.get("record"), new_name, native_id, index, kind)
        _require(row == dict(original, name=new_name) and r.get("request_id") != proof["request_id"]
                 and r.get("status") == "applied_and_saved" and r.get("operation_phase") == "complete"
                 and r.get("old_name") == old_name and r.get("new_name") == new_name
                 and _empty(r.get("before_reference"), path) and _empty(r.get("old_reference_after"), path)
                 and _empty(r.get("after_reference"), replacement)
                 and r.get("registered_incoming_edges") == [] and r.get("strategy_consumer") is None
                 and type(r.get("completed_count")) is int and r["completed_count"] == 1
                 and type(r.get("native_root_save_return")) is int and r["native_root_save_return"] == 1
                 and all(r.get(k) is False for k in ("read_only", "automatic_retry", "native_result_may_be_partial"))
                 and all(r.get(k) is True for k in (
                     "write_attempted", "complete_registered_graph_preserved", "data_module_saved",
                     "project_saved", "root_save_verified", "native_data_module_save_return",
                     "unselected_native_records_verified", "original_active_view_preserved")),
                 f"变量 {old_name} 原地改名后的原始行、引用或保存状态不符，禁止重放")
        return r
    except Exception:
        bridge._uncertain = True
        raise
