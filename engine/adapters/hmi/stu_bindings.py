"""Resolve Stu archive slots without changing the bytes used for inverse proofs."""
from contextlib import contextmanager
from dataclasses import replace
import sys


def same_cpu(actual, requested):
    """A qualified station/CPU selector can resolve to the native CPU name."""
    if not isinstance(actual, str) or not isinstance(requested, str) or not actual or not requested:
        return False
    left, right = actual.casefold(), requested.casefold()
    return left == right or ("/" not in left or "/" not in right) and left.rsplit("/", 1)[-1] == right.rsplit("/", 1)[-1]


def cpu_key(keys, cpu):
    if not isinstance(cpu, str) or not cpu:
        return None
    matches = [key for key in keys if same_cpu(key, cpu)]
    exact = [key for key in matches if key.casefold() == cpu.casefold()]
    return exact[0] if len(exact) == 1 else matches[0] if len(matches) == 1 else None


def root_alias(aliases, cpu):
    if not isinstance(aliases, dict):
        return None
    alias = aliases.get(cpu_key(aliases, cpu))
    if isinstance(alias, str) and sum(isinstance(v, str) and v.casefold() == alias.casefold()
                                     for v in aliases.values()) > 1:
        return None
    return alias if isinstance(alias, str) and alias.strip() and "\0" not in alias else None


def aliases_match(actual, expected, cpu):
    alias = root_alias(actual, cpu)
    return bool(alias and alias == root_alias(expected, cpu))


def device_selector(name, options):
    """Use a qualified selector for native calls, while receipts carry the leaf name."""
    parts = options.get("full_path")
    if not parts:
        return name
    if isinstance(parts, str):
        parts = parts.replace("\\", "/").split("/")
    if not all(isinstance(part, str) and part for part in parts):
        raise ValueError("设备路径含空的层级名称")
    full = "/".join(parts)
    if name and name.casefold() not in (parts[-1].casefold(), full.casefold()):
        raise ValueError("设备名称与所选设备路径不一致，请重新查找设备")
    return "/".join([*parts[:-1], name]) if name and name.casefold() == parts[-1].casefold() else full


def device_candidates(devices, name, options=None):
    """Use the selected leaf and any window/parent identity carried by the catalog."""
    def key(value):
        if isinstance(value, (list, tuple)):
            return tuple(str(part).casefold() for part in value)
        return tuple(str(value).replace("\\", "/").casefold().split("/"))

    options = options or {}
    path = options.get("full_path")
    row = options.get("device_row")
    result = []
    for device in devices:
        actual = device.get("full_path") or device.get("path")
        if name and str(device.get("name", "")).casefold() != name.casefold() and (
                not actual or key(name) != key(actual)):
            continue
        if not name and device.get("is_tag_device") is not True:
            continue
        window = device.get("device_row", device.get("window"))
        if row is not None and window is not None and str(row) != str(window):
            continue
        if path and actual and key(path) != key(actual):
            continue
        result.append(device)
    return result


def protected_ids(devices, records):
    """Status slots and system flags are authoritative even on sibling devices."""
    ids = {d["status_variable_id"] for d in devices if type(d.get("status_variable_id")) is int}
    names = {ch["var_name"].casefold() for d in devices for ch in d.get("channels") or ()
             if ch.get("ch_index") == -2 and ch.get("var_name")}
    ids.update(r["native_id"] for r in records if r.get("is_system") or r["name"].startswith("$")
               or r["name"].casefold() in names)
    return ids


def valid_vector_indices(rows):
    # Native vector positions can have gaps in filtered catalogs.
    positions = [row.get("vector_index") if isinstance(row, dict) else None for row in rows]
    return (all(type(pos) is int and 0 <= pos <= 0x7fffffff for pos in positions)
            and len(set(positions)) == len(positions))


def valid_channel_index(index):
    return type(index) is int and (index == -2 or 0 <= index <= 0x7fffffff)


def creation_matches(rows, reuse):
    """Some clients mark only the first owner, others mark every new alias occurrence."""
    planned, created = {}, set()
    for row in rows:
        name, kind = row.get("var_name"), row.get("native_type")
        if not isinstance(name, str) or not name or name.startswith("$") or type(kind) is not int:
            return False
        if planned.setdefault(name, kind) != kind or type(row.get("create_variable")) is not bool:
            return False
        if row["create_variable"]:
            created.add(name)
    return set(reuse) <= planned.keys() and created == planned.keys() - set(reuse)


def binding_matches(channel, obj, *, status=False):
    if not obj or obj.name.value.casefold() != channel.hmi_name.value.casefold() or obj.kind != channel.obj_kind:
        return False
    if status and obj.kind not in (1, 2):
        return False
    wire = channel.obj_id, channel.bound_flag
    if wire == (0xffffffff, -1):
        return status
    return wire == (0, 0) or wire == (obj.id, -1)


def status_id(status, names):
    name = status.hmi_name.value
    if not name and (status.obj_id, status.bound_flag) in ((0, 0), (0xffffffff, -1)):
        return None
    obj = names.get(name.casefold())
    if not binding_matches(status, obj, status=True):
        raise ValueError("通讯状态通道绑定的变量 ID 或类型不符")
    return obj.id


def _validation_view(archive, objects):
    """The installed FreeTag validator treats any nonzero ID as a compiled ID."""
    status = archive.system_channel
    if objects is None or (status.obj_id, status.bound_flag) != (0xffffffff, -1):
        return archive
    names = {obj.name.value.casefold(): obj for obj in objects}
    ident = status_id(status, names)
    if ident is None:
        return archive
    return replace(archive, system_channel=replace(status, obj_id=ident))


@contextmanager
def freetag_validation(codec):
    """Scope the validated view to the isolated worker, including nested audits.

    Validate the exact name and kind before resolving the status sentinel.
    The encoder, patch generator and all byte comparisons see the original ID.
    """
    if not sys.flags.isolated:
        raise RuntimeError("FreeTag 原厂校验仅允许在隔离工作进程中执行")
    cls = codec.WndDeviceArchive
    validate = cls.validate

    def checked(archive, objdata_objects=None):
        return validate(_validation_view(archive, objdata_objects), objdata_objects)

    try:
        cls.validate = checked
        yield
    finally:
        cls.validate = validate
