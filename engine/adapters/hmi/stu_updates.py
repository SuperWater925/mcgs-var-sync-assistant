"""In-place scalar edits for the isolated, independently audited Stu batch."""
from __future__ import annotations

from dataclasses import replace

from engine.adapters.hmi.mcgs_stu_freetag import _check_types, _require, _symbol
from engine.adapters.plc.inovance_ifa import normalize_iec
from engine.core.comments import checked_comment, normalize_comment
from engine.ir.models import DiffAction as Action


UPDATES = frozenset((Action.UPDATE_TYPE, Action.UPDATE_METADATA, Action.UPDATE_ACCESS))


def _s7_direction(archive, item, symbols):
    old, tag = item.old_tag, item.new_tag
    path = old.hmi_channel_path
    if symbols:
        # The worker matched the raw PLC export, native DTO and selected path.
        available = symbols["directions"][path]
    else:
        _require(archive.s7_path(tag) == path and item.action != Action.UPDATE_TYPE
                 and tag.canonical_type == old.canonical_type and tag.mcgs_kind == old.mcgs_kind,
                 "S7Plus 改类型须提供采集清单及同源 G2 符号缓存")
        available = archive.leaves[path][1].access
        if item.action == Action.UPDATE_ACCESS and tag.access == "RW":
            _require(tag.external_writable is True and tag.external_visible is True
                     and tag.external_accessible is True, "未证实 PLC 许可，不得放宽写入")
    requested = {"RO": 0, "WO": 1, "RW": 2}[tag.access]
    _require(available == 2 or available == requested, "S7Plus 方向与同源证据不符")
    return requested


def _freetag_leaves(archive, xml):
    _require(xml, "FreeTag 更新缺少同源符号 XML")
    tree, access = archive.ft.parse_symbolconfiguration_xml(xml)
    _check_types(archive.ft, tree)
    leaves = tree.flatten()
    indexed = {r.plc_tag: r for r in leaves}
    _require(len(leaves) == len(indexed), "FreeTag XML 包含重复通道")
    return indexed, access


def _freetag_direction(archive, item, leaves, access):
    path, tag = item.old_tag.hmi_channel_path, item.new_tag
    leaf = leaves.get(path)
    _require(leaf and _symbol(path) == tag.symbolic_path and leaf.hmi_kind == tag.mcgs_kind
             and normalize_iec(leaf.type_name) == (tag.canonical_type, tag.mcgs_kind, tag.string_length)
             and access[path] == (0 if tag.access == "RO" else 2), "FreeTag 更新与 XML 类型、方向或路径不符")
    previous = archive.leaves[path][1]
    if previous.type_name != leaf.type_name:
        _require(item.action == Action.UPDATE_TYPE, "禁止借更新权限或注释改变 FreeTag 类型")
        field = archive._ft_scalar(path)
        tree = archive.device.type_tree
        field.type_name = tree.ensure_simple_type(archive.ft.resolve_iec_type(leaf.type_name))
    return access[path]


def project_updates(archive, items, xml, symbols):
    """Only the first ObjData prefix word denotes kind. Never reallocate IDs.

    In particular, the raw channel ID can be zero on an uncompiled project.
    Rejoin by its validated name and keep the raw ID and bound flag as-is.
    """
    objects, channels, details = {}, {}, []
    if not items:
        return objects, channels, details
    s7 = archive.driver == "siemens-s7plus"
    if not s7:
        leaves, access = _freetag_leaves(archive, xml)
    for item in items:
        old, tag = item.old_tag, item.new_tag
        path, ident = old.hmi_channel_path, old.hmi_var_id
        obj, ch = archive.ids[ident], archive.by_path[path]
        snap = archive.channel(ch)
        _require(item.action in UPDATES and path not in channels
                 and (obj.id not in objects or item.action == Action.UPDATE_METADATA
                      and checked_comment(tag.comment) == objects[obj.id].comment.value)
                 and ident not in archive.protected_ids and not archive.variable(obj).is_system
                 and path in archive.bound[ident] and snap.hmi_var_id == ident
                 and (tag.mcgs_kind == old.mcgs_kind or archive.bound[ident] == [path])
                 and snap.hmi_var_name == old.hmi_var_name == item.hmi_var_name
                 and snap.mcgs_kind == old.mcgs_kind and snap.canonical_type == old.canonical_type
                 and normalize_comment(snap.comment) == normalize_comment(old.comment) and tag.mcgs_kind in (1, 2, 3)
                 and tag.access in ("RO", "WO", "RW") and (tag.external_writable is not False or tag.access == "RO"),
                 "更新的通道或变量原始身份、权限、类型与前像不符")
        if item.action == Action.UPDATE_METADATA:
            _require(tag.mcgs_kind == old.mcgs_kind and tag.access == old.access
                     and tag.canonical_type == old.canonical_type, "注释更新不能改变类型或权限")
            direction = ch.rw_dir
        else:
            direction = (_s7_direction(archive, item, symbols) if s7 else
                         _freetag_direction(archive, item, leaves, access))
        value = checked_comment(tag.comment)
        comment = obj.comment if value == obj.comment.value else archive.ft.obj_arch.new_string(value)
        objects[ident] = replace(obj, prefix=[tag.mcgs_kind, *obj.prefix[1:]], comment=comment)
        # G2 native_import_record stores the PLC comment in the fourth CString.
        # FreeTag reserves that slot and keeps the comment in ObjData only.
        text = ch.reserved_s4
        if s7 and value != normalize_comment(old.comment):
            text = archive.ft.MfcString.new(value)
        channels[path] = replace(ch, obj_kind=tag.mcgs_kind, reserved_s4=text,
                                 rw_dir=ch.rw_dir if item.action == Action.UPDATE_METADATA else direction)
        details.append(dict(path=path, symbol=tag.symbolic_path, id=ident, name=obj.name.value,
                            kind=tag.mcgs_kind, access=channels[path].rw_dir, action=item.action.value))
    if not s7 and any(i.action == Action.UPDATE_TYPE for i in items):
        tree = archive.device.type_tree
        tree.recompute_container_sizes()
        tree.canonicalize_postorder()
        for leaf in tree.flatten():
            original = archive.leaves[leaf.plc_tag][1]
            expected = leaves[leaf.plc_tag] if leaf.plc_tag in channels else original
            _require((leaf.type_name, leaf.tcode, leaf.is_array_elem) ==
                     (expected.type_name, expected.tcode, original.is_array_elem),
                     "FreeTag 更新会改变未选中的共享变量或数组")
    return objects, channels, details


def undo_object(obj, original):
    return replace(obj, prefix=[original.kind, *obj.prefix[1:]], comment=original.comment)


def undo_channel(ch, original):
    return replace(ch, obj_kind=original.obj_kind, rw_dir=original.rw_dir, reserved_s4=original.reserved_s4)
