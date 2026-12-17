"""Proof-bound Stu in-memory deletion. This path has no close/open operation."""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
from time import perf_counter_ns
from uuid import uuid4

from engine.core.comments import normalize_comment
from engine.core.execution import mode_of, writable
from engine.core.naming import channel_root, native_path, planned_name
from engine.core.reconciler import protected_name, linked_channel_paths, validate_cleanup_references
from engine.core.rollback import create_backup, sidecar_digest, verify_snapshot
from engine.core.sync_trace import current_scan
from engine.ir.models import DiffAction as Action
from .mcgs_stu import StuBridge, McgsStuAdapter
from .mcgs_stu_bridge import RealExecution, _check_backup, _sha
from .mcgs_stu_cleanup import McgsStuCleanupBridge
from .stu_comments import _same_notes
from .stu_delete_capability import ensure_delete_capability, is_verified_v2
from .stu_delete_proof import validate_targets, validate_delete
from .stu_inplace import valid_name, validate_detach, rename_one
from .stu_inventory import _DELETES, _HOT_REMOVALS, _REIMPORTS, business_edges
from .stu_reindex import refresh_mappings, refresh_metadata, remap_image, verify_save
from .stu_lifecycle import _Session, _require, _identities, _native_ro

DELETE = "data-delete-batch"
DETACH = "device-channel-delete"
RENAME = "data-rename-referenced"
SUPPORT = "capabilities"


def _in_use(name, entries):
    labels = [str(e.get("source") or e.get("location") or e) if isinstance(e, dict) else str(e)
              for e in entries or ()]
    where = "、".join(dict.fromkeys(labels)) or "存在未解除的引用"
    raise ValueError(f"变量 {name}（{where}）。在线模式下为防止损坏正在打开的画面/策略引用，"
                     "无法直接删除或替换已被使用的变量，请先清理画面/策略中的引用，或保存并关闭 McgsStu 后以离线模式处理。")


def check_selection(items):
    _require(len({i.item_id for i in items}) == len(items), "重复选择")
    for item in items:
        if item.action not in _HOT_REMOVALS:
            _require(item.action in (Action.ADD, Action.UPDATE_METADATA),
                     "此操作存在未解决的冲突，无法在线提交。工程保持打开")
            continue
        old = item.old_tag
        _require(old and old.hmi_var_name == item.hmi_var_name and not protected_name(item.hmi_var_name)
                 and (item.hmi_var_id is None or item.hmi_var_id == old.hmi_var_id)
                 and old.mcgs_kind in (1, 2, 3) and item.cleanup_mode != "name_conflict",
                 "系统变量、通讯状态、名称冲突或缺少原始身份，禁止在线删除")
        if (item.hmi_references or item.blocked_by_references) and not (
                item.action in _REIMPORTS and item.new_tag and item.new_tag.mcgs_kind == old.mcgs_kind):
            _in_use(item.hmi_var_name, item.hmi_references)
        _require(item.cleanup_mode != "review_only", "通道归属或引用证据未核实，仅供复核")
        if item.action in _DELETES and item.bound_channels:
            paths = item.bound_channels
            approved = item.approved_channel_paths
            _require(item.action != Action.ORPHAN_HMI_VARIABLE and old.hmi_channel_path in paths
                     and len(set(paths)) == len(paths)
                     and ((not approved and len(paths) == 1)
                          or len(approved) == len(paths) and set(approved) == set(paths)),
                     "共享变量当前绑定与获准退役路径不同，禁止整组删除")


def _reimport(binding, item, modes):
    """Convert only the second leg of a verified replacement to an ADD."""
    old, tag = item.old_tag, item.new_tag
    rename = item.action == Action.RENAME_CANDIDATE
    mode = modes.get(item.item_id, "cascade_rename")
    _require(tag and tag.platform == old.platform == binding.plc_platform
             and tag.canonical_key == item.canonical_key and tag.symbolic_path == item.symbolic_path
             and tag.eligibility == "eligible" and tag.external_accessible is not False
               and tag.external_visible is not False and tag.mcgs_kind in (1, 2, 3)
               and tag.access in ("RO", "WO", "RW") and (tag.access == "RO" or tag.external_writable is not False)
             and (rename or old.normalized_key == tag.normalized_key)
             and mode in {"cascade_rename", "keep_hmi_alias"}, "在线重导缺少有效的 PLC 选点")
    root = channel_root([old])
    path = native_path(binding, tag, root)
    _require(not item.native_channel_path or path == item.native_channel_path,
             "重导的目标路径已改变，请重新扫描")
    cascade = rename and mode == "cascade_rename"
    if cascade:
        _require(not (old.alias_locked or tag.alias_locked or item.alias_locked)
                 and item.cleanup_mode != "cascade_conflict", "变量名已锁定或目标名冲突，不能级联改名")
    name = planned_name(binding, tag, root=root) if cascade else old.hmi_var_name
    _require(not protected_name(name), "实时库目标名称受保护")
    # Reuse the alias lock protocol to carry an explicitly reviewed name
    # through the native ADD planner. Do not introduce a permanent user lock.
    reviewed = replace(tag, alias_locked=not cascade, hmi_var_name="" if cascade else name)
    return replace(item, action=Action.ADD, old_tag=None, old_key=None, old_symbolic_path=None,
                   new_tag=reviewed, native_channel_path=path, hmi_var_name=name, hmi_var_id=None,
                   alias_locked=not cascade, requires_reference_check=False, hmi_references=[],
                   blocked_by_references=False, cleanup_mode="")


@contextmanager
def _measure(times, name):
    start = perf_counter_ns()
    try:
        yield
    finally:
        times[name] = round((perf_counter_ns() - start) / 1e6, 3)
        trace = current_scan()
        if trace is not None:
            trace.times[name] = times[name]


class _Delete(_Session):
    _keep_status = True
    NATIVE = {**StuBridge.NATIVE, DELETE: DELETE, SUPPORT: SUPPORT, DETACH: DETACH}
    _warm_commands = {DELETE, DETACH, RENAME, SUPPORT, "compile", "project-save"}

    def _run(self, command, **kw):
        _require(command in self._warm_commands or command in (
            self.STATE, "data-reference-read", "data-catalog", "device-catalog"),
            "在线删除禁止关闭或重开工程")
        try:
            receipt = super()._run(command, **kw)
            if command == DELETE:
                self._refusal(receipt)
            return receipt
        except RuntimeError:
            # A native rejection may also include precise reference locations.
            if command == DELETE and self.last_evidence:
                try:
                    r = json.loads((self.last_evidence / "stdout.json").read_bytes())
                except (OSError, ValueError):
                    r = None
                if isinstance(r, dict) and r.get("request_id") == self.last_evidence.name:
                    self._refusal(r)
            raise

    @staticmethod
    def _refusal(r):
        if (isinstance(r, dict) and r.get("status") == "preflight_refused"
                and r.get("write_attempted") is False and r.get("external_references")):
            hits = r["external_references"]
            _in_use("、".join(dict.fromkeys(str(e.get("name", "")) for e in hits if isinstance(e, dict))), hits)

    def _call(self, command, **options):
        result = super()._call(command, **options)
        _require(result.get("project_closed", False) is False and result.get("project_reopened", False) is False,
                 "在线会话发生关闭或重开，禁止重放")
        return result

    def catalogs_image(self, catalogs=None, *, clean=True):
        if catalogs is None:
            device = self._call("device-catalog", spec={"include_channels": True})
            data = self.data_catalog()
        else:
            device, data = catalogs
            self._identity(device, "device-catalog")
            self._identity(data, "data-catalog")
        image = self._decode_inventory(device, data, clean)
        target, = self._device_candidates(device["devices"])
        # The compact image omits sibling channel counts and native row indices.
        self.reuse_catalog = data["records"], device["devices"], target
        self.indices = {ch["tag_name"]: ch["ch_index"] for ch in target["channels"]}
        self.vectors = {ch["tag_name"]: ch["vector_index"] for ch in target["channels"]}
        _require(len(self.indices) == len(set(self.indices.values())) == len(image[0]), "通道路径或索引重复")
        # Vector offsets and native table positions can move after a delete.
        self.channel_fields = {ch["tag_name"]: {k: v for k, v in ch.items() if k not in ("ch_index", "vector_index")}
                               for ch in target["channels"]}
        self.dense_ids = all(r["native_id"] == r["index"] for r in data["records"])
        self.data_fields = {r["native_id"]: {k: v for k, v in r.items() if k != "index"} for r in data["records"]}
        return image


def connect(binding, row, root):
    writable(binding, required=True)
    _require(binding.hmi_platform == "mcgs_stu" and binding.hmi_mode == "online_stu", "需要在线 Stu 会话")
    bridge = _Delete.from_binding(binding, work_dir=root / "stu")
    bridge.pin(row["snapshot_sha256"])
    with _measure(row.setdefault("delete_times", {}), "capabilities_ms"):
        ready = ensure_delete_capability(bridge, root / "connections")
    if ready is not bridge:
        trace = current_scan()
        if trace:
            trace.preimage = trace.auto_route = trace.prefetched_catalogs = trace.ready = None
    row["delete_bridge"] = ready
    return ready.binding


def _verify_disk(reader, binding, sha, image, indices, ro, edits=(), *, compiled=False, order=(),
                 keep=None, evidence=None):
    from .driver_registry import stu_disk_binding
    offline = stu_disk_binding(binding)
    disk = reader.read_offline(offline, reference_names=[i.hmi_var_name for i in edits],
                               require_compiled_ids=compiled)
    receipt = disk.receipt
    if compiled:
        _require(receipt.get("channel_obj_ids_verified") is True and receipt.get("zero_dangling_channels") is True,
                 "磁盘通道编号未通过独立核验")
    _require(receipt["project_sha256"] == sha and type(receipt.get("table_count")) is int and receipt["table_count"] > 0
             and receipt.get("roundtrip_equal") is True, "Stu 表前像、设备归档或文件摘要不符")
    objects = {v.var_id: v for v in disk.variables}
    if order:
        _require(tuple(objects)[:len(order)] == tuple(order) and len(objects) == len(disk.variables),
                 "磁盘 ObjData 的原始行顺序或编号已改变")
    status = receipt.get("status_variable_id")
    user = []
    for ch in image[0]:
        if indices is not None and indices[ch[0]] == -2:
            _require(ch[2] == status, "通讯状态槽在设备目录和工程文件中不一致")
        else:
            user.append(ch)
    expected = (_identities(disk.channels), {i: (v.var_name, v.mcgs_kind, v.comment) for i, v in objects.items()})
    _require(_same_notes(expected, (user, image[1]), ro), "Stu 在线目录与磁盘 ObjData 或设备通道不一致")
    groups = defaultdict(list)
    for c in disk.channels:
        groups[c.hmi_var_id].append(c)
    for item in edits:
        old = item.old_tag
        ident, name = old.hmi_var_id, item.hmi_var_name
        var = objects.get(ident)
        ref = disk.reference_map.get(name.casefold())
        _require(var and not var.is_system and var.var_name == name and var.mcgs_kind == old.mcgs_kind
                 and ident != status and ref and not ref.get("is_system") and ref.get("project_sha256") == sha,
                 "待删变量身份或业务引用证据不符")
        preserving = (item.action in _REIMPORTS and item.new_tag.mcgs_kind == old.mcgs_kind
                      and (keep or {}).get(ident) == name)
        if ref.get("external_references") and not preserving:
            _in_use(name, ref["external_references"])
        _require(not any(ch.occupancy_only for ch in groups[ident]),
                 "其他 CPU 或归属未核实的通道仍占用该变量，禁止解绑或删除")
        linked = linked_channel_paths(var, groups[ident], manual=bool(preserving))
        if (item.action in _DELETES and (len(linked) > 1 or item.approved_channel_paths)
                and set(linked) != set(item.approved_channel_paths)):
            raise ValueError("共享变量当前绑定与获准退役路径不同，禁止整组删除")
        original = None
        if item.action != Action.ORPHAN_HMI_VARIABLE:
            original = next((c for c in groups[ident] if c.hmi_channel_path == old.hmi_channel_path), None)
            _require(original is not None, "待删通道与原绑定不一致")
            if item.action in _REIMPORTS and not preserving:
                approved = {i.old_tag.hmi_channel_path for i in edits
                            if i.action in _REIMPORTS and i.old_tag.hmi_var_id == ident}
                _require(set(linked) == approved, "改名或重建共享变量时仍有未选择的关联通道")
        if not preserving:
            validate_cleanup_references(var, original, ref, linked_paths=linked)
    if evidence is not None:
        evidence["table_count"] = receipt["table_count"]
    return disk.channels


def _guard_dense_ids(binding, image, ids, dense_ids):
    """This Stu build can compact ObjData IDs after a successful delete
    receipt without updating compiled S7Plus bindings. Only intervening
    deletes can shift a survivor in a contiguous ID sequence.
    """
    if binding.plc_platform != "tia_portal" or not ids or not dense_ids:
        return
    first = min(ids)
    shifted = [c[1] for c in image[0] if c[2] > first and c[2] not in ids]
    if shifted:
        raise ValueError(f"当前 McgsStu 在线删除中间变量可能导致 {shifted[0]} 等 {len(shifted)} 条通道绑定错位。"
                         "本次未删除，请先在 McgsStu 保存并关闭工程，再以离线模式重新对比同步。")


def _verify_memory(bridge, desired, fields, records, *, clean=True):
    actual = bridge.catalogs_image(clean=clean)
    if actual[1] != desired[1]:
        by_name = {r[0]: i for i, r in actual[1].items()}
        moved = [(v[0], ident, by_name[v[0]]) for ident, v in desired[1].items()
                 if v[0] in by_name and by_name[v[0]] != ident]
        if moved:
            name, old, new = moved[0]
            phase = "保存后" if clean else "F4 后、保存前"
            raise ValueError(f"{phase}发现 {len(moved)} 个变量编号改变（{name} 从 {old} 变为 {new}），"
                             "已停止后续操作，请核对独立备份，禁止重放。")
    _require(actual == desired and list(actual[1]) == list(desired[1])
             and bridge.data_fields == records and bridge.channel_fields == fields,
             "删除后完整目录与预期增量、其他设备或幸存变量 ID 不符，禁止重放")
    return actual


def _routes(extra, replacements):
    """Only same-kind, representable edits may retain their original object."""
    keep, rebuild = {}, []
    for item in extra:
        original = replacements.get(item.item_id)
        if not original:
            continue
        old = original.old_tag
        name = item.hmi_var_name
        if old.mcgs_kind != item.new_tag.mcgs_kind:
            reason = "实时库类型大类改变"
        elif name != old.hmi_var_name and not valid_name(name):
            reason = "新名称超过 256 个 UTF-16 单元或不符合原厂原地改名规则"
        else:
            _require(keep.setdefault(old.hmi_var_id, name) == name, "共享变量不能同时改成不同名称")
            continue
        rebuild.append(dict(item_id=item.item_id, old_name=old.hmi_var_name, name=name,
                            reason=reason, method="delete_and_reimport"))
    return keep, rebuild


def _rename_order(variables, targets, reserved):
    """Drain chains backwards. Break a cycle, including case-only, with one unused name."""
    names = {ident: v[0] for ident, v in variables.items()}
    used = {name.casefold(): ident for ident, name in names.items()}
    _require(len(used) == len(names) and len({n.casefold() for n in targets.values()}) == len(targets),
             "实时库变量重名，不能原地改名")
    blocked = set(used) | {n.casefold() for n in reserved} | {n.casefold() for n in targets.values()}
    pending = {ident: target for ident, target in targets.items() if names[ident] != target}
    _require(all(valid_name(n) and not protected_name(n)
                 and (n.casefold() not in used or used[n.casefold()] in pending) for n in pending.values()),
             "原地改名目标已被其他变量占用或不合法，请选择完整改名批次")
    waiting = {target.casefold(): ident for ident, target in pending.items()}
    ready = [ident for name, ident in waiting.items() if name not in used]
    result = []
    while pending:
        if ready:
            ident = ready.pop()
            target = pending.pop(ident)
        else:
            ident = next(iter(pending))
            target = "_McgsSync_" + uuid4().hex
            _require(target.casefold() not in blocked, "临时名冲突，请重新扫描")
            blocked.add(target.casefold())
        old = names[ident]
        if old.casefold() in waiting:
            ready.append(waiting[old.casefold()])
        names[ident] = target
        result.append((ident, old, target))
    return result


def _previews(items, dry):
    return [dict(McgsStuAdapter.to_operation(i, "cascade_rename"), accepted=True, dry_run=dry,
                 var_id=i.old_tag.hmi_var_id) for i in items]


def _restore_actions(details, replacements, modes):
    for detail in details:
        item = replacements.get(detail.get("item_id"))
        if item:
            detail.update(action=item.action.value, old_var_id=item.old_tag.hmi_var_id)
            if item.action == Action.RENAME_CANDIDATE:
                detail["rename_mode"] = modes.get(item.item_id, "cascade_rename")


def _verify_reimports(extra, replacements, tail, saved_rows, modes, reuse):
    if not replacements:
        return
    _require(tail.receipt.get("channel_obj_ids_verified") is True and tail.receipt.get("ids_reindexed") is False,
             "重新导入后的通道编号未通过 v2 保存核验")
    expected = {i.canonical_key: i for i in extra if i.item_id in replacements}
    disk = {c.hmi_channel_path: c for c in saved_rows}
    seen = set()
    for index, tag in enumerate(tail.upserts):
        approved = expected.get(tag.canonical_key)
        if not approved:
            continue
        source = replacements[approved.item_id]
        wanted = approved.new_tag
        row = disk.get(approved.native_channel_path)
        _require(row and tag.canonical_key not in seen and row.hmi_channel_path == tag.hmi_channel_path
                 and row.hmi_var_name == tag.hmi_var_name == approved.hmi_var_name
                 and row.hmi_var_id == tag.hmi_var_id and tag.access == wanted.access
                 and (tag.hmi_var_name not in reuse or tag.hmi_var_id == reuse[tag.hmi_var_name][0])
                 and row.mcgs_kind == tag.mcgs_kind == wanted.mcgs_kind
                 and row.canonical_type == tag.canonical_type == wanted.canonical_type
                 # G2 stores no separate STRING capacity in the channel.
                 and tag.string_length == wanted.string_length
                 and (row.string_length == tag.string_length or
                      tag.platform == "tia_portal" and row.string_length is None)
                 and (row.rw_dir == tag.rw_dir or tag.platform == "tia_portal"
                      and tag.access == "RO" and row.rw_dir == 0 and tag.rw_dir == 2)
                 and (not wanted.comment_available or
                      isinstance(row.comment, str) and normalize_comment(row.comment) == tag.comment == wanted.comment),
                 f"重导通道 {approved.native_channel_path} 的变量编号、类型、权限或注释与选点不符")
        seen.add(tag.canonical_key)
        tail.upserts[index] = replace(tag, alias_locked=source.alias_locked or source.old_tag.alias_locked)
    _require(seen == set(expected), "重导后的变量与审批范围不一致")
    _restore_actions(tail.details, replacements, modes)
    target_names = {i.item_id: i.hmi_var_name for i in extra}
    for detail in tail.details:
        source = replacements.get(detail.get("item_id"))
        if source:
            target = target_names[source.item_id]
            detail.update(variable_reused=target in reuse,
                          replacement_method="rebind_in_place" if target in reuse else "delete_and_reimport")


def deletion_executor(binding, selected, row, root, tail_factory, *, modes=None):
    """One approval, one ledger rollback. A saved delete is the tail's new preimage."""
    check_selection(selected)
    modes = modes or {}
    items = [i for i in selected if i.action in _HOT_REMOVALS]
    replacements = {i.item_id: i for i in selected if i.action in _REIMPORTS}
    extra = [_reimport(binding, i, modes) if i.item_id in replacements else i
             for i in selected if i.action not in _DELETES]
    _require(items, "没有选中需删除的变量")
    if "delete_bridge" not in row:
        binding = connect(binding, row, root)
    bridge = row["delete_bridge"]
    _require(bridge.binding == binding, "删除预检使用的连接已变化")
    project = Path(bridge.project)
    sha = row["snapshot_sha256"]
    times = row["delete_times"]
    reader = McgsStuCleanupBridge(work_root=root / "stu", warm_read=True)
    ro = _native_ro(binding, [*row.get("current_mappings", ()), *row.get("context", {}).get("adoptable", ()),
                               *(i.old_tag for i in items)])
    variables = []
    seen = set()
    for item in items:
        var = dict(name=item.hmi_var_name, native_id=item.old_tag.hmi_var_id)
        identity = (var["name"], var["native_id"])
        if identity not in seen:
            variables.append(var)
            seen.add(identity)
    keep, fallback = _routes(extra, replacements)
    selected_ids = {v["native_id"] for v in variables}
    remove = [v for v in variables if v["native_id"] not in keep]
    ids = selected_ids - keep.keys()
    names = {v["name"].casefold() for v in remove}
    additions = [i for i in extra if i.action == Action.ADD]
    if len({i.hmi_var_name.casefold() for i in additions}) != len(additions):
        from .mcgs_stu_bridge import _approved_aliases
        _approved_aliases(binding, additions)
    _require(not {i.hmi_var_name.casefold() for i in additions}.intersection(
        i.hmi_var_name.casefold() for i in extra if i.action == Action.UPDATE_METADATA),
        "在线新增与注释更新不得覆盖同一对象")
    for i in extra:
        if i.hmi_var_name.casefold() in names:
            source = replacements.get(i.item_id)
            _require(source and source.old_tag.hmi_var_name.casefold() == i.hmi_var_name.casefold(),
                     "不能删除并同时复用其他实时库变量名")
    retained = {v["native_id"] for v in variables if keep.get(v["native_id"]) == v["name"]}
    detach_paths = {(r.old_tag.hmi_var_id, r.old_tag.hmi_channel_path)
                    for r in replacements.values() if r.old_tag.hmi_var_id in keep}
    _require(len(detach_paths) == len(replacements) - len(fallback)
             and all(i.old_tag.hmi_var_id not in keep for i in items if i.action in _DELETES)
             and all(replacements[r["item_id"]].old_tag.hmi_var_id not in keep for r in fallback),
             "同一通道重复重导或同时删除与保留同一对象")
    _require(len({i.new_tag.normalized_key for i in extra if i.new_tag}) == len(extra),
             "待导入变量重复或缺少 PLC 选点")
    preview = None
    attempted = False

    def target_binding():
        path = getattr(bridge, "_target_path", None)
        if not path or (binding.hmi_options.get("full_path") == list(path) and binding.hmi_device == bridge.device):
            return binding
        return replace(binding, hmi_device=bridge.device, hmi_options=dict(binding.hmi_options, full_path=list(path)))

    def check_removed_paths(response):
        path = getattr(bridge, "_target_path", None)
        if path:
            _require((response.get("op") != DETACH or response.get("full_path") == list(path))
                     and all(ch.get("full_path") == list(path) for ch in response["removed_channels"]),
                     "移除回执的设备父路径不符，禁止保存和重放")

    def verify_detach(image):
        if not keep:
            return
        # Project only the approved detach. No sibling or surviving channel
        # may still own an object that the import worker must find unbound.
        _require({(c[2], c[0]) for c in image[0] if c[2] in keep} == detach_paths,
                 "共享变量仍有未选择的绑定或原通道已变化，禁止部分重导")
        from .stu_python import check_reuse
        records, devices, target = bridge.reuse_catalog
        reuse = {name: (ident, index, kind) for index, (ident, (name, kind, _)) in enumerate(image[1].items())
                 if ident in keep}
        kinds = {r.old_tag.hmi_var_name: r.new_tag.mcgs_kind for r in replacements.values()}
        try:
            check_reuse(reuse, records, kinds, devices, target=target, detaching=detach_paths)
        except RuntimeError as error:
            raise ValueError(str(error)) from error

    def prepare():
        trace = current_scan()
        cached = None
        if trace and trace.auto_route and trace.preimage:
            origin, cached = trace.preimage
            _require(origin == binding, "删除前设备或连接变化，请重新扫描")
        bridge.pin(sha)
        if cached is None and not row.get("immediate_delete"):
            bridge.ready(sha)
        image = bridge.catalogs_image(cached)
        verify_detach(image)
        channels = [ch for ch in image[0] if ch[2] in ids or (ch[2], ch[0]) in detach_paths]
        validate_targets(variables, channels, bridge.device, inventory=image, channel_indices=bridge.indices)
        _require(not selected_ids.intersection(getattr(bridge, "protected_ids", ())), "系统变量或状态槽不可删除或改绑")
        _verify_disk(reader, target_binding(), sha, image, bridge.indices, ro, items,
                     order=image[1] if keep else (), keep=keep)
        if cached is None:
            for v in variables:
                ident, name = v["native_id"], v["name"]
                proof = bridge.references(var_id=ident, name=name, native_type=image[1][ident][1])
                device, unique = bridge._reference_device
                hits = business_edges(proof, device, name, verified_binding=any(c[2] == ident for c in channels),
                                      unique_leaf=unique)
                if hits and keep.get(ident) != name:
                    _in_use(name, hits)
        if not is_verified_v2(bridge):
            _guard_dense_ids(binding, image, ids, bridge.dense_ids)
            raise ValueError("未核实 v2 在线桥，无法安全删除或替换变量，工程保持打开")
        occupied = {v[0].casefold(): ident for ident, v in image[1].items()}
        for i in extra:
            if i.action == Action.ADD and i.hmi_var_name.casefold() in occupied:
                owner = occupied[i.hmi_var_name.casefold()]
                source = replacements.get(i.item_id)
                _require(source and (owner == source.old_tag.hmi_var_id or
                                     owner in keep and source.old_tag.hmi_var_id in keep),
                         "重导目标与已有实时库变量重名")
        operations = _rename_order(image[1], keep, [i.hmi_var_name for i in extra])
        _require(not operations or getattr(bridge, "rename_available", False),
                 "当前在线桥不支持原地改名，尚未移除设备通道")
        bridge.pin(sha)
        return image, channels, operations

    def submit(*, dry_run=True, backup=None):
        nonlocal preview, attempted
        _require(type(dry_run) is bool and not attempted, "在线删除已提交，禁止重放")
        info = dict(execution_mode=mode_of(binding), requires_clean_reopen=False, project_closed=False,
                    project_reopened=False, dry_run=dry_run, native_compile_verified=False, committed=False,
                    simulated=False, preflight_passed=True, project_sha256=sha, run_id=row["run_id"],
                    mixed_batch=bool(extra), timings_ms=times, reused_variable_count=len(keep),
                    rebuilt_variable_count=len(fallback), rebuilt_variables=fallback)
        result = RealExecution([], [], [], _previews([i for i in items if i.action in _DELETES], dry_run), info)
        if dry_run:
            preview = None
            with _measure(times, "delete_check_ms"):
                before, channels, operations = prepare()
                if extra:
                    # Force a full 04 before the first save, even on an immediate
                    # watcher run. Never defer ADD validation until after delete.
                    trace = current_scan()
                    if trace:
                        trace.auto_route = None
                    pending = tail_factory(target_binding(), extra, dict(row, retiring_channels=tuple(channels)))(dry_run=True)
                    _require(pending.accepted_ids == {i.item_id for i in extra}
                             and pending.receipt.get("preflight_passed", True) is True, "混合批次后续操作预检未通过")
                    _restore_actions(pending.details, replacements, modes)
                    result.details.extend(pending.details)
                preview = before, channels, bridge.indices, bridge.channel_fields, bridge.data_fields, operations
            return result
        _require(preview is not None, "请先完成在线删除只读预检")
        before, channels, indices, fields, records, operations = preview
        paths = {c[0] for c in channels}
        _check_backup(project, sha, backup, online=True)
        bridge.ready(sha)
        verify_detach(_verify_memory(bridge, before, fields, records))
        _require(bridge.indices == indices, "删除预检后设备索引改变")
        bridge.pin(sha)
        _require(is_verified_v2(bridge), "写前 v2 在线桥或双端技能已变化，请重新扫描")
        attempted = True
        versions = {backup["bak_sha256"], sha}

        def check_version(digest):
            bridge.pin(digest)
            verify_snapshot(project, sha, backup)
            _require(sidecar_digest(project) in versions, "Stu 保存后 .bak 不是已验证的工程镜像")

        def save_stage(source_sha, expected, remaining, kept, *, prefix="", data=False):
            """Never allow a channel-only save to change ObjData, even on v2."""
            with _measure(times, prefix + "compile_ms"):
                bridge.pin(source_sha)
                bridge.compile()
                bridge.pin(source_sha)
                _verify_memory(bridge, expected, kept, remaining, clean=False)
            with _measure(times, prefix + "save_ms"):
                check_version(source_sha)
                saved = bridge._call("project-save", spec=dict(save_device=True, save_data=data, force=False))
                bridge._check_save(saved, data=data)
                _require(not verify_save(saved) or data, "仅修改通道时变量编号发生改变")
                digest = _sha(project)
                _require(digest != source_sha or prefix == "rename_", "未确认通道修改已保存")
            with _measure(times, prefix + "readback_ms"):
                bridge.pin(digest)
                image = bridge.catalogs_image()
                changes = remap_image(saved, expected, remaining, image, bridge.data_fields)
                _require(bridge.channel_fields == kept, "保存后未选通道内容改变")
                after_ro = {(p, n, changes.get(i, i), k) for p, n, i, k in saved_ro}
                result.channels = _verify_disk(reader, target_binding(), digest, image, bridge.indices, after_ro,
                                               compiled=True, order=image[1] if keep else (), evidence=info)
                versions.add(digest)
                check_version(digest)
                return digest, saved, image, changes, after_ro

        try:
            final, save, actual, moved = sha, {}, before, {}
            saved_ro = {edge for edge in ro if edge[2] not in ids}
            if remove:
                # Actual removals must complete (including compaction) before
                # computing any native index for the surviving objects.
                removed = [c for c in channels if c[2] in ids]
                with _measure(times, "delete_ms"):
                    opts = dict(variables=remove, delete_bound_channels=True, force_referenced=False, save=False)
                    response = bridge._call(DELETE, spec=opts)
                    validate_delete(response, remove, removed, bridge.device,
                                    inventory=before, channel_indices=indices, vectors=getattr(bridge, "vectors", None),
                                    full_path=bridge._reference_device[0], unique_leaf=bridge._reference_device[1])
                    check_removed_paths(response)
                expected = ([c for c in before[0] if c[2] not in ids],
                            {i: r for i, r in before[1].items() if i not in ids}, before[2])
                records = {i: r for i, r in records.items() if i not in ids}
                kept = {c[0]: fields[c[0]] for c in expected[0]}
                final, save, actual, moved, saved_ro = save_stage(sha, expected, records, kept, data=True)

            reuse = {}
            if keep:
                positions = {ident: pos for pos, ident in enumerate(actual[1])}
                targets = {moved.get(ident, ident): name for ident, name in keep.items()}
                chosen = {(moved.get(ident, ident), path) for ident, path in detach_paths}
                detached = [c for c in actual[0] if (c[2], c[0]) in chosen]
                _require(len(detached) == len(chosen) and {c[2] for c in detached} == targets.keys(),
                         "原地重绑未能精确定位原通道")
                with _measure(times, "detach_ms"):
                    check_version(final)
                    target = bridge._native_target()
                    response = bridge._call(DETACH, spec=dict(target, channels=[c[0] for c in detached], save=False))
                    validate_detach(response, bridge.device, detached, bridge.indices, actual,
                                    retained={moved.get(i, i) for i in retained}, vectors=getattr(bridge, "vectors", None))
                    check_removed_paths(response)
                expected = [c for c in actual[0] if (c[2], c[0]) not in chosen], actual[1], actual[2]
                kept = {c[0]: bridge.channel_fields[c[0]] for c in expected[0]}
                saved_ro = {edge for edge in saved_ro if (edge[2], edge[0]) not in chosen}
                final, _, actual, _, saved_ro = save_stage(
                    final, expected, bridge.data_fields, kept, prefix="detach_")
                if operations:
                    values, records = dict(actual[1]), dict(bridge.data_fields)
                    with _measure(times, "rename_ms"):
                        for previous, old, new in operations:
                            ident = moved.get(previous, previous)
                            name, kind, note = values[ident]
                            _require(name == old, "原地改名前实时库变量名不符")
                            check_version(final)
                            rename_one(bridge, old_name=old, new_name=new, native_id=ident,
                                       index=positions[ident], kind=kind)
                            digest = _sha(project)
                            _require(digest != final, "原厂改名未产生可核验的保存版本")
                            final = digest
                            versions.add(final)
                            check_version(final)
                            values[ident] = new, kind, note
                            records[ident] = dict(records[ident], name=new)
                    expected = actual[0], values, actual[2]
                    _verify_memory(bridge, expected, kept, records)
                    final, _, actual, _, saved_ro = save_stage(final, expected, records, kept, prefix="rename_")
                for ident, target in targets.items():
                    name, kind, _ = actual[1][ident]
                    _require(name == target, "原地重绑目标名与实时库不符")
                    reuse[name] = ident, positions[ident], kind
            remaining = bridge.data_fields
            result.removed = [i.old_tag.canonical_key for i in items if i.old_tag.canonical_key]
            tracked = row.get("current_mappings", ())
            refreshed = refresh_mappings(tracked, result.channels, moved)
            if extra:
                # Never reuse the pre-delete scan's device/data catalogues.
                trace = current_scan()
                if trace:
                    trace.auto_route = trace.preimage = trace.prefetched_catalogs = trace.ready = None
                    trace.driver = None
                refreshed_by_key = {t.normalized_key: t for t in refreshed}
                step = dict(row, snapshot_sha256=final, rebind_targets=dict(reuse), current_mappings=[
                    refreshed_by_key.get(t.normalized_key, t) for t in tracked if t.hmi_var_id not in ids and (t.hmi_var_id, t.hmi_channel_path) not in detach_paths])
                follow = tail_factory(target_binding(), refresh_metadata(extra, moved, actual[1]), step)
                accepted = {i.item_id for i in extra}
                _require(follow(dry_run=True).accepted_ids == accepted, "删除后新增或注释预检未通过")
                checkpoint = create_backup(project, Path(backup["manifest_path"]).parent / "steps",
                                           backup_id="backup_after_delete")
                _require(checkpoint["source_sha256"] == final and checkpoint["bak_sha256"] in versions,
                         "通道处理后工程或 .bak 已变化")
                check_version(final)
                tail = follow(dry_run=False, backup=checkpoint)
                _require(tail.accepted_ids == accepted and tail.receipt.get("native_compile_verified") is True
                         and tail.receipt.get("committed") is True and tail.receipt.get("errors") == 0
                         and tail.receipt.get("project_closed", False) is False
                         and tail.receipt.get("project_reopened", False) is False, "混合提交后续保存未验证")
                final = tail.receipt["project_sha256"]
                bridge.pin(final)
                objects = dict(actual[1])
                for t in tail.upserts:
                    objects[t.hmi_var_id] = t.hmi_var_name, t.mcgs_kind, t.comment
                retained_names = {i.hmi_var_name.casefold() for i in extra if i.item_id in replacements}
                created = len({i.hmi_var_name.casefold() for i in extra if i.action == Action.ADD}) - len(reuse)
                _require(len(objects) == len(remaining) + created
                         and (names - retained_names).isdisjoint(v[0].casefold() for v in objects.values()),
                         "混合批次变量增量或删除结果不符")
                final_rows = tail.channels
                saved_rows = _verify_disk(reader, target_binding(), final, (_identities(final_rows), objects), None,
                                          saved_ro | _native_ro(binding, tail.upserts), compiled=True,
                                          order=actual[1] if keep else (), evidence=info)
                _verify_reimports(extra, replacements, tail, saved_rows, modes, reuse)
                bak = sidecar_digest(project)
                if bak not in (backup["bak_sha256"], sha, checkpoint["source_sha256"], final):
                    _require(bak in versions or bak in checkpoint.get("comment_versions", ()),
                             "保存后的 .bak 缺少已验证的中间版本")
                    copy = create_backup(project, Path(checkpoint["manifest_path"]).parent.parent,
                                         backup_id="backup_after_comments")
                    _require(copy["source_sha256"] == final and copy["bak_sha256"] == bak,
                             "混合批次完成后工程或 .bak 发生变化")
                verify_snapshot(project, sha, backup)
                bridge.pin(final)
                result.details.extend(tail.details)
                result.upserts.extend(tail.upserts)
                result.channels = final_rows
                info.update(tail.receipt)
            updated = {t.normalized_key for t in result.upserts}
            result.upserts.extend(t for t in refreshed if t.normalized_key not in updated)
            info.update(channel_obj_ids_verified=True, ids_reindexed=bool(moved),
                        reindexed_variable_count=len(moved), refreshed_mapping_count=len(refreshed),
                        reimported_count=len(replacements),
                        reused_variable_count=len(reuse), rebuilt_variables=fallback,
                        rebuilt_variable_count=len(fallback), detached_channel_count=len(detach_paths),
                        inplace_rename_count=sum(before[1][k][0] != v for k, v in keep.items()),
                        inplace_rename_steps=len(operations),
                        preserved_variables=[dict(name=n, native_id=i, index=pos, native_type=k)
                                             for n, (i, pos, k) in reuse.items()],
                        post_save_compile_ran=save.get("post_save_compile_ran", False),
                        post_save_compile_verified=save.get("post_save_compile_verified", False),
                        post_save_compile_errors=save.get("post_save_compile_errors"))
            info.update(source_sha256=sha, project_sha256=final, backup_id=backup["backup_id"],
                        native_compile_verified=True, committed=True, errors=0, timings_ms=times,
                        channel_count=len(result.channels), variable_count=len(remaining) + len({
                            i.hmi_var_name.casefold() for i in extra if i.action == Action.ADD}) - len(reuse),
                        deleted_variable_count=len(remove),
                        deleted_channel_count=len(channels), removed_var_ids=sorted(ids),
                        removed_var_names=[v["name"] for v in remove], removed_paths=sorted(paths),
                        references_rechecked=True, survivor_ids_verified=True, survivor_channel_identity_verified=True,
                        remaining_device_edges=0, zero_dangling_channels=True, dangling_channel_count=0,
                        catalog_readback=True, independent_readback=True)
            return result
        except Exception as exc:
            raise RuntimeError(f"Stu 在线删除或原地重绑未通过核验，禁止重放。请核对备份 {backup['backup_id']} "
                               f"及原请求 {bridge.last_evidence}。{exc}") from exc

    return submit
