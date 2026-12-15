"""Validate native read receipts without clearing dirty flags or saving user work."""

REFRESH = "请重新点击“仅对比查看”刷新后再同步。"


def dirty_modules(device, data):
    dirty = []
    for row, key, module in ((device, "device_doc_dirty", "设备窗口"),
                             (data, "data_module_dirty", "实时数据库")):
        flag = row.get(key)
        if type(flag) is not int or flag not in (0, 1):
            raise RuntimeError(f"无法确认 McgsStu {module}的保存状态。{REFRESH}")
        if flag:
            dirty.append(module)
    return dirty


def require_saved(device, data):
    dirty = dirty_modules(device, data)
    if dirty:
        label = "和".join(dirty)
        raise RuntimeError(f"McgsStu {label}有未保存的新修改，请先在 McgsStu 按 Ctrl+S 保存工程，"
                           "再点击“仅对比查看”刷新后同步。")


def verify_data_catalog(data):
    if data.get("read_only") is not True or data.get("write_attempted", False) is not False:
        raise RuntimeError(f"未取得 McgsStu 实时数据库的只读快照。{REFRESH}")
    rows = data.get("records")
    if (type(data.get("offset")) is not int or data["offset"] != 0
            or "next_offset" not in data or data["next_offset"] is not None
            or type(data.get("data_count")) is not int or not isinstance(rows, list)
            or data["data_count"] != len(rows)):
        raise RuntimeError(f"McgsStu 实时数据库读取不完整，缺少变量或分页。{REFRESH}")
    names, ids = set(), set()
    for index, row in enumerate(rows):
        if (not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] != index
                or type(row.get("native_id")) is not int or row["native_id"] in ids
                or type(row.get("native_type")) is not int
                or not isinstance(row.get("name"), str) or not row["name"]
                or row["name"].casefold() in names):
            raise RuntimeError(f"McgsStu 实时数据库变量编号、名称或顺序有变化。{REFRESH}")
        names.add(row["name"].casefold())
        ids.add(row["native_id"])
