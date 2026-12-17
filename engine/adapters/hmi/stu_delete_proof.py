"""Verify the exact Stu data-delete-batch mutation before F4 or project-save.

The caller verifies the session, project and request ID. A native delete has no
in-memory rollback, so an incomplete or contradictory receipt must stop here.
"""
from __future__ import annotations

import re

from engine.core.reconciler import protected_name


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _label(value):
    return isinstance(value, str) and value.strip() and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", value)


def _index(value):
    return type(value) is int and 0 <= value < 0xffffffff


def _scalar(value):
    return type(value) is int and value in (1, 2, 3)


def under_reference_path(linker, roots):
    """Stu IncomingEdges includes descendants delimited by a dot.

    Roots are case-folded names of variables with proven device bindings.
    A partial variable-name prefix or an empty member is never evidence.
    """
    if not _label(linker):
        return False
    path = linker.casefold()
    if path in roots:
        return True
    # Probe only path boundaries; never scan a whole variable batch per edge.
    while "." in path:
        path, _, member = path.rpartition(".")
        if not member.strip():
            return False
        if path in roots:
            return True
    return False


def device_edge(source, device):
    """Match complete linker segments, allowing localized prefixes and nested parents."""
    if not _label(source) or not _label(device):
        return False
    path = source.casefold().split(".")
    target = device.casefold().replace("/", ".").split(".")
    return (len(path) > len(target) and path[-len(target):] == target and all(path)
            and not any(s in {"用户窗口", "画面", "运行策略", "策略", "userwindow", "screen", "strategy"}
                        for s in path[:-len(target)]))


def _targets(variables, channels, device, inventory, channel_indices, *, retained=(), vectors=None):
    _require(_label(device) and variables, "缺少 Stu 设备或待删除变量")
    names, kinds, by_id = set(), {}, {}
    for entry in variables:
        _require(isinstance(entry, dict) and set(entry) == {"name", "native_id"},
                 "在线删除须指定原生变量名与 ID")
        name, ident = entry["name"], entry["native_id"]
        _require(_label(name) and not protected_name(name) and _index(ident), "系统变量、通讯状态或无效 ID 禁止删除")
        _require(name.casefold() not in names and ident not in by_id, "重复的待删除变量或 ID")
        names.add(name.casefold())
        by_id[ident] = name
        if inventory is not None:
            row = inventory[1].get(ident)
            _require(row and row[0] == name and _scalar(row[1]), "待删除变量的名称、ID 或标量类型不符")
            kinds[ident] = row[1]

    paths, folded, positions = {}, set(), {}
    for row in channels:
        path, name, ident, kind, direction = row
        _require(_label(path) and path.casefold() not in folded, "受保护或重复的设备通道禁止删除")
        _require(_index(ident) and by_id.get(ident) == name and _scalar(kind)
                 and kinds.setdefault(ident, kind) == kind and type(direction) is int and direction in (0, 1, 2),
                 "待删除通道与实时库变量绑定不符")
        if channel_indices is not None:
            _require(_index(channel_indices.get(path)), "待删除通道属于通讯状态槽或缺少原生索引")
        paths[path] = row
        folded.add(path.casefold())

    if inventory is not None:
        for pos, row in enumerate(inventory[0]):
            path, name, ident, *_ = row
            if ident in retained and path not in paths:
                continue
            if ident in by_id or name.casefold() in names:
                _require(path not in positions and paths.get(path) == row, "待删除通道清单与设备前像不符")
                positions[path] = pos if vectors is None else vectors.get(path)
                _require(_index(positions[path]), "待操作通道缺少真实向量位置")
        _require(positions.keys() == paths.keys(), "待删除通道与设备前像不符")
        deleting = {name.casefold() for ident, name in by_id.items() if ident not in retained}
        for peer, _, rows in inventory[2]:
            for row in rows or ():
                _require((row.get("var_name") or "").casefold() not in deleting,
                         f"变量仍被其他设备 {peer} 的通道绑定，禁止在线删除")
    return by_id, kinds, paths, positions


def validate_targets(variables, channels, device, *, inventory=None, channel_indices=None, retained=()):
    """Reject stale, protected and incomplete targets before sending any mutation."""
    _targets(variables, channels, device, inventory, channel_indices, retained=retained)


_TRUE = ("ok", "write_attempted", "native_action_executed", "survivor_ids_verified",
         "survivor_channel_identity_verified")
_FALSE = ("read_only", "automatic_retry", "native_result_may_be_partial", "saved",
          "project_closed", "project_reopened")


def validate_delete(receipt, variables, channels, device, *, inventory=None, channel_indices=None, vectors=None):
    """Require the precise preselected removals; order does not matter to the native driver."""
    by_id, kinds, paths, positions = _targets(variables, channels, device, inventory, channel_indices, vectors=vectors)
    r = receipt
    _require(isinstance(r, dict) and r.get("op") == "data-delete-batch"
             and r.get("status") == "deleted_unsaved" and r.get("operation_phase") == "complete"
             and _label(r.get("request_id")) and isinstance(r.get("queue_request_sha256"), str)
             and re.fullmatch("[0-9a-fA-F]{64}", r["queue_request_sha256"])
             and all(r.get(field) is True for field in _TRUE)
             and all(r.get(field) is False for field in _FALSE)
             and r.get("native_outcome_unknown", False) is False
             and r.get("project_saved", False) is False,
             "Stu 在线删除未证实原请求、内存删除或幸存对象完整性，禁止重放")
    _require(type(r.get("remaining_device_edges")) is int and r["remaining_device_edges"] == 0
             and r.get("dangling_bindings") == [] and r.get("external_references") == []
             and not r.get("remaining_edges_detail"),
             "Stu 在线删除未证实零外部引用、零设备残留引用与零悬空绑定，禁止重放")
    # These are pre-delete edges. Only links from this device to one of
    # the confirmed bindings are compatible with force_referenced=False.
    incoming = r.get("registered_incoming_edges")
    _require(isinstance(incoming, list), "Stu 在线删除未返回原生引用清单，禁止重放")
    bound = {c[1].casefold() for c in channels}
    for edge in incoming:
        target = edge.get("target") if isinstance(edge, dict) else None
        _require(_label(target) and device_edge(edge.get("source"), device)
                 and any(under_reference_path(suffix, bound) for suffix in
                         (target, target.partition(".")[2], target.split(".", 2)[-1])),
                 "Stu 在线删除回执发现未授权的引用来源，禁止重放")
    before, view, after = (r.get(k) for k in
                           ("data_vector_count_before", "data_view_vector_count_before", "total_data_count_after"))
    _require(_index(before) and _index(view) and _index(after) and len(by_id) <= view <= before
             and (inventory is None or before == len(inventory[1])) and before - after == len(by_id),
             "Stu 在线删除前后实时库数量不符，禁止重放")

    removed = r.get("removed_variables")
    _require(isinstance(removed, list) and len(removed) == len(by_id), "Stu 实际删除变量数量不符，禁止重放")
    for row in removed:
        _require(isinstance(row, dict) and _index(row.get("native_id")) and _scalar(row.get("native_type")),
                 "Stu 实际删除变量回执无效，禁止重放")
        ident = row["native_id"]
        _require(ident in by_id and by_id.pop(ident) == row.get("name")
                 and kinds.get(ident, row["native_type"]) == row["native_type"],
                 "Stu 实际删除的变量名称、ID 或类型与请求不符，禁止重放")

    removed = r.get("removed_channels")
    _require(isinstance(removed, list) and len(removed) == len(paths), "Stu 实际删除通道数量不符，禁止重放")
    seen = set()
    for row in removed:
        _require(isinstance(row, dict) and row.get("device") == device and _label(row.get("tag_name"))
                 and _index(row.get("vector_index")) and _index(row.get("ch_index")),
                 "Stu 实际删除通道设备、路径或原生索引无效，禁止重放")
        path, pos = row["tag_name"], row["vector_index"]
        _require(path in paths and paths.pop(path)[1] == row.get("var_name")
                 and pos not in seen and (inventory is None or positions[path] == pos)
                 and (channel_indices is None or row["ch_index"] == channel_indices[path]),
                 "Stu 实际删除的通道、索引或绑定与请求不符，禁止重放")
        seen.add(pos)
