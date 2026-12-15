"""Resolve Stu archive slots without changing the bytes used for inverse proofs."""
from contextlib import contextmanager
from dataclasses import replace
import sys


def binding_matches(channel, obj, *, status=False):
    if not obj or obj.name.value != channel.hmi_name.value or obj.kind != channel.obj_kind:
        return False
    wire = channel.obj_id, channel.bound_flag
    if wire == (0xffffffff, -1):
        return status and obj.kind == 1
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
        return archive  # The stock FreeTag check must reject an unbound status.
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
