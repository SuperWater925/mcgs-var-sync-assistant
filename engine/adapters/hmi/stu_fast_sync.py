"""One-shot reuse of verified read receipts inside the isolated Stu CLI.

Only capabilities can survive a command. 02/03 are the original queue responses
from this very scan. 04 onwards always hit the native queue. With save=false
the native importer does not check dirty bits, so read both again before 05.
"""
from collections import OrderedDict
from copy import deepcopy
import re

from .stu_python import SESSION_KEYS
from .stu_catalog_guard import require_saved

# Access is serialized in the isolated CLI worker, never across editors.
_caps = OrderedDict()


def _checked(bridge, row, op, project, session):
    row = bridge._verify_receipt(row, op, project.resolve(strict=True))
    if (row.get("ok") is not True or row.get("read_only") is not True
            or row.get("write_attempted", False) is not False
            or row.get("queue_automatic_retry") is not False
            or row.get("native_result_may_be_partial", False) is not False
            or row.get("native_outcome_unknown", False) is not False
            or [row.get(k) for k in SESSION_KEYS] != session
            or not isinstance(row.get("request_id"), str) or not row["request_id"].strip()
            or not re.fullmatch("[0-9a-fA-F]{64}", row.get("queue_request_sha256", ""))):
        raise RuntimeError("写前会话、只读回执身份或请求摘要不符")
    return row


def confirm_clean(before, count, device, data):
    # Without include_channels, Stu reports zero channel counts even for
    # populated devices. Compare the identity and actual dirty bits instead.
    def devices(rows):
        fields = ("name", "parent_name", "model", "depth", "native_class", "is_tag_device",
                  "ui_path", "modified", "helper_modified", "data_modified")
        return [tuple(d.get(k) for k in fields) for d in rows]

    require_saved(device, data)
    if (not (device["device_count"] == device["total_device_count"]
                    == len(device["devices"]) == len(before["devices"]))
            or devices(device["devices"]) != devices(before["devices"])
            or data["data_count"] != count or data["offset"] != count
            or data["records"] != [] or data["next_offset"] is not None):
        raise RuntimeError("写前检测到 McgsStu 设备或实时数据库有新修改，请点击“仅对比查看”刷新后再同步。")


def check_freshness(review, submit, project, timeout):
    if not review.get("_plan_started"):
        raise RuntimeError("写前缺少实时计划")
    checks = []
    for op, options in (("device-catalog", {"include_channels": False}),
                        ("data-catalog", {"offset": review["count"], "limit": 1})):
        result = submit(op, project, options=options, timeout=timeout, attest_engine=True)
        checks.append(_checked(submit.__self__, result, op, project, review["session"]))
    confirm_clean(review["before"][0], review["count"], *checks)
    return checks


def dispatch(review, submit, op, project, *args, **kwargs):
    # Reject changes in the installed command's call contract before mutation.
    if review.get("_plan_started"):
        return submit(op, project, *args, **kwargs)
    if args or kwargs.get("attest_engine") is not True or kwargs.get("request_id"):
        raise RuntimeError("写前原厂请求参数已变化")
    options = kwargs.get("options")
    bridge = submit.__self__
    step = review.get("_step", 0)
    before = review["before"]
    session = review["session"]
    fresh = False
    if step == 0:
        if op != "capabilities" or options is not None or len(before) < 2:
            raise RuntimeError("写前缺少已核验的目录前像")
        key = (*session, bridge.bootstrap_sha, str(project), review["connection_sha"])
        row = _caps.get(key)
        if row is None:
            row = submit(op, project, **kwargs)
            fresh = True
        row = _checked(bridge, deepcopy(row), op, project, session)
        _caps[key] = deepcopy(row)
        _caps.move_to_end(key)
        if len(_caps) > 8:
            _caps.popitem(last=False)
    elif step <= len(before):
        row = before[step - 1]
        expected = ("device-catalog", {"include_channels": True}) if step == 1 else (
            "data-catalog", {"offset": row["offset"], "limit": 2048})
        if (op, options) != expected:
            raise RuntimeError("写前目录类型、分页或选项不符")
        row = _checked(bridge, row, op, project, session)
    else:
        if op != "device-s7plus-plan":
            raise RuntimeError("写前缺少完整的 S7Plus 原厂计划")
        review["_plan_started"] = True
        return submit(op, project, **kwargs)
    review["_step"] = step + 1
    if not fresh:
        review.setdefault("_reused_ids", []).append(row["request_id"])
    return row
