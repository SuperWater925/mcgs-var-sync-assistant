"""Plan selected offline changes against one validated Stu preimage.

This module never opens or publishes an MCS. The isolated cleanup worker
projects the accepted removals first, then calls the device planners below
with the resulting in-memory archives, producing a single bounded patch.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from engine.adapters.hmi.mcgs_stu import McgsStuAdapter, _add_name
from engine.adapters.hmi.mcgs_stu_bridge import (
    PROOFS as S7_PROOFS, RealExecution, _approved_aliases, _manifest, _native_paths, _seed_archive, _shared_s7_plan,
)
from engine.adapters.hmi.mcgs_stu_freetag import (
    PROOFS, _check_types, _require, _selected, _symbol,
)
from engine.adapters.plc.simaticml import _TYPES
from engine.core.naming import channel_root, native_driver, native_name, planned_name
from engine.adapters.hmi.native_aliases import check_selection
from engine.core.comments import checked_comment, normalize_comment
from engine.core.reconciler import ReconcileAction, ReconcileItem
from engine.ir.models import DiffAction as Action, DiffItem, HmiChannelSnapshot
from .stu_updates import UPDATES


def prepare(binding, items, inventory, expected, raw_root, xml_path, *, rename_modes=None,
            manual_item_ids=frozenset()):
    """Translate only the selected DiffItems. The worker will recheck every binding."""
    s7 = native_driver(binding) == "siemens_s7plus"
    info = inventory.receipt
    _require(info["project_sha256"] == expected == info["source_sha256"]
             and (not binding.hmi_device or info["device_name"].casefold() == binding.hmi_device.rsplit("/", 1)[-1].casefold())
             and info["table_count"] > 0
             and info["device_row"] == str(binding.hmi_options.get("device_row", 1))
             and info["driver"] == ("siemens-s7plus" if s7 else "inovance-freetag")
             and info["simulated"] is False and info["roundtrip_equal"] is True,
             "混合操作清单与工程前像或设备不符")
    variables = {v.var_id: v for v in inventory.variables}
    paths = {c.hmi_channel_path: c for c in inventory.channels}
    _require(len(variables) == len(inventory.variables) == info["variable_count"]
             and len(paths) == len(inventory.channels) == info["channel_count"],
             "清单缺失或存在重复变量、通道")
    _require(items and all(i.item_id for i in items) and len({i.item_id for i in items}) == len(items),
             "未选择变更，或变更编号、变量重复")
    by_target = {}
    for i in items:
        key = i.hmi_var_name.casefold()
        prior = by_target.setdefault(key, i)
        if prior is not i:
            _require(i.action == prior.action == Action.ADD
                     or i.action == prior.action == Action.UPDATE_METADATA and i.old_tag and prior.old_tag
                     and i.old_tag.hmi_var_id == prior.old_tag.hmi_var_id and i.new_tag and prior.new_tag
                     and checked_comment(i.new_tag.comment) == checked_comment(prior.new_tag.comment),
                     "共用变量的变更内容不一致")
    adds, cleanup, updates = [], [], []
    names = {v.var_name.casefold() for v in variables.values()}
    modes = {i.item_id: "cascade_rename" for i in items if i.action == Action.RENAME_CANDIDATE}
    if rename_modes is not None:
        _require(isinstance(rename_modes, dict) and rename_modes.keys() <= modes.keys()
                 and all(x in ("cascade_rename", "keep_hmi_alias") for x in rename_modes.values()),
                 "仅可为已选改名项指定有效改名策略")
        modes.update(rename_modes)
    for item in items:
        if modes.get(item.item_id) == "cascade_rename" and item.old_tag:
            names.discard(item.old_tag.hmi_var_name.casefold())
    for item in items:
        old, new, action = item.old_tag, item.new_tag, item.action
        manual = item.item_id in manual_item_ids
        _require(item.cleanup_mode not in ("name_conflict", "cascade_conflict"),
                 item.reason or "变量名称冲突")
        if action in (Action.ADD, Action.RENAME_CANDIDATE) or action in UPDATES:
            _require(new and new.platform == binding.plc_platform
                     and new.canonical_key == item.canonical_key == ("tia::" if s7 else "ifa::") + new.symbolic_path
                     and item.symbolic_path == new.symbolic_path and new.symbolic_path
                     and new.eligibility == "eligible" and new.external_visible is not False
                     and new.external_accessible is not False and new.mcgs_kind in (1, 2, 3)
                     and new.access in ("RO", "WO", "RW") and (new.access == "RO" or new.external_writable is not False),
                     "选点路径、类型、外部可见性或权限不符")
        if action == Action.ADD:
            checked_comment(new.comment)
            alias = _add_name(binding, item, new)
            _require(old is None and not item.requires_reference_check and not item.hmi_references
                     and not item.blocked_by_references and not item.cleanup_mode
                     and alias and alias.strip() == alias and (alias.casefold() not in names
                         or by_target[alias.casefold()] is not item)
                     and "\0" not in alias,
                     "新增别名无效、已占用或存在未核准引用")
            names.add(alias.casefold())
            adds.append(item)
            continue
        preserving = (action in UPDATES or modes.get(item.item_id) == "keep_hmi_alias") and (
            old and new and old.mcgs_kind == new.mcgs_kind)
        _require(old and item.execution_tier in ("auto_apply", "require_confirm")
                 and (manual or preserving or not item.blocked_by_references)
                 and type(old.hmi_var_id) is int and old.hmi_var_id in variables,
                 "混合操作缺少旧变量身份或存在业务引用")
        var = variables[old.hmi_var_id]
        _require(not any(paths[p].occupancy_only for p in var.bound_channels if p in paths),
                 "其他 CPU 或未核实的分组仍有通道，禁止更改共享变量")
        _require(not var.is_system and var.var_id != info.get("status_variable_id")
                 and var.var_name == old.hmi_var_name == item.hmi_var_name
                 and item.hmi_var_id in (None, var.var_id), "变量 ID 与名称不匹配")
        orphan = action == Action.ORPHAN_HMI_VARIABLE
        ch = None if orphan else paths.get(old.hmi_channel_path)
        if orphan:
            _require(item.canonical_key == old.canonical_key == f"orphan::{var.var_id}" and not old.hmi_channel_path
                     and new is None, "孤立变量身份不符")
        else:
            _require(ch and item.old_key in (None, old.canonical_key)
                     and ch.hmi_var_id == var.var_id and ch.hmi_var_name == var.var_name
                     and ch.mcgs_kind == var.mcgs_kind == old.mcgs_kind
                     and (old.canonical_key == ch.canonical_key or s7 and ch.symbolic_path == ch.hmi_channel_path)
                     and (old.rw_dir in (None, ch.rw_dir) or action == Action.UPDATE_ACCESS
                          or s7 and binding.s7plus_direction_policy == "native" and old.rw_dir == 0
                          and ch.rw_dir == 2), "原通道已漂移或身份不符")
            if old.canonical_key != ch.canonical_key:
                # A fresh native-only inventory has no detached PLC manifest.
                # The child resolves revoked symbols in the actual device tree.
                ch = replace(ch, canonical_key=old.canonical_key, symbolic_path=old.symbolic_path)
        if action in UPDATES:
            checked_comment(new.comment)
            _require((manual or preserving or not item.hmi_references) and ch.hmi_channel_path in var.bound_channels
                     and (preserving or var.bound_channels == (ch.hmi_channel_path,))
                     and old.canonical_key == new.canonical_key and old.symbolic_path == new.symbolic_path
                     and old.canonical_type == ch.canonical_type
                     and normalize_comment(old.comment) == normalize_comment(ch.comment)
                     and (not new.hmi_channel_path or new.hmi_channel_path == old.hmi_channel_path)
                     and (not new.hmi_var_name or new.hmi_var_name == var.var_name)
                     and new.hmi_var_id in (None, var.var_id),
                     "更新通道并非同一路径或原变量类型、注释、引用、绑定已变")
            _require(action == Action.UPDATE_TYPE or
                     (old.canonical_type, old.mcgs_kind, old.string_length) ==
                     (new.canonical_type, new.mcgs_kind, new.string_length), "禁止借更新权限或注释改变类型")
            _require(action != Action.UPDATE_METADATA or old.access == new.access,
                     "禁止借更新注释改变方向")
            updates.append(item)
            continue
        if action == Action.RENAME_CANDIDATE:
            locked = item.alias_locked or old.alias_locked or new.alias_locked or ch.alias_locked
            if modes[item.item_id] == "cascade_rename":
                _require(item.cleanup_mode != "cascade_conflict", item.reason or "级联改名目标冲突")
                _require(not locked, "别名已锁定，请显式选择保留旧名")
                _require((manual or not item.hmi_references) and old.hmi_channel_path in var.bound_channels
                         and all(path in paths and paths[path].hmi_var_id == var.var_id for path in var.bound_channels),
                         "该变量被画面/策略引用或存在未经核实的其他设备关联，请先核对引用")
                alias = planned_name(binding, new, root=channel_root([ch])).casefold()
                _require(alias not in names, "级联改名与实时库变量重名")
                names.add(alias)
            cleanup.append(ReconcileItem(ReconcileAction.PLC_RENAMED_IN_HMI, item_id=item.item_id,
                                         variable=var, channel=replace(ch, alias_locked=locked), plc_tag=new,
                                         rename_modes=("keep_hmi_alias",) if locked else
                                         ("cascade_rename", "keep_hmi_alias")))
            continue
        mode = "delete_variable" if orphan else "delete_channel_and_variable"
        _require(item.cleanup_mode in ("", mode, "review_only") and item.requires_reference_check
                 and (manual or not item.hmi_references) and (
            orphan or item.canonical_key == old.canonical_key and (
                action == Action.DELETE and new is None or action == Action.VISIBILITY_REVOKED
                and new and new.canonical_key == old.canonical_key
                and (new.external_visible is False or new.external_accessible is False))),
            "禁止隐式删除、仅过滤隐藏或仍有业务引用的变更")
        cleanup.append(ReconcileItem(
            ReconcileAction.ORPHAN_HMI_VARIABLE if orphan else ReconcileAction.PLC_DELETED_CHANNEL,
            item_id=item.item_id, variable=var, channel=ch, plc_tag=new, cleanup_mode=mode))
    _require(len({i.new_tag.normalized_key for i in adds}) == len(adds), "新增选点重复")
    _approved_aliases(binding, adds)
    options, manifest = {}, None
    renames = [i for i in items if i.action == Action.RENAME_CANDIDATE]
    if s7 and (adds or renames or updates):
        options = {k: str(Path(binding.hmi_options[k]).resolve(strict=True))
                   for k in ("cache_receipt", "aglink_cache") if binding.hmi_options.get(k)}
        _require(not options or raw_root and len(options) == 1, "G2 缓存证据不唯一或缺少采集清单")
        if raw_root:
            manifest = _manifest(binding, raw_root, [*adds, *renames, *updates])
    if not s7 and (adds or renames or updates):
        _require(xml_path, "FreeTag 新增、更新或改绑缺少同源符号 XML")
    return cleanup, dict(adds=[i.to_dict() for i in adds], options=options, manifest=manifest,
                         updates=[i.to_dict() for i in updates],
                         manual_updates=[i.item_id for i in updates if i.item_id in manual_item_ids],
                         reviewed_aliases=[i.item_id for i in adds if i.alias_locked or
                            binding.hmi_options.get("naming_rules") or binding.plc_filter.get("naming_rules") or
                            i.new_tag.normalized_key in binding.hmi_options.get("pending_aliases", {})],
                         policy=binding.s7plus_direction_policy, rename_modes=modes)


def result(items, inventory, receipt, preview, dry_run, *, rename_modes=None):
    """Check every requested identity before the parent publishes any bytes."""
    channels = [HmiChannelSnapshot.from_dict(row) for row in preview]
    by_name = {c.hmi_var_name.casefold(): c for c in channels}
    by_key = {(c.hmi_var_name.casefold(), c.canonical_key.casefold()): c for c in channels}
    added_names = {}
    by_path = {c.hmi_channel_path: c for c in channels}
    new_ids = set()
    removed, upserts, details = [], [], []
    old_ids = {v.var_id for v in inventory.variables}
    modes = rename_modes or {}
    deleting = {i.old_tag.hmi_var_id: i.old_tag.hmi_var_name for i in items
                if i.action in (Action.DELETE, Action.VISIBILITY_REVOKED, Action.ORPHAN_HMI_VARIABLE)}
    removed_paths = set()
    removed_names = {n.casefold() for n in deleting.values()}
    renames = {}
    changed = {i.old_tag.hmi_channel_path for i in items if i.action == Action.RENAME_CANDIDATE}
    moved_to = {path.casefold() for path in receipt["changed_paths"].values()}
    rename_proofs = {r["var_id"]: r for r in receipt["renamed_variables"]}
    updates = {(row["id"], row["path"]): row for row in receipt.get("updated_variables", ())}
    _require(len(updates) == len(receipt.get("updated_variables", ())) == sum(i.action in UPDATES for i in items),
             "批量更新回执的变量 ID 重复或数量不符")
    _require(receipt.get("zero_dangling_channels") is True and receipt.get("dangling_channel_count") == 0
             and set(receipt["changed_paths"]) == changed
             and all(c.hmi_var_id not in deleting and c.hmi_var_name.casefold() not in removed_names
                     for c in channels), "候选通道仍有悬空绑定，或缺少全设备核验")
    _require(len(by_path) == len(channels) == receipt["channel_count"], "候选通道数量或路径不符")
    # Existing S7Plus paths can include device aliases and folders that are
    # not PLC symbol components. Carry forward only proven unchanged mappings.
    for original in inventory.channels:
        actual = by_path.get(original.hmi_channel_path)
        if original.hmi_var_id in deleting or original.hmi_var_name.casefold() in removed_names:
            _require(actual is None and deleting.get(original.hmi_var_id) == original.hmi_var_name,
                     "待联删通道的变量身份不符或仍有绑定")
            removed_paths.add(original.hmi_channel_path)
            removed.append(original.canonical_key)
            continue
        if original.hmi_channel_path in changed:
            _require(actual is None or original.hmi_channel_path.casefold() in moved_to, "改名后仍有原通道路径")
            continue
        expected_name = rename_proofs.get(original.hmi_var_id, {}).get("new_name", original.hmi_var_name)
        _require(actual and (original.hmi_var_id, expected_name) == (actual.hmi_var_id, actual.hmi_var_name),
                 "保留通道丢失或绑定身份与清单不符")
        actual.canonical_key = original.canonical_key
        actual.symbolic_path = original.symbolic_path
        actual.alias_locked = original.alias_locked
    for item in items:
        old, new = item.old_tag, item.new_tag
        mode = modes.get(item.item_id, "cascade_rename")
        detail = McgsStuAdapter.to_operation(item, mode)
        detail.update(accepted=True, dry_run=dry_run, simulated=False)
        details.append(detail)
        if item.action in UPDATES:
            actual = by_path[old.hmi_channel_path]
            proof = updates.get((old.hmi_var_id, old.hmi_channel_path))
            _require(proof and proof["path"] == actual.hmi_channel_path
                     and proof["action"] == item.action.value
                     and proof["symbol"] == new.symbolic_path and proof["name"] == actual.hmi_var_name
                     and proof["access"] == actual.rw_dir and proof["kind"] == actual.mcgs_kind == new.mcgs_kind
                     and (item.action == Action.UPDATE_METADATA or actual.access == new.access)
                     and actual.canonical_type == new.canonical_type and actual.comment == checked_comment(new.comment)
                     and (new.platform == "tia_portal" or actual.string_length == new.string_length)
                     and actual.hmi_var_id == old.hmi_var_id and actual.hmi_var_name == old.hmi_var_name,
                     "回读的更新变量类型、权限、注释或绑定身份不符")
            actual.canonical_key, actual.symbolic_path = new.canonical_key, new.symbolic_path
            actual.alias_locked = old.alias_locked or item.alias_locked
            upserts.append(replace(new, hmi_channel_path=actual.hmi_channel_path, rw_dir=actual.rw_dir,
                                   hmi_var_name=actual.hmi_var_name, hmi_var_id=actual.hmi_var_id,
                                   alias_locked=actual.alias_locked, content_hash=""))
            detail.update(tag=actual.hmi_channel_path, var_id=actual.hmi_var_id, rw_dir=actual.rw_dir)
            continue
        if old and item.action != Action.ORPHAN_HMI_VARIABLE:
            removed.append(old.canonical_key)
        if item.action in (Action.ADD, Action.RENAME_CANDIDATE):
            cascade = old and mode == "cascade_rename"
            if cascade:
                path = receipt["changed_paths"][old.hmi_channel_path]
                driver = "inovance_freetag" if new.platform == "inovance_ifa" else "siemens_s7plus"
                name = native_name("mcgs_stu", driver, inventory.receipt["device_name"], path)
            else:
                name = item.hmi_var_name
            actual = (by_path.get(receipt["changed_paths"][old.hmi_channel_path]) if old
                      else by_key.get((name.casefold(), new.normalized_key)))
            _require(actual and actual.hmi_var_name == name
                     and actual.mcgs_kind == new.mcgs_kind and actual.canonical_type == new.canonical_type
                     and actual.canonical_key == new.canonical_key and actual.symbolic_path == new.symbolic_path
                     and type(actual.hmi_var_id) is int, "候选变量、PLC 符号或类型未正确回读")
            if old:
                _require(actual.hmi_var_id == old.hmi_var_id
                         and actual.hmi_channel_path == receipt["changed_paths"][old.hmi_channel_path],
                         "改绑后变量 ID 或路径漂移")
                if cascade:
                    renames[old.hmi_var_id] = dict(var_id=old.hmi_var_id, old_name=old.hmi_var_name,
                                                   new_name=name, old_path=old.hmi_channel_path,
                                                   new_path=actual.hmi_channel_path)
                    if "bound_paths" in rename_proofs.get(old.hmi_var_id, {}):
                        renames[old.hmi_var_id]["bound_paths"] = [
                            receipt["changed_paths"].get(c.hmi_channel_path, c.hmi_channel_path)
                            for c in inventory.channels if c.hmi_var_id == old.hmi_var_id]
                    detail.update(old_var_name=old.hmi_var_name, var_name=name, requires_reference_check=True)
            else:
                assigned = added_names.setdefault(name.casefold(), actual.hmi_var_id)
                _require(actual.hmi_var_id not in old_ids and assigned == actual.hmi_var_id
                         and actual.comment == checked_comment(new.comment),
                         "新增对象复用了旧 ID、重复或注释不符")
                new_ids.add(actual.hmi_var_id)
            locked = item.alias_locked or bool(old and old.alias_locked)
            actual.alias_locked = locked
            upserts.append(replace(new, hmi_channel_path=actual.hmi_channel_path, rw_dir=actual.rw_dir,
                                   hmi_var_name=actual.hmi_var_name, hmi_var_id=actual.hmi_var_id,
                                   alias_locked=locked, comment=actual.comment or "", content_hash=""))
            detail.update(tag=actual.hmi_channel_path, var_id=actual.hmi_var_id, rw_dir=actual.rw_dir)
        else:
            _require(old.hmi_var_id in receipt["removed_var_ids"] and old.hmi_var_name.casefold() not in by_name
                     and old.hmi_channel_path not in by_path, "清理目标仍有残留")
            linked = [c.hmi_channel_path for c in inventory.channels if c.hmi_var_id == old.hmi_var_id]
            detail.update(var_id=old.hmi_var_id, deleted_channel_count=len(linked), deleted_channel_paths=linked)
    added_count = sum(i.action == Action.ADD for i in items)
    _require(len(new_ids) == len(added_names) == receipt["allocated_object_count"]
             and receipt["added_channel_count"] == added_count
             and len(receipt["removed_var_ids"]) == len(items) - len(upserts)
             and set(receipt["removed_var_ids"]) == deleting.keys()
             and set(receipt["removed_var_names"]) == set(deleting.values())
             and set(receipt["removed_paths"]) == removed_paths
             and len(receipt["renamed_variables"]) == len(renames)
             and {r["var_id"]: r for r in receipt["renamed_variables"]} == renames
             and len(inventory.channels) - len(removed_paths) + added_count == len(channels)
             and len(old_ids) - len(receipt["removed_var_ids"]) + len(new_ids) == receipt["variable_count"],
             "候选增删数量与确认清单不一致")
    if dry_run:
        return RealExecution(inventory.channels, [], [], details, receipt)
    return RealExecution(channels, upserts, list(dict.fromkeys(removed)), details, receipt)


def _freetag(pre, adds, xml):
    ft = pre.ft
    tree, access = ft.parse_symbolconfiguration_xml(xml)
    _check_types(ft, tree)
    rows = [dict(path=r.plc_tag, kind=r.hmi_kind, type_name=r.type_name, rw_dir=access[r.plc_tag])
            for r in tree.flatten()]
    specs = _selected(adds, rows)
    wanted = {r["tag"]: item for r, item in zip(specs, adds, strict=True)}
    aliases = {r["tag"]: r["name"] for r in specs}
    unique = len({name.casefold() for name in aliases.values()})
    plan = ft.plan_freetag_sync(wd_raw=pre.wd, od_raw=pre.od, xml_path=xml,
                                device_name=pre.name, full_path=pre.full_path, explicit_tags=list(wanted),
                                xml_mode="incremental", bind_mode="native-import", rw_mode="from-xml",
                                hmi_name_overrides=aliases, reuse_existing_obj=unique < len(wanted))
    _require(all(plan["proofs"].get(k) is True for k in PROOFS)
             and plan["allocated_object_count"] == unique and plan["added_channel_count"] == len(wanted)
             and plan["reused_object_count"] == len(wanted) - unique, "FreeTag 增量范围或原生证明不符")
    device = ft.WndDeviceArchive.parse(plan["new_wd_raw"], device_name=pre.name, full_path=pre.full_path)
    added = {ch.plc_tag.value: (ch.hmi_name.value, ch.rw_dir) for ch in device.channels
             if ch.plc_tag.value in wanted}
    _require(added == {r["tag"]: (r["name"], r["rw_dir"]) for r in specs},
             "FreeTag 新增通道的别名或方向与所选符号 XML 不符")
    return device, wanted, "freetag_xml"


def _selection(pre, batch, single, work):
    """Only a pinned, detached cache can replace the original symbol tree."""
    from s7plus_native_source import prepare_selection

    s7, native = pre.s7, pre.native
    manifest, options = batch["manifest"], batch["options"]
    receipt, cache = options.get("cache_receipt"), options.get("aglink_cache")
    attestation = native.check_s7plus_manifest_source(manifest, receipt, None, cache)
    from engine.adapters.hmi.s7_cache import _vendor
    vendor = _vendor("mcgs_stu")
    cpu = manifest["plc"]["name"]
    if pre.empty_symbols:
        single = _seed_archive(s7, single, manifest, options, vendor, work, cpu)
    selection = prepare_selection(wd_raw=single, work_dir=work / "symbols", driver_dir=vendor,
                                  tia_plc=cpu, manifest=manifest, **options)
    if receipt:
        _require(native.s7plus_snapshot_matches(manifest, selection.provenance["staged_project_pre_post_sha256"]),
                 "G2 缓存回执与采集快照不符")
    else:
        _require(native.sha(selection.cache) == manifest["provenance"]["aglink_cache_sha256"],
                 "G2 缓存摘要发生改变")
    if hasattr(s7, "_attest_cpu"):
        s7._attest_cpu(selection.tree, manifest, s7.checked_archive(single).device)
    paths = {v: k for k, v in _native_paths(s7, selection.tree, manifest).items()}
    return single, selection, paths, attestation


def rename_symbols(pre, batch, operations, work):
    """Resolve selected changes in the new native snapshot before replacing the old tree."""
    if not batch or not batch["options"] or not (batch.get("updates") or any(op["target"] for op in operations)):
        return None
    single = pre.prefix[:-2] + b"\x01\x00" + pre.device.encode()
    _, selection, paths, evidence = _selection(pre, batch, single, work)
    renaming = {op["channel"].hmi_channel_path: op["target"] for op in operations if op["target"]}
    updating = {i.old_tag.hmi_channel_path: i.new_tag for i in map(DiffItem.from_dict, batch.get("updates", ()))}
    dropping = {path for op in operations if not op["target"] for path in op["variable"].bound_channels}
    s7 = pre.s7
    cpu = s7.selection_cpu(selection, batch["manifest"])
    root = s7.select_root(selection.tree, cpu)
    _require(root.name == pre.selected_root and pre.root_owners.get(root.name) == root.type_name
             and pre.foreign_paths.isdisjoint(renaming.keys() | updating.keys() | dropping),
             "混合编辑的 CPU 归属与已选根不符")
    pre.verify_other_roots(selection.tree)
    selection, catalog = s7.selected_catalog(selection, selection.tree, cpu, {})
    wanted = {}
    for old, channel in pre.by_path.items():
        if old in dropping or old in pre.foreign_paths:
            continue
        target = renaming.get(old)
        new = paths.get(target.symbolic_path) if target else old
        _require(new and new not in wanted, "新 G2 缓存中缺少改名目标或路径重复")
        wanted[new] = (old, channel)
    # Native selection checks placeholders, ACLs, DTO completeness and type.
    selected, *_ = s7._select_channels(selection, catalog, batch["manifest"],
                                      False, list(wanted), [], [], [], batch["policy"])
    leaves = {".".join(parts): (parts, typ) for parts, typ, _ in selection.tree.iter_members()}
    _require(len(selected) == len(wanted) and {row.path for row, _, _ in selected} == wanted.keys()
             and wanted.keys() <= leaves.keys(), "新 G2 缓存缺少改名目标或已有通道")
    directions = {}
    for fact, _, access in selected:
        old, channel = wanted[fact.path]
        if old in updating:
            tag = updating[old]
            leaf = leaves[fact.path][1]
            _require(paths.get(tag.symbolic_path) == old == fact.path and fact.kind == tag.mcgs_kind
                     and _TYPES.get(leaf.name.upper(), leaf.name) == tag.canonical_type
                     and fact.is_array_element == bool(channel.is_array_elem) and access in (0, 1, 2),
                     f"新 G2 缓存与更新的符号路径、类型或方向不符 {old}")
            directions[old] = access
            continue
        _require(leaves[fact.path][1] == pre.leaves[old][1] and fact.kind == channel.obj_kind
                 and (channel.rw_dir == access or channel.rw_dir == 0 and access == 2)
                 and fact.is_array_element == bool(channel.is_array_elem),
                 f"新 G2 缓存将改变通道类型、权限或数组属性 {old}")
    return dict(cache=selection.cache, tree=selection.tree, leaves=leaves, attestation=evidence,
                directions=directions, selection=selection, paths=paths,
                destinations={old: path for path, (old, _) in wanted.items() if old in renaming})


def _g2(pre, adds, batch, single, work, symbols=None):
    s7, manifest = pre.s7, batch["manifest"]
    if symbols:
        # Reuse the very same attested tree and DTOs across the two projections.
        selection, paths, attestation = symbols["selection"], symbols["paths"], symbols["attestation"]
        _require(pre.device.driver.cache == selection.cache and
                 pre.device.driver.tree.encode() == selection.tree.encode(), "批量更新后的 G2 树不符")
    else:
        single, selection, paths, attestation = _selection(pre, batch, single, work)
    _require(all(i.symbolic_path in paths for i in adds), "G2 缓存缺少选中符号")
    wanted = {paths[i.symbolic_path]: i for i in adds}
    selection = replace(selection, channels=tuple(
        replace(c, hmi_name=wanted[c.path].hmi_var_name) if c.path in wanted else c
        for c in selection.channels))
    plan = _shared_s7_plan(s7, wd_raw=single, od_raw=pre.od, selection=selection, manifest=manifest,
                              explicit_tags=list(wanted), direction_policy=batch["policy"])
    _require(all(plan["proofs"].get(k) is True for k in S7_PROOFS)
             and plan["allocated_object_count"] == len({i.hmi_var_name.casefold() for i in adds})
             and plan["added_channel_count"] == len(wanted)
             and plan["skipped_existing_count"] == 0, "S7Plus 增量范围或原生证明不符")
    device = s7.checked_archive(plan["new_wd_raw"]).device
    new_types = {".".join(parts): typ for parts, typ, _ in device.driver.tree.iter_members()}
    _require(all(new_types.get(path) == pre.leaves[path][1] for path in pre.by_path),
             "替换缓存改变了已有通道类型或访问权限")
    return device, wanted, attestation


def _s7plus(pre, adds, batch, work, symbols=None):
    s7 = pre.s7
    single = pre.prefix[:-2] + b"\x01\x00" + pre.device.encode()
    if not pre.empty_symbols:
        if hasattr(s7, "select_root") and batch["manifest"]:
            s7.select_root(pre.device.driver.tree, batch["manifest"]["plc"]["name"])
        elif hasattr(s7, "_attest_cpu") and batch["manifest"]:
            s7._attest_cpu(pre.device.driver.tree, batch["manifest"], pre.device)
    else:
        _require(batch["options"], "空白 S7Plus 设备首次新增需要同源符号缓存")
    if batch["options"]:
        return _g2(pre, adds, batch, single, work, symbols)

    # Direct selection never synthesizes G2 probe data or replaces the cache.
    # The exact scalar in the saved tree is sufficient even on a new subtype.
    device = s7.checked_archive(single).device
    from engine.adapters.plc.tabular_plc import type_info
    channels = list(device.channels)
    next_index = max((ch.ch_index for ch in channels), default=-1) + 1
    wanted = {}
    for item in adds:
        tag = item.new_tag
        path = pre.s7_path(tag)
        parts, leaf = pre.leaves[path]
        canonical, kind, size = type_info(leaf.name) if leaf else ("Unknown", None, None)
        _require(leaf and len(parts) >= 2 and not any(c in path for c in "\0\r\n") and leaf.access in (0, 1, 2)
                 and tag.external_visible is not False and tag.external_accessible is not False
                 and (tag.access == "RO" or tag.external_writable is not False and leaf.access in (1, 2))
                 and tag.canonical_type in (_TYPES.get(leaf.name.upper(), leaf.name), canonical)
                 and tag.mcgs_kind == kind and (size is None or size == tag.string_length),
                 f"同树新增的类型、外部权限或驱动路径无法核实 {path}")
        direction = {"RO": 0, "WO": 1, "RW": 2}[tag.access]
        if tag.access == "RW" and batch["policy"] == "native":
            direction = leaf.access
        _require(direction == leaf.access or leaf.access == 2, "同树直接新增不得扩大 PLC 写入权限")
        channels.append(s7.native_import_record(plc_tag=path, hmi_name=item.hmi_var_name,
                                                kind=tag.mcgs_kind, index=next_index,
                                                access=direction, is_array_element="[" in path,
                                                comment=checked_comment(tag.comment)))
        next_index += 1
        wanted[path] = item
    device.channels = tuple(channels)
    return device, wanted, "existing_s7plus_tree"


def append(archive, request, work, wd, od, proof, *, symbols=None):
    """Allocate only new native-import records, never reuse a just-deleted ID."""
    batch = request["mixed"]
    adds = [DiffItem.from_dict(row) for row in batch["adds"]]
    unique = len({item.hmi_var_name.casefold() for item in adds})
    proof.update(added_channel_count=len(adds), allocated_object_count=unique,
                 reused_object_count=len(adds) - unique, allocations=[])
    if not adds:
        return wd, od
    ft, s7 = archive.ft, archive.s7

    def decode(device, objects):
        return type(archive)(device, objects, request, archive.native, s7, ft)

    pre = decode(wd, od)
    siemens = pre.driver == "siemens-s7plus"
    if siemens:
        device, wanted, source = _s7plus(pre, adds, batch, work, symbols)
    else:
        device, wanted, source = _freetag(pre, adds, work / "symbols.xml")
    added = {path.casefold() for path in wanted}
    _require(len(added) == len(adds) and not added.intersection(p.casefold() for p in archive.by_path)
             and len(device.channels) == len(pre.channels) + len(adds),
             "新增路径重复、覆盖既有路径或通道数量有误")
    names = set(archive.names) | set(pre.names)
    objects = list(pre.objects)
    next_id = max(archive.ids, default=-1) + 1
    _require(next_id + unique <= 0xffffffff, "变量 ID 空间不足")
    assigned = {}
    for ch in device.channels:
        path = ch.plc_tag.value
        if path in pre.by_path:
            old = pre.by_path[path]
            _require(replace(ch, ch_index=old.ch_index).encode() == old.encode(),
                     f"增量规划改变保留通道 {path}")
            continue
        item = wanted[path]
        tag, name = item.new_tag, item.hmi_var_name
        _require(ch.obj_id == ch.bound_flag == 0 and ch.obj_kind == tag.mcgs_kind
                 and (not tag.hmi_channel_path or tag.hmi_channel_path == path)
                 and name.casefold() not in names, "新增对象别名或原生导入属性不符")
        if siemens:
            check_selection("mcgs_stu", pre.name, path, name,
                            item.alias_locked or item.item_id in batch.get("reviewed_aliases", ()), item.native_channel_path)
            _require(ch.hmi_name.value == name and (batch["policy"] == "native"
                     or ch.rw_dir == {"RO": 0, "WO": 1, "RW": 2}[tag.access]), "S7Plus 新增别名或权限超出选点")
        else:
            _require(ch.rw_dir == {"RO": 0, "WO": 1, "RW": 2}[tag.access] and _symbol(path) == tag.symbolic_path,
                     "FreeTag 原生方向或路径不符")
            ch.hmi_name = ft.MfcString.new(name)
        note = checked_comment(tag.comment)
        if name not in assigned:
            assigned[name] = (next_id, tag.mcgs_kind, note)
            objects.append(ft.make_device_objdata_record(name, tag.mcgs_kind, next_id, comment=note))
            next_id += 1
        ident, kind, previous_note = assigned[name]
        _require((kind, previous_note) == (tag.mcgs_kind, note), "共享变量的类型或注释不一致")
        proof["allocations"].append(dict(path=path, name=name, id=ident, kind=tag.mcgs_kind,
                                         access=ch.rw_dir, symbol=tag.symbolic_path))
    original = pre.device
    try:
        pre.device = device
        new_wd = pre.encode()
    finally:
        pre.device = original
    new_od = ft.serialize_objdata_blob(od, pre.version, objects)
    verify = decode(new_wd, new_od)
    _require(verify.by_path.keys() == pre.by_path.keys() | wanted.keys()
             and len(verify.objects) == len(pre.objects) + unique
             and all(a.encode() == b.encode() for a, b in zip(objects, verify.objects, strict=True)),
             "新增对象、通道集合或字节回读不符")
    for path, item in wanted.items():
        snapshot = verify.channel(verify.by_path[path])
        _require(snapshot.hmi_var_id == assigned[item.hmi_var_name][0]
                 and snapshot.canonical_type == item.new_tag.canonical_type and (
            siemens or snapshot.string_length == item.new_tag.string_length), "新增通道的实际类型不符")
    # Prove the second projection is invertible after alias and ID assignment.
    verify.device.channels = original.channels
    if siemens:
        if batch["options"]:
            verify.device.driver.cache = original.driver.cache
            verify.device.driver.tree = original.driver.tree
            verify.device.driver.project_list = original.driver.project_list
    else:
        verify.device.type_tree = original.type_tree
    _require(archive.native.wrapped_like(wd, archive.native.unwrapped(verify.encode())) == wd
             and ft.serialize_objdata_blob(od, verify.version, verify.objects[:len(pre.objects)]) == od,
             "批量新增的逆向字节还原失败")
    proof.update(source_attestation=source, channel_count=len(verify.channels),
                 variable_count=len(verify.objects), direction_policy=batch["policy"] if siemens else "from-xml")
    return new_wd, new_od
