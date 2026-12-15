"""Join the current device inventory to PLC history, never by numeric ID alone."""
from __future__ import annotations

from dataclasses import replace

from .comments import normalize_comment
from .execution import writable
from .reconciler import protected_name


def live_tag(old, channel, *, native=True):
    """Carry PLC provenance/rename clues and locks, take writable fields from HMI.

    Native S7/FreeTag readers can expose direction 2 on a PLC read-only
    symbol. Keep this distinction only for a known native RO mapping.
    """
    ch = channel
    direction = ch.rw_dir
    access = {0: "RO", 1: "WO", 2: "RW"}.get(direction, ch.access or old.access)
    native_ro = (old.platform == "tia_portal" and native or
                 old.platform == "inovance_ifa" and old.external_writable is False and old.rw_dir == 2)
    if native_ro and old.access == "RO" and direction == 2:
        access = "RO"
    if direction is None and ch.access and ch.access != old.access:
        direction = {"RO": 0, "WO": 1, "RW": 2}.get(ch.access)
    kind = ch.mcgs_kind if ch.mcgs_kind is not None else old.mcgs_kind
    typed = ch.canonical_type and ch.canonical_type != "Unknown"
    datatype = ch.canonical_type if typed else old.canonical_type if kind == old.mcgs_kind else "Unknown"
    length = ch.string_length if ch.string_length is not None else (
        old.string_length if datatype == old.canonical_type else None)
    note = old.comment if ch.comment is None else normalize_comment(ch.comment)
    path = ch.hmi_channel_path or old.hmi_channel_path
    locked = old.alias_locked or ch.alias_locked
    direction = direction if direction is not None else old.rw_dir
    if ((old.hmi_channel_path, old.hmi_var_name, old.hmi_var_id, old.alias_locked,
         old.canonical_type, old.mcgs_kind, old.string_length, old.comment, old.access, old.rw_dir)
            == (path, ch.hmi_var_name, ch.hmi_var_id, locked, datatype, kind, length, note, access, direction)):
        return old
    return replace(old, hmi_channel_path=path,
                   hmi_var_name=ch.hmi_var_name, hmi_var_id=ch.hmi_var_id,
                   alias_locked=locked, comment=note,
                   canonical_type=datatype, mcgs_kind=kind, string_length=length,
                   access=access, rw_dir=direction,
                   content_hash="")


def retired_mappings(binding, baseline, tags, channels, variables):
    """Archive absent records only. A reassigned ObjData number is not ownership.

    Keep a detached object's history for reference review and retain locked
    aliases for re-creation. This never authorizes deletion of an HMI object.
    """
    if not baseline or not writable(binding) or binding.hmi_mode not in (
            "offline_mcs", "online_stu", "offline_mcp", "online_pro"):
        return []
    names = {v.var_name.casefold() for v in variables}
    paths = {v.casefold() for c in channels for v in
             (c.symbolic_path, c.hmi_channel_path, c.canonical_key, c.hmi_var_name) if v}
    return [t for t in baseline if not t.alias_locked and t.hmi_var_name
            and not protected_name(t.hmi_var_name) and t.hmi_var_name.casefold() not in names
            and not any(v and v.casefold() in paths for v in
                        (t.canonical_key, t.symbolic_path, t.hmi_channel_path, t.hmi_var_name))]
