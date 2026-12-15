"""Explicit test-only catalogue doubles for transactional engine tests.

All files are private to a test engine's temporary state directory. No
production import, editor discovery or MCGS project handling occurs here.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from engine.adapters.hmi.base import Execution, HmiCapabilities, IHmiTargetAdapter
from engine.adapters.hmi.mcgs_stu import McgsStuAdapter, _add_name
from engine.core.hmi_reference_scanner import VariableReferenceReport
from engine.core.reconciler import (HmiVariableRecord, _as_channel, cascade_target, linked_channel_paths,
                                    business_scanned, validate_cleanup_references)
from engine.core.rollback import restore_backup
from engine.ir.models import BindingConfig, DiffAction, HmiChannelSnapshot, encode


@dataclass
class FakeExecution(Execution):
    """Postimage of one simulated operation batch, including unbound ObjData."""
    variables: list[HmiVariableRecord]
    reference_map: dict[str, VariableReferenceReport]
    source_sha256: str | None
    source_path: str
    receipt: dict = field(default_factory=dict)


def _channel_key(ch):
    return (ch.canonical_key or ch.symbolic_path or ch.hmi_channel_path).casefold()


def _matches_preimage(item, current, variable):
    old = item.old_tag
    if item.action == DiffAction.ADD:
        return old is None
    if (not old or not variable or type(old.hmi_var_id) is not int
            or old.hmi_var_name != variable.var_name or old.mcgs_kind != variable.mcgs_kind
            or item.hmi_var_name and item.hmi_var_name != variable.var_name
            or item.hmi_var_id is not None and item.hmi_var_id != variable.var_id):
        return False
    if item.action == DiffAction.ORPHAN_HMI_VARIABLE and current is None:
        return True
    return (current is not None and current.hmi_var_id == variable.var_id
            and current.hmi_var_name == variable.var_name and current.mcgs_kind == variable.mcgs_kind
            and (not old.hmi_channel_path or old.hmi_channel_path == (
                current.hmi_channel_path or current.symbolic_path)))


def _bindings(channels, variables):
    # A broken edge blocks cleanup for both the claimed ID and the claimed name.
    names = {v.var_name.casefold(): v.var_id for v in variables}
    bound = defaultdict(list)
    for ch in channels:
        for ident in {ch.hmi_var_id, names.get(ch.hmi_var_name.casefold())} - {None}:
            bound[ident].append(ch)
    return bound


def _linked_paths(var, peers, manual):
    """Both ID and name must resolve to the same verified row on every edge."""
    if not manual and any(peer.references not in ([], ()) for peer in peers):
        raise ValueError("关联设备通道存在业务引用或缺少完整引用证据")
    paths = linked_channel_paths(var, peers, manual=manual)
    if len({p.casefold() for p in paths}) != len(paths):
        raise ValueError("关联设备通道路径重复，无法安全删除")
    return paths


def _check_no_dangling(channels, variables):
    by_id = {v.var_id: v.var_name.casefold() for v in variables}
    for channel in channels:
        if channel.hmi_var_id is None and not channel.hmi_var_name:
            continue
        if (type(channel.hmi_var_id) is not int
                or by_id.get(channel.hmi_var_id) != channel.hmi_var_name.casefold()):
            raise ValueError(f"发现悬空设备通道 {channel.hmi_channel_path or channel.symbolic_path}，"
                             f"无法核实实时库变量 {channel.hmi_var_name}")


def _check_rename(item, var, channel, ref, mode, manual):
    if (item.execution_tier not in ("auto_apply", "require_confirm") or not ref or not ref.device_channels
            or not manual and (item.hmi_references is None or channel.references is None or not business_scanned(ref))):
        raise ValueError("改名缺少完整引用扫描")
    if mode == "cascade_rename":
        if item.cleanup_mode == "cascade_conflict":
            raise ValueError(item.reason or "改名目标冲突，请先核实目标变量名")
        if not manual and (item.blocked_by_references or item.hmi_references or channel.references or ref.external_references):
            raise ValueError("变量存在业务引用，请切换在线级联改名或先处理引用，也可明确选择保留别名")
    else:
        # Keeping the ObjData name preserves business consumers. Do not
        # relax identity, system-variable, coverage or binding checks.
        ref = replace(ref, external_references=())
        channel = replace(channel, references=[])
    validate_cleanup_references(var, channel, ref, bound_channels=[channel.hmi_channel_path or channel.symbolic_path],
                                manual=manual)


def _legacy_catalog(channels):
    """The original simulator represented only channels and their references."""
    groups = defaultdict(list)
    for ch in channels:
        if type(ch.hmi_var_id) is int and ch.hmi_var_name and type(ch.mcgs_kind) is int:
            groups[ch.hmi_var_id].append(ch)
    variables, refs = [], {}
    for ident, group in groups.items():
        first = group[0]
        paths = tuple(c.hmi_channel_path or c.symbolic_path for c in group)
        var = HmiVariableRecord(first.hmi_var_name, ident, first.mcgs_kind,
                                first.comment or "", bound_channels=paths)
        variables.append(var)
        if all(isinstance(c.references, list) for c in group):
            external = tuple(r for c in group for r in c.references)
            refs[var.var_name.casefold()] = VariableReferenceReport(
                var.var_name, ident, False, paths, external, True)
        else:
            refs[var.var_name.casefold()] = VariableReferenceReport(
                var.var_name, ident, False, paths, (), False, ("未覆盖业务字段",))
    return variables, refs


def _catalog(channels, variables, reference_map):
    """Validate both catalogues. Missing evidence never becomes a clean scan."""
    if len({_channel_key(c) for c in channels}) != len(channels):
        raise ValueError("快照包含重复通道")
    if variables is None:
        variables, legacy = _legacy_catalog(channels)
        if reference_map is None:
            reference_map = legacy
    rows = [HmiVariableRecord.from_dict(v) if isinstance(v, dict) else v for v in variables]
    by_name = {v.var_name.casefold(): v for v in rows}
    if len({v.var_id for v in rows}) != len(rows) or len(by_name) != len(rows):
        raise ValueError("仿真 ObjData 的名称或 ID 重复")
    reports = {}
    for name, entry in (reference_map or {}).items():
        key = name.casefold()
        if key in reports:
            raise ValueError("仿真引用清单重名")
        data = entry if isinstance(entry, dict) else getattr(entry, "__dict__", {})
        var = by_name.get(key)
        if (not var or data.get("var_name") != var.var_name or type(data.get("var_id")) is not int
                or data["var_id"] != var.var_id or type(data.get("is_system")) is not bool
                or type(data.get("scan_complete")) is not bool
                or any(not isinstance(data.get(k), (list, tuple)) for k in (
                    "device_channels", "external_references", "uncovered_areas"))):
            continue
        reports[key] = VariableReferenceReport(
            var.var_name, var.var_id, data["is_system"], tuple(data["device_channels"]),
            tuple(data["external_references"]), data["scan_complete"], tuple(data["uncovered_areas"]))
    return rows, reports


class FakeStuAdapter(IHmiTargetAdapter):
    capabilities = HmiCapabilities("mcgs_stu", add=True, update=True, change_path=True,
                                   delete=True, reference_scan=True, cascade_rename=True)
    schema = "test-stu/v1"
    suffix = ".MCS"
    to_operation = staticmethod(McgsStuAdapter.to_operation)

    def __init__(self, state_dir):
        self.state_dir = Path(state_dir).resolve()

    def path(self, binding: BindingConfig) -> Path:
        # Route a copy of each binding to its own private test file. Neither
        # the registered HMI path nor any other external path can be written.
        key = hashlib.sha256(encode([binding.binding_id, binding.created_at, binding.hmi_platform,
                                     binding.hmi_device]).encode()).hexdigest()
        target = self.state_dir / key / ("fake" + self.suffix)
        if target.resolve() != target:
            raise ValueError("测试目录不能包含链接")
        return target

    def snapshot(self, binding, *, raw_root=None):
        return self.snapshot_full(binding)[0]

    def snapshot_full(self, binding, *, raw_root=None):
        """Return simulated channels, all ObjData rows, and case-folded scan evidence."""
        path = self.path(binding)
        if not path.exists():
            return [], [], {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["schema"] != self.schema or data["binding_id"] != binding.binding_id:
            raise ValueError("仿真快照归属不符")
        channels = [_as_channel({"references": None, **row}) for row in data["channels"]]
        if ("variables" in data or "reference_map" in data or "catalog_version" in data) and (
                data.get("catalog_version", 1) != 1 or not isinstance(data.get("variables"), list)):
            raise ValueError("仿真 ObjData 目录无效")
        variables, refs = _catalog(channels, data.get("variables"), data.get("reference_map"))
        for ch in channels:
            ref = refs.get(ch.hmi_var_name.casefold())
            if ref and ref.external_references and ch.references is not None:
                ch.references = list(ch.references)
                ch.references.extend(r for r in ref.external_references if r not in ch.references)
            elif not ch.references and not business_scanned(ref):
                ch.references = None
        return channels, variables, refs

    def fingerprint(self, binding):
        path = self.path(binding)
        if not path.exists():
            return None
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    def store(self, binding, channels, variables=None, reference_map=None):
        """Atomically seed or replace a simulation. Full inventories need explicit evidence."""
        channels = list(channels)
        rows, refs = _catalog(channels, variables, reference_map)
        path = self.path(binding)
        if variables is None and path.exists():
            # A legacy channels-only edit does not own internal variables.
            before, prior, known = self.snapshot_full(binding)
            occupied = {c.hmi_var_id for c in before}
            protected = {v.var_id for v in prior if v.is_system or (
                v.var_name.casefold() in known and known[v.var_name.casefold()].is_system)}
            rows = [replace(v, is_system=True) if v.var_id in protected else v for v in rows]
            for v in prior:
                if v.var_id not in occupied:
                    rows.append(v)
                    key = v.var_name.casefold()
                    if key in known:
                        refs[key] = known[key]
            rows, refs = _catalog(channels, rows, refs)
        path.parent.mkdir(parents=True, exist_ok=True)
        content = encode(dict(schema=self.schema, catalog_version=1, binding_id=binding.binding_id,
                              channels=[vars(c) for c in channels],
                              variables=[vars(v) for v in rows],
                              reference_map={k: vars(r) for k, r in refs.items()})).encode()
        with NamedTemporaryFile(dir=path.parent, delete=False) as f:
            temp = Path(f.name)
            try:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            except BaseException:
                f.close()
                temp.unlink(missing_ok=True)
                raise
        try:
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
        if self.fingerprint(binding) != hashlib.sha256(content).hexdigest():
            raise RuntimeError("仿真快照回读校验失败")

    def persist(self, binding, execution: FakeExecution):
        """Commit the exact preflight result. Allow initial creation of an empty backup source."""
        if (not isinstance(execution, FakeExecution)
                or str(self.path(binding)) != execution.source_path):
            raise ValueError("仅可提交仿真执行结果")
        if self.fingerprint(binding) != execution.source_sha256:
            if execution.source_sha256 is not None or self.snapshot_full(binding) != ([], [], {}):
                raise ValueError("仿真快照已变化，请重新扫描")
        if execution.accepted_ids:
            _check_no_dangling(execution.channels, execution.variables)
            self.store(binding, execution.channels, execution.variables, execution.reference_map)
            channels, variables, _ = self.snapshot_full(binding)
            _check_no_dangling(channels, variables)

    def read_references(self, channel):
        if channel.references is None:
            raise ValueError("缺少完整引用扫描结果")
        return list(channel.references)

    def execute(self, binding, items, *, rename_modes=None, dry_run=True,
                raw_root=None, expected_sha256=None, backup=None, run_id=None, manual_item_ids=frozenset()):
        if type(dry_run) is not bool:
            raise ValueError("dry_run 必须为布尔值")
        source_sha = self.fingerprint(binding)
        snapshot, rows, reports = self.snapshot_full(binding)
        if ((expected_sha256 is not None and source_sha != expected_sha256)
                or self.fingerprint(binding) != source_sha):
            raise ValueError("仿真快照已变化，请重新扫描")
        rename_modes = rename_modes or {}
        channels = {_channel_key(c): c for c in snapshot}
        path_owners = {(c.hmi_channel_path or c.symbolic_path).casefold(): k for k, c in channels.items()}
        variables = {v.var_id: v for v in rows}
        reserved = {v.var_name.casefold() for v in rows} | {c.hmi_var_name.casefold() for c in snapshot}
        bound = _bindings(snapshot, rows)
        removed_keys = set()
        deleted = {}
        next_id = max([0, *variables, *(c.hmi_var_id or 0 for c in snapshot)]) + 1
        result = FakeExecution([], [], [], [], [], reports, source_sha, str(self.path(binding)))
        # Check against the complete preimage, even after projecting a deletion.
        # Do not let an earlier edit make a shared variable appear unused.
        order = {DiffAction.DELETE: 0, DiffAction.VISIBILITY_REVOKED: 0,
                 DiffAction.ORPHAN_HMI_VARIABLE: 1, DiffAction.RENAME_CANDIDATE: 2, DiffAction.ADD: 4}
        selected = sorted(items, key=lambda item: order.get(item.action, 3))
        if len({i.item_id for i in selected}) != len(selected):
            raise ValueError("选中项 ID 重复")
        for item in selected:
            manual = item.item_id in manual_item_ids
            mode = rename_modes.get(item.item_id, "cascade_rename")
            if mode not in ("keep_hmi_alias", "cascade_rename"):
                raise ValueError("未知重命名模式")
            detail = self.to_operation(item, mode)
            detail.update(accepted=False, test_double=True, dry_run=dry_run)
            result.details.append(detail)
            old = item.old_tag
            source = old.normalized_key if old else None
            if old and source not in channels and item.action != DiffAction.ORPHAN_HMI_VARIABLE:
                candidate = path_owners.get((old.hmi_channel_path or old.symbolic_path).casefold())
                if candidate is not None and not channels[candidate].canonical_key:
                    source = candidate
            current = channels.get(source)
            orphan = item.action == DiffAction.ORPHAN_HMI_VARIABLE
            cleanup = orphan or item.action in (DiffAction.DELETE, DiffAction.VISIBILITY_REVOKED)
            var = variables.get(old.hmi_var_id) if old else None
            # Multiple selections may describe the same ObjData row. Verify
            # each selection against the original graph, but remove it once.
            if cleanup and old and old.hmi_var_id in deleted:
                var, ref = deleted[old.hmi_var_id]
                current = None if orphan else next((c for c in bound[var.var_id]
                                                   if _channel_key(c) == source), None)
            elif cleanup and var:
                ref = reports.get(var.var_name.casefold())
            if item.action == DiffAction.CONFLICT_HMI_DRIFT:
                detail["reason"] = "HMI 绑定与基线冲突，请先核对通道和别名后重新扫描"
                continue
            if not _matches_preimage(item, current, var):
                detail["reason"] = "HMI 前像已变化，请重新扫描"
                continue
            if cleanup:
                detail["requires_reference_check"] = True
                detail["hmi_references"] = (current.references if current else
                                            list(ref.external_references) if ref else None)
                peers = bound[var.var_id]
                expected_mode = "delete_channel_and_variable" if peers else "delete_variable"
                try:
                    if (item.execution_tier not in ("auto_apply", "require_confirm")
                            or not manual and (item.blocked_by_references or item.hmi_references not in ([], ()))
                            or (item.cleanup_mode not in ("", expected_mode)
                                and not (manual and item.cleanup_mode == "review_only")
                                and not (orphan and item.cleanup_mode == "delete_variable"))):
                        raise ValueError("删除依据不完整、存在业务引用或未获确认")
                    linked = _linked_paths(var, peers, manual)
                    if linked and (not ref or not ref.device_channels):
                        raise ValueError("缺少关联设备通道的完整引用清单")
                    validate_cleanup_references(var, current, ref, bound_channels=linked, linked_paths=linked, manual=manual)
                except ValueError as exc:
                    detail["reason"] = f"{exc}，已拦截"
                    continue
                if var.var_id not in deleted:
                    deleted[var.var_id] = var, ref
                    for peer, path in zip(peers, linked):
                        path_owners.pop(path.casefold(), None)
                        del channels[_channel_key(peer)]
                        key = peer.canonical_key or peer.symbolic_path
                        if key and key.casefold() not in removed_keys:
                            result.removed.append(key)
                            removed_keys.add(key.casefold())
                    del variables[var.var_id]
                    del reports[var.var_name.casefold()]
                else:
                    detail["coalesced"] = True
                    linked = []  # Already counted in the first selection.
                if not orphan and old.canonical_key and old.normalized_key not in removed_keys:
                    result.removed.append(old.canonical_key)
                    removed_keys.add(old.normalized_key)
                detail.update(accepted=True, var_id=var.var_id, var_name=var.var_name,
                              cleanup_mode=expected_mode, references_rechecked=True,
                              deleted_channel_count=len(linked), deleted_channel_paths=linked)
                continue
            tag = item.new_tag
            if (not tag or type(tag.mcgs_kind) is not int or tag.mcgs_kind not in (1, 2, 3)
                    or not tag.normalized_key or tag.access not in ("RO", "WO", "RW")
                    or tag.eligibility != "eligible" or tag.external_visible is False
                    or tag.external_accessible is False):
                detail["reason"] = "目标变量不可同步"
                continue
            if old and item.action != DiffAction.RENAME_CANDIDATE and old.normalized_key != tag.normalized_key:
                detail["reason"] = "普通更新禁止变更通道路径"
                continue
            dest = tag.normalized_key
            before_path = (current.hmi_channel_path or current.symbolic_path) if current else ""
            path = tag.hmi_channel_path or tag.symbolic_path or tag.logical_address or tag.canonical_key
            if current and item.action != DiffAction.RENAME_CANDIDATE:
                path = before_path
            elif current and path == before_path and tag.symbolic_path:
                path = tag.symbolic_path
            if ((dest != source and dest in channels)
                    or path.casefold() in path_owners and path_owners[path.casefold()] != source):
                detail["reason"] = "目标路径已绑定"
                continue
            locked = item.alias_locked or tag.alias_locked or bool(old and old.alias_locked) or bool(
                current and current.alias_locked)
            if current:
                if (bound[var.var_id] != [current]
                        or var.bound_channels and var.bound_channels != (before_path,)):
                    detail["reason"] = "变量存在共享通道或绑定关系不一致"
                    continue
                name = current.hmi_var_name
                if item.action == DiffAction.RENAME_CANDIDATE:
                    detail.update(requires_reference_check=True, old_var_name=name)
                    try:
                        if mode == "cascade_rename" and locked:
                            raise ValueError("别名已锁定，请先解除锁定或明确选择保留别名")
                        _check_rename(item, var, current, reports.get(name.casefold()), mode, manual)
                        if mode == "cascade_rename":
                            name = cascade_target(tag, current, var, [before_path], reserved, binding=binding)
                            detail["native_operation"] = "data-rename-referenced"
                        detail["references_rechecked"] = True
                    except ValueError as exc:
                        detail["reason"] = str(exc)
                        continue
                if dest != source:
                    del channels[source]
                    result.removed.append(old.canonical_key)
                path_owners.pop(before_path.casefold(), None)
            elif next_id >= 0xffffffff:
                detail["reason"] = "仿真 ObjData 无可分配的标量 ID"
                continue
            else:
                try:
                    name = _add_name(binding, item, tag)
                    if name.casefold() in reserved:
                        raise ValueError(f"实时库变量名 {name} 与既有变量重名（忽略大小写）")
                except ValueError as exc:
                    detail["reason"] = str(exc)
                    continue
            reserved.add(name.casefold())
            native_g2 = binding.plc_platform == "tia_portal" and binding.s7plus_direction_policy == "native"
            direction = 2 if native_g2 else {"RO": 0, "WO": 1, "RW": 2}[tag.access]
            var_id = current.hmi_var_id if current else next_id
            if not current:
                next_id += 1
            path_owners[path.casefold()] = dest
            mapped = replace(tag, hmi_channel_path=path, hmi_var_id=var_id,
                             hmi_var_name=name, alias_locked=locked, rw_dir=direction)
            channels[dest] = HmiChannelSnapshot(
                canonical_key=tag.canonical_key, symbolic_path=tag.symbolic_path,
                hmi_channel_path=mapped.hmi_channel_path, hmi_var_id=var_id, hmi_var_name=name,
                alias_locked=locked, canonical_type=tag.canonical_type, mcgs_kind=tag.mcgs_kind,
                comment=tag.comment, string_length=tag.string_length, access=tag.access,
                rw_dir=direction, references=current.references if current else [])
            variables[var_id] = HmiVariableRecord(name, var_id, tag.mcgs_kind, tag.comment,
                                                   var.is_system if var else False, (path,))
            if not current:
                reports[name.casefold()] = VariableReferenceReport(name, var_id, False, (path,), (), True)
            else:
                report = reports.pop(current.hmi_var_name.casefold(), None)
                if report:
                    # A path change cannot erase unknown consumers, stale edges or coverage gaps.
                    paths = (path,) if item.action == DiffAction.RENAME_CANDIDATE else report.device_channels
                    reports[name.casefold()] = replace(report, var_name=name, device_channels=paths)
            result.upserts.append(mapped)
            detail.update(accepted=True, var_name=name, var_id=var_id, rw_dir=direction)
        result.channels = list(channels.values())
        result.variables = list(variables.values())
        if result.accepted_ids:
            _check_no_dangling(result.channels, result.variables)
        if not dry_run and result.accepted_ids:
            self.persist(binding, result)
        result.receipt = dict(project_sha256=self.fingerprint(binding), committed=bool(not dry_run and result.accepted_ids),
                              native_compile_verified=False, test_double=True)
        return result

class FakeProAdapter(FakeStuAdapter):
    schema = "test-pro/v1"
    suffix = ".MCP"
    capabilities = replace(FakeStuAdapter.capabilities, platform="mcgs_pro")

    def store(self, binding, channels, variables=None, reference_map=None):
        super().store(binding, [replace(c, rw_dir=None) for c in channels], variables, reference_map)

    def execute(self, binding, items, **kw):
        result = super().execute(binding, items, **kw)
        return replace(result, channels=[replace(c, rw_dir=None) for c in result.channels],
                       upserts=[replace(t, rw_dir=None) for t in result.upserts],
                       details=[dict(d, rw_dir=None) for d in result.details])


def install_fakes(engine):
    """Inject private test HMI storage. Keep the ledger, policy and backup code real."""
    state = engine.root / "test-hmi"
    engine.hmi = FakeStuAdapter(state)
    engine.pro = FakeProAdapter(state)

    def route(binding):
        adapter = engine._hmi(binding)
        target = adapter.path(binding)
        if not target.exists():
            adapter.store(binding, [])
        mode = "offline_mcp" if binding.hmi_platform == "mcgs_pro" else "offline_mcs"
        return replace(binding, hmi_project_path=str(target), hmi_mode=mode)

    def snapshot(binding, raw, tags, sha, *, device_evidence=None, baseline=()):
        return engine._hmi(binding).snapshot_full(binding, raw_root=raw)

    def executor(binding, selected, modes, row, allow_static_cleanup):
        adapter = engine._hmi(binding)

        def execute(*, dry_run, backup=None):
            if not dry_run and (not backup or backup["source_sha256"] != row["snapshot_sha256"]):
                raise AssertionError("提交前必须备份前像")
            return adapter.execute(binding, selected, rename_modes=modes, dry_run=dry_run,
                                   manual_item_ids=row.get("manual_item_ids", ()),
                                   expected_sha256=row["snapshot_sha256"], backup=backup)
        return execute

    def restore(binding, record, manifest, published_copy=None):
        return restore_backup(record["manifest_path"], expected_source=engine._hmi(binding).path(binding))

    def compensate(binding, backup):
        if backup and engine._hmi(binding).fingerprint(binding) != backup["source_sha256"]:
            restore(binding, backup, None)

    engine._route = route
    engine._snapshot = snapshot
    engine._executor = executor
    engine._verify = lambda binding, sha=None: binding
    engine._prepare_source = lambda binding, raw, **kwargs: binding
    engine._restore = restore
    engine._compensate = compensate
    engine._rollback_binding = lambda binding, record: route(binding)
    return engine
