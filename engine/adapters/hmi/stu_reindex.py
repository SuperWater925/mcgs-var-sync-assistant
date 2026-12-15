"""Accept native Stu compaction only at the verified v2 save boundary."""
from dataclasses import replace


def _check(condition, detail):
    if not condition:
        raise ValueError(f"McgsStu 保存后{detail}，已停止后续操作，请核对独立备份，禁止重放。")


def verify_save(receipt):
    """The initial F4 cannot attest to the native save_data_module remap."""
    moved = receipt.get("ids_reindexed")
    _check(type(moved) is bool and receipt.get("channel_obj_ids_verified") is True,
           "未确认通道与实时库变量编号一致")
    if moved:
        errors = receipt.get("post_save_compile_errors")
        _check(receipt.get("post_save_compile_ran") is True
               and receipt.get("post_save_compile_verified") is True
               and type(errors) is int and errors == 0, "变量编号改变，但二次 F4 未通过")
    return moved


def remap_image(receipt, expected, records, actual, observed):
    """Prove a bijection independently of both old and new numeric IDs.

    A data-catalog is ordered by the native index. No field other than
    index and native_id may change during a save that compacts IDs.
    """
    moved = verify_save(receipt)
    channels, variables, peers = expected
    names = {v[0]: ident for ident, v in actual[1].items()}
    _check(len(names) == len(actual[1]) == len(variables)
           and set(names) == {v[0] for v in variables.values()}, "幸存变量集合不一致")
    mapping = {old: names[v[0]] for old, v in variables.items()}
    count = sum(old != new for old, new in mapping.items())
    reported = receipt.get("reindexed_variable_count", count)
    _check(type(reported) is int and reported == count and moved == bool(count),
           "实际重排数量与原厂回执不符")
    _check(not moved or list(actual[1]) == list(range(len(variables))), "重排后的编号不连续")
    _check(list(mapping.values()) == list(actual[1]), "未删除变量的顺序改变")
    values = {mapping[k]: v for k, v in variables.items()}
    fields = {mapping[k]: dict(r, native_id=mapping[k]) for k, r in records.items()}
    links = [(p, n, mapping[i], t, d) for p, n, i, t, d in channels]
    _check(actual == (links, values, peers) and observed == fields,
           "变量、通道路径、数据类型、方向或其他设备发生额外变化")
    return {k: v for k, v in mapping.items() if k != v}


def refresh_mappings(tracked, channels, moved):
    """Produce ledger upserts by exact channel identity, never by ID alone."""
    if not moved:
        return []
    live = {(ch.hmi_channel_path, ch.hmi_var_name, ch.mcgs_kind): ch.hmi_var_id for ch in channels}
    rows = []
    for tag in tracked:
        ident = moved.get(tag.hmi_var_id)
        if ident is not None and live.get((tag.hmi_channel_path, tag.hmi_var_name, tag.mcgs_kind)) == ident:
            rows.append(replace(tag, hmi_var_id=ident))
    return rows


def refresh_metadata(items, moved, variables):
    result = []
    for item in items:
        old = item.old_tag
        if old and old.hmi_var_id in moved:
            new = moved[old.hmi_var_id]
            _check(variables[new][:2] == (old.hmi_var_name, old.mcgs_kind),
                   "待改注释的变量与原绑定不一致")
            item = replace(item, old_tag=replace(old, hmi_var_id=new), hmi_var_id=new)
        result.append(item)
    return result
