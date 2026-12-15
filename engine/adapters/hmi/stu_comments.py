"""Stu scalar notes, using only the session's documented data-edit operation.

The installed Stu setter checks a clean database and saves its data module
and root itself. It has no save=False option. Native imports already write
comments. Repair a locale mismatch only on verified, saved new identities.
"""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import re

from engine.core.comments import checked_comment, normalize_comment
from engine.core.execution import mode_of, writable
from engine.core.reconciler import protected_name
from engine.core.rollback import verify_snapshot
from engine.ir.models import DiffAction as Action, HmiChannelSnapshot
from .driver_registry import local_project_path
from .mcgs_stu import McgsStuAdapter, StuBridge
from .mcgs_stu_bridge import RealExecution, _check_backup, _sha
from .stu_comment_proof import _prove_images
from .stu_lifecycle import _ProjectChanged, _Session, _archive, _matches_image, _native_ro, _preimage, _require


class _Notes(_Session):
    NATIVE = {**StuBridge.NATIVE, "data-edit": "data-edit"}
    _warm_commands = {"data-edit", "compile", "project-save"}

    def _valid_index(self, index, row):
        pos = row["ch_index"]
        if type(pos) is not int:
            return False
        if pos == -2 or row["tag_name"] == "通讯状态" or row["var_name"] == self.device + "_通讯状态":
            return pos == -2 and row["tag_name"] == "通讯状态" and row["var_name"] == self.device + "_通讯状态"
        return 0 <= pos <= 0x7fffffff

    def _decode_inventory(self, device, data, clean):
        rows, variables, peers = super()._decode_inventory(device, data, clean)
        raw = next(d["channels"] for d in device["devices"] if d["name"] == self.device)
        indices = [r["ch_index"] for r in raw]
        _require(len(set(indices)) == len(indices), "注释同步时原生通道编号重复")
        # Jet keeps the status slot separately. Preserve its entire live
        # record and the native channel numbers in the before/after audit.
        peers.append((self.device, tuple(indices), [r for r in raw if r["ch_index"] == -2]))
        return [r for r, pos in zip(rows, indices, strict=True) if pos != -2], variables, peers

    def _run(self, command, **kw):
        _require(command in self._warm_commands or command in (
            self.STATE, "data-reference-read", "data-catalog", "device-catalog"),
            "注释同步仅允许读取目录和在线修改注释")
        return super()._run(command, **kw)

    def data_catalog(self):
        data = super().data_catalog()
        self.records = {v["native_id"]: v for v in data["records"]}
        return data


def _same_notes(disk, memory, ro):
    # Only compare across the two representations here. Keep the raw in-memory
    # text for the setter and the exact unselected records for the write audit.
    def normalized(image):
        channels, variables = image
        return channels, {i: (name, kind, normalize_comment(text))
                          for i, (name, kind, text) in variables.items()}
    return disk == memory or _matches_image(normalized(disk), normalized(memory), ro)


def _spec(record, tag, note):
    _require(record and record["native_id"] == tag.hmi_var_id and record["name"] == tag.hmi_var_name
             and record["native_type"] == tag.mcgs_kind and tag.mcgs_kind in (1, 2, 3)
             and not protected_name(record["name"]) and not record.get("is_system")
             and not tag.hmi_channel_path.endswith(("通讯状态", "通信状态"))
             and isinstance(record.get("comment"), str)
             and normalize_comment(record["comment"]) == tag.comment, "注释写前变量身份或原文发生变化")
    return dict(name=record["name"], native_id=record["native_id"], native_type=record["native_type"],
                before={"comment": record["comment"]}, after={"comment": checked_comment(note)})


def _verify_edit(result, old, spec, seen):
    new = dict(old, **spec["after"])
    req = result.get("request_id")
    _require(isinstance(req, str) and req and req not in seen
             and re.fullmatch("[a-fA-F0-9]{64}", result.get("queue_request_sha256") or "")
             and result.get("status") == "applied_and_saved" and result.get("operation_phase") == "complete"
             and result.get("modified_fields") == ["comment"]
             and result.get("record") == new and not result.get("view_restore_error")
             and all(result.get(k) is True for k in (
                 "write_attempted", "data_module_saved", "project_saved", "unselected_native_records_verified"))
             and all(result.get(k) is False for k in (
                 "automatic_retry", "read_only", "native_result_may_be_partial")),
             "Stu data-edit 未核实原生保存、未选记录或注释回读，禁止重放")
    seen.add(req)
    return new


def _edit(bridge, before, edits, offline, work, sha, backup, ro):
    """Use a single complete preimage, then check every scalar receipt and both final catalogues."""
    records = dict(bridge.records)
    channels, variables, peers = before
    expected = dict(variables)
    requests = []
    for tag, note in edits:
        ident = tag.hmi_var_id
        _require(sum(c[:4] == (tag.hmi_channel_path, tag.hmi_var_name, ident, tag.mcgs_kind)
                     for c in channels) == 1, "待改注释的原生通道绑定已变化")
        spec = _spec(records.get(ident), tag, note)
        requests.append((ident, spec))
        expected[ident] = tag.hmi_var_name, tag.mcgs_kind, spec["after"]["comment"]
    _require(requests and len({k for k, _ in requests}) == len(requests), "重复或空的注释写入请求")
    seen = set()
    project = local_project_path(bridge.project)
    versions = {sha}
    # A mixed submission may already have imported channels. Pin the exact
    # pre-edit image, not an older rollback point from before that import.
    initial = project.read_bytes()
    _require(sha256(initial).hexdigest() == sha, "Stu 注释写入前工程已变化")
    saved_notes = {}

    def pin():
        nonlocal sha
        # data-edit saves its own module. Jet may finish flushing between
        # F4 and the following catalogue read. No command is ever retried.
        try:
            bridge.pin(sha)
        except _ProjectChanged:
            if not saved_notes:
                raise
            verify_snapshot(project, backup["source_sha256"], backup)
            flushed = local_project_path(project).read_bytes()
            _require(_prove_images(initial, flushed, saved_notes),
                     "Stu 工程发生了无法核实的变化，12 表未能确认仅修改了指定注释，禁止重放")
            sha = sha256(flushed).hexdigest()
            bridge.pin(sha)
            versions.add(sha)

    for ident, spec in requests:
        pin()
        verify_snapshot(project, backup["source_sha256"], backup)
        receipt = bridge._call("data-edit", spec=spec)
        records[ident] = _verify_edit(receipt, records[ident], spec, seen)
        saved_notes[spec["name"]] = (ident, spec["native_type"], spec["before"]["comment"],
                                     spec["after"]["comment"])
        sha = _sha(project)
        versions.add(sha)
    pin()
    _require(bridge.wait_until_ready(0).get("root_modified") in (None, False), "Stu 工程存在未保存修改")
    pin()
    desired = channels, expected, peers
    _require(bridge.inventory() == desired and bridge.records == records,
             "Stu 注释写后目录或未选变量发生变化，禁止重放")
    pin()
    bridge.compile()
    pin()
    _require(bridge.inventory(clean=False) == desired and bridge.records == records,
             "Stu F4 后注释或绑定不一致，禁止保存")
    pin()
    saved = bridge._call("project-save", spec={"save_device": True, "save_data": True})
    bridge._check_save(saved, data=True)
    _require(saved.get("ids_reindexed", False) is False, "仅改注释不应改变变量编号，禁止重放")
    final = _sha(project)
    bridge.ready(final)
    _require(bridge.inventory() == desired and bridge.records == records
             and _same_notes(_archive(offline, final, work), desired[:2], ro),
             "Stu 保存后工程目录与 ObjData 注释回读不一致，禁止重放")
    bridge.pin(final)
    # Only attest versions after both catalogues and the final file verify.
    # A later native save may leave one of these versions in the live .bak.
    if backup.get("backup_id") == "backup_after_delete":
        backup.setdefault("comment_versions", set()).update(versions | {final})
    return final


def repair_import(binding, items, upserts, channels, info, backup, session, work):
    """The AGLink leaf can be in a different locale from the SimaticML selection."""
    requested = {i.hmi_var_name: i.new_tag for i in items}
    observed = {c.hmi_var_name: c for c in channels}
    edits = []
    for tag in upserts:
        row = observed[tag.hmi_var_name]
        want = requested[tag.hmi_var_name]
        if want.comment_available and normalize_comment(row.comment) != want.comment:
            edits.append((replace(tag, comment=row.comment or "", content_hash=""), checked_comment(want.comment)))
    info.update(project_closed=False, project_reopened=False, comment_edits=0, native_comment_saves=0,
                comment_count=sum(bool(t.comment) for t in requested.values()))
    if not edits:
        return upserts
    try:
        bridge = _Notes.from_binding(binding, work_dir=work)
        bridge._session = session
        sha = info["project_sha256"]
        offline = replace(binding, hmi_mode="offline_mcs")
        ro = _native_ro(binding, upserts)
        current = _preimage(bridge, offline, sha, work, native_ro=ro, compare=_same_notes)
        final = _edit(bridge, current, edits, offline, work, sha, backup, ro)
        fixes = {tag.hmi_var_id: note for tag, note in edits}
        info.update(project_sha256=final, comment_edits=len(edits), native_comment_saves=len(edits))
        for c in channels:
            if c.hmi_var_id in fixes:
                c.comment = fixes[c.hmi_var_id]
        return [replace(t, comment=fixes[t.hmi_var_id], content_hash="") if t.hmi_var_id in fixes else t
                for t in upserts]
    except Exception as error:
        raise RuntimeError(f"新增已保存，Stu 注释补写未通过核验，禁止重放。{error}") from error


def comment_executor(binding, selected, row, work, *, add=None):
    writable(binding, required=True)
    updates = [i for i in selected if i.action == Action.UPDATE_METADATA]
    additions = [i for i in selected if i.action == Action.ADD]
    manual = frozenset(row.get("manual_item_ids", ()))
    _require(binding.hmi_mode == "online_stu" and updates and bool(additions) == (add is not None)
             and len(updates) + len(additions) == len(selected)
             and len({i.hmi_var_name.casefold() for i in selected}) == len(selected),
             "注释批次存在不支持的操作或重名")
    for i in selected:
        t = i.new_tag
        _require(t and t.eligibility == "eligible" and t.external_visible is not False
                 and t.external_accessible is not False and not protected_name(i.hmi_var_name)
                 and i.cleanup_mode != "name_conflict", "注释目标受保护、重名或未通过选点")
        checked_comment(t.comment)
        if i.action == Action.UPDATE_METADATA:
            old = i.old_tag
            _require(old and old.hmi_var_name == i.hmi_var_name and old.hmi_channel_path
                     and old.normalized_key == t.normalized_key and t.comment_available
                     and (old.mcgs_kind, old.canonical_type, old.string_length, old.access) ==
                         (t.mcgs_kind, t.canonical_type, t.string_length, t.access)
                     and (i.item_id in manual or not (i.blocked_by_references or i.hmi_references)),
                     "注释变更缺少原通道、类型不符或有业务引用")
    bridge = _Notes.from_binding(binding, work_dir=work)
    offline = replace(binding, hmi_mode="offline_mcs")
    original = row["snapshot_sha256"]
    ro = _native_ro(binding, [*row.get("current_mappings", ()), *(i.old_tag for i in updates)])
    edits = [(i.old_tag, i.new_tag.comment) for i in updates]
    preview = None
    attempted = False

    def read(sha):
        image = _preimage(bridge, offline, sha, work, updates, manual, ro, compare=_same_notes)
        for tag, note in edits:
            _spec(bridge.records.get(tag.hmi_var_id), tag, note)
        return image

    def submit(*, dry_run=True, backup=None):
        nonlocal preview, attempted
        _require(type(dry_run) is bool and not attempted, "Stu 注释提交已执行，禁止重放")
        if dry_run:
            preview = None
        else:
            _require(preview is not None, "请先预检 Stu 注释")
            _check_backup(Path(bridge.project), original, backup, online=True)
        image = read(original)
        if not dry_run:
            _require(image == preview, "注释预检后目录已变化")
            attempted = True
        try:
            result = add(dry_run=dry_run, backup=backup) if add else RealExecution([], [], [], [], {})
            _require(result.accepted_ids == {i.item_id for i in additions}, "新增范围与注释批次不一致")
            info = result.receipt
            sha = original
            if dry_run:
                preview = image
            else:
                if additions:
                    _require(info.get("native_compile_verified") is True and info.get("committed") is True,
                             "未验证本次新增的 F4 和保存结果")
                    sha = info["project_sha256"]
                    ro.update(_native_ro(binding, result.upserts))
                    image = read(sha)
                sha = _edit(bridge, image, edits, offline, work, sha, backup, ro)
                _require(sha != original, "注释同步后工程文件没有变化")
                for item in updates:
                    old = item.old_tag
                    result.upserts.append(replace(item.new_tag, hmi_channel_path=old.hmi_channel_path,
                        hmi_var_id=old.hmi_var_id, hmi_var_name=old.hmi_var_name, alias_locked=old.alias_locked,
                        rw_dir=old.rw_dir))
                if not additions:
                    result.channels = [HmiChannelSnapshot(hmi_channel_path=p, hmi_var_name=name, hmi_var_id=ident,
                        mcgs_kind=kind, rw_dir=direction, comment=bridge.records[ident]["comment"])
                        for p, name, ident, kind, direction in image[0]]
                for c in result.channels:
                    c.comment = bridge.records[c.hmi_var_id]["comment"]
            for i in updates:
                result.details.append(dict(McgsStuAdapter.to_operation(i, "cascade_rename"),
                                           accepted=True, dry_run=dry_run, var_id=i.old_tag.hmi_var_id))
            count = info.get("comment_edits", 0) + (0 if dry_run else len(edits))
            info.update(execution_mode=mode_of(binding), project_closed=False, project_reopened=False,
                        project_sha256=sha, preflight_passed=True, committed=not dry_run, run_id=row["run_id"],
                        comment_edits=count, native_comment_saves=count, dry_run=dry_run,
                        comment_count=info.get("comment_count", 0) + len(edits), errors=None if dry_run else 0,
                        catalog_readback=not dry_run, native_compile_verified=not dry_run)
            return result
        except Exception as error:
            if dry_run:
                raise
            raise RuntimeError(f"Stu 注释同步未完成，禁止重放。请核对原请求 {bridge.last_evidence}。{error}") from error

    return submit
