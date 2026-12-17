"""One preflighted Stu edit between a native clean close and a same-session open.

The editor has no channel removal API. Never issue a separate alias rename, fall
back to a different session, retry a write, or replace an editor-owned file.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from engine.adapters.hmi import auto_route, mcgs_stu_bridge, stu_inventory
from engine.adapters.hmi.driver_registry import local_project_path
from engine.adapters.hmi.mcgs_stu import StuBridge, StuMissingProjectKey, _NO_KEY
from engine.adapters.hmi.mcgs_stu_bridge import _check_backup, _sha, _skill_root
from engine.adapters.hmi.mcgs_stu_cleanup import McgsStuCleanupBridge
from engine.core.execution import mode_of, writable
from engine.core.reconciler import _get, linked_channel_paths, validate_cleanup_references
from engine.core.rollback import create_backup, guard_publication, restore_backup, sidecar_digest, verify_snapshot
from engine.adapters.hmi.stu_equivalence import verify_equivalent
from engine.adapters.hmi.stu_bindings import protected_ids, root_alias, valid_channel_index, valid_vector_indices
from engine.ir.models import DiffAction


def _require(ok, message):
    if not ok:
        raise ValueError(message)


class _ProjectChanged(ValueError):
    """SHA mismatch only. Session and path validation errors remain distinct."""


def _worker(job):
    """Use the installed, verified queue and retain the digest before submission."""
    sys.path.insert(0, str(_skill_root() / "scripts"))
    import stu_native_client as client

    project = local_project_path(job["project"])
    connection = auto_route._connection_file(job["connection"])
    op, request_id = job["op"], job["request_id"]
    _require(op in (client.lifecycle.CLOSE, client.lifecycle.OPEN)
             and project.suffix.lower() == ".mcs" and _sha(project) == job["sha"]
             and _sha(connection) == job["connection_sha"], "Stu 工程或连接前像变化")
    conn = client.Connection.read(connection)
    _, queue = client.bind(conn)
    request = conn.request(op, project)
    _require([conn.process_id, conn.thread_id, conn.creation_filetime, conn.engine_sha, conn.scope_sha]
             == job["session"], "Stu 会话已变化，禁止提交")
    request["expected_project_sha256"] = job["sha"]
    if op == client.lifecycle.CLOSE:
        # Resolve the original open feature and vtable *before* leaving the project.
        request["verify_reopen"] = True
    digest = hashlib.sha256(queue.request_bytes(request, request_id, client=queue.load_client())).hexdigest()
    with Path("request.json").open("x", encoding="utf-8") as journal:
        json.dump(dict(request_id=request_id, request_sha256=digest, request=request), journal)
        journal.flush()
        os.fsync(journal.fileno())
    result = conn.verify_receipt(queue.submit(request, request_id, 90), project, request)
    _require(client.lifecycle.confirmed(result, op) and result.get("request_id") == request_id
             and result.get("queue_request_sha256") == digest, "Stu 生命周期回执未确认")
    return result


class _Session(StuBridge):
    NATIVE = {**StuBridge.NATIVE, StuBridge.OPEN: StuBridge.OPEN, StuBridge.CLOSE: StuBridge.CLOSE}
    close_confirmed = open_attempted = False
    close_evidence = None
    open_proof = None
    _warm_reads = True

    def _run(self, command, **kwargs):
        if command not in (self.CLOSE, self.OPEN):
            return super()._run(command, **kwargs)
        directory = self.work_dir / ("transition-" + uuid4().hex)
        directory.mkdir(parents=True)
        self.last_evidence = directory
        job = dict(connection=self.connection, connection_sha=self._connection_sha.hex(),
                   project=self.project, sha=self.expected, op=command,
                   request_id=directory.name, session=self._session)
        process = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve())],
                                 input=json.dumps(job), encoding="utf-8", cwd=directory, capture_output=True,
                                 timeout=145, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        (directory / "stdout.json").write_text(process.stdout, encoding="utf-8")
        (directory / "stderr.txt").write_text(process.stderr, encoding="utf-8")
        if process.returncode:
            raise RuntimeError(f"Stu {command} 未确认，禁止重放，请核对原请求 {directory}")
        result = json.loads(process.stdout)
        journal = json.loads((directory / "request.json").read_bytes())
        _require(result.get("request_id") == directory.name and
                 result.get("queue_request_sha256") == journal["request_sha256"], "Stu 原请求 ID 或摘要不符")
        return result

    def pin(self, sha):
        self.expected = sha
        path = auto_route._connection_file(self.connection)
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).digest()
        pid, created = auto_route._identity(json.loads(raw.decode("utf-8-sig")), "stu")
        _require(auto_route._stu_processes().get(pid) == created
                 and self._connection_sha in (None, digest), "原 Stu 进程或连接身份已变化")
        self._connection_sha = digest
        if self._session is not None:
            process, thread, stamp, engine, scope = self._session
            _require((process, stamp) == (pid, created) and type(thread) is int and thread > 0
                     and all(isinstance(s, str) and len(s) == 64 for s in (engine, scope)),
                     "Stu 原生回执的进程、线程或引擎身份不符")
        if _sha(local_project_path(self.project)) != sha:
            raise _ProjectChanged("Stu 工程 SHA-256 已变化")

    def ready(self, sha):
        self.pin(sha)
        state = self.wait_until_ready(0)
        _require(state.get("root_modified") in (None, False), "Stu 工程存在未保存修改")
        self.pin(sha)

    def released(self, sha):
        self.pin(sha)
        self.closed_state()
        auto_route.assert_offline_available(self.binding)
        self.pin(sha)

    def released_digest(self):
        # The editor can release the Jet lock a few ticks after the UI roots
        # have cleared. Never delete a lock or repeat the native close.
        deadline = time.monotonic() + 0.5
        while True:
            try:
                auto_route.assert_offline_available(self.binding)
                return _sha(local_project_path(self.project))
            except (ValueError, OSError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)

    def close(self, sha):
        _require(not self.close_confirmed, "已经关闭，禁止重放")
        self.ready(sha)
        receipt = self._call(self.CLOSE)
        self.close_evidence = self.last_evidence
        # _call verified the journal, process, thread, engine and expected
        # project. Record the confirmed empty editor BEFORE checking the
        # independent state, child documents or the new on-disk image.
        state = receipt.get("state_after") or {}
        self.close_confirmed = (receipt.get("close_confirmed_empty") is True
            and receipt.get("close_entered") is True and receipt.get("close_returned") is True
            and state.get("roots_agree") is True and state.get("lifecycle_state") == "closed"
            and all(state.get(k) is False for k in ("current_root_present", "canonical_root_present", "open_in_progress")))
        self._check_transition(receipt, closing=True)
        clean = receipt.get("clean_open_documents") or {}
        _require(receipt["state_before"].get("project_sha256") == sha
                 and all(type(clean.get(k)) is int and clean[k] >= 0
                         for k in ("control", "device", "page", "strategy")),
                 "未核实关闭前工程及全部子文档已保存")
        self.closed_state()
        closed = self.released_digest()
        self.pin(closed)
        return closed

    def open(self, sha):
        _require(self.close_confirmed and not self.open_attempted, "未确认关闭或已请求重开，禁止重放")
        self.released(sha)
        project = local_project_path(self.project)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.work_dir) as folder:
            saved = Path(folder) / "closed.MCS"
            shutil.copyfile(project, saved)
            _require(_sha(saved) == sha, "重开前工程 SHA-256 不符")
            self.pin(sha)
            self.open_attempted = True
            receipt = self._call(self.OPEN)
            self._check_transition(receipt, closing=False)
            _require(receipt["state_before"].get("project_sha256") == sha, "重开时工程 SHA-256 不符")
            opened = _sha(project)
            self.ready(opened)
            checked = verify_equivalent(saved, project, sha, opened)["tables_checked"] if sha != opened else 0
            self.open_proof = dict(before_open_sha256=sha, reopened_sha256=opened,
                                   reopened_tables_checked=checked)
            return opened

    def inventory(self, *, clean=True):
        """Read all pages. The native channel record names its variable, not its ID."""
        device = self._call("device-catalog", spec={"include_channels": True})
        data = self.data_catalog()
        return self._decode_inventory(device, data, clean)

    def _decode_inventory(self, device, data, clean):
        devices = device["devices"]
        _require(device.get("read_only") is True and device.get("write_attempted", False) is False
                 and len(devices) == device["device_count"] == device["total_device_count"],
                 "未取得完整的只读设备目录")
        if clean:
            # The tag driver's object flag can stay set after project-save.
            # The document flags, exact on-disk preimage, and native clean
            # close (root and every child document) are authoritative.
            from .stu_catalog_guard import require_saved
            try:
                require_saved(device, data)
            except RuntimeError as error:
                raise ValueError(str(error)) from None
            _require(all(d.get("modified") is False or (d.get("modified") is True
                             and d.get("is_tag_device") is True
                             and d.get("has_doc_owner") is True) for d in devices),
                     "McgsStu 设备有未保存修改，请先按 Ctrl+S 保存，再点击“仅对比查看”刷新后同步。")
        targets = self._device_candidates(devices)
        _require(len(targets) == 1 and targets[0]["is_tag_device"] is True, "Stu 目标设备不唯一")
        target = targets[0]
        self._pin_device_path(target)
        self._reference_device = stu_inventory.reference_identity(device, target)
        self.device = target["name"]
        self._verify_ui(target["ui_path"], module=target.get("ui_module"))
        _require(target["channel_count"] == len(target["channels"]) and valid_vector_indices(target["channels"]),
                 "目标设备通道目录不完整或位置重复")
        variables = {r["native_id"]: (r["name"], r["native_type"], r.get("comment") or "")
                     for r in data["records"]}
        names = {name.casefold(): ident for ident, (name, _, _) in variables.items()}
        _require(len(names) == len(variables) == len(data["records"]), "原生变量编号或名称重复")
        self.protected_ids = protected_ids(devices, data["records"])
        indices = set()
        channels, status = [], []
        for index, r in enumerate(target["channels"]):
            name = r["var_name"]
            ident = names.get(name.casefold()) if isinstance(name, str) and name else None
            _require(isinstance(name, str) and type(r["var_type"]) is int
                     and (not name or ident is not None and variables[ident][1] == r["var_type"])
                     and type(r["rw_dir"]) is int and r["rw_dir"] in (0, 1, 2)
                     and self._valid_index(index, r) and r["ch_index"] not in indices,
                     "通道顺序、名称或变量类型不符")
            indices.add(r["ch_index"])
            if r["ch_index"] == -2:
                _require(not name or r["var_type"] in (1, 2), "状态槽必须关联布尔或数值变量")
                if not getattr(self, "_keep_status", False):
                    status.append(r)
                    continue
            channels.append((r["tag_name"], variables[ident][0] if name else "", ident, r["var_type"], r["rw_dir"]))
        peers = [(d["name"], d.get("ui_path"), d.get("channels")) for d in devices if d is not target]
        if status:
            peers.append((target["name"], target.get("ui_path"), status))
        return channels, variables, peers

    def _valid_index(self, index, row):
        return valid_channel_index(row["ch_index"])


def _identities(channels):
    return [(c.hmi_channel_path, c.hmi_var_name, c.hmi_var_id, c.mcgs_kind, c.rw_dir) for c in channels]


def _native_ro(binding, mappings):
    """Pin PLC read-only evidence to the complete native identity, never the path alone."""
    if (binding.plc_platform != "tia_portal" or binding.hmi_platform != "mcgs_stu"
            or binding.hmi_driver not in ("auto", "siemens_s7plus")
            or binding.s7plus_direction_policy != "native"):
        return set()
    allowed, denied = set(), set()
    for tag in mappings:
        path, name, ident, kind = (_get(tag, key) for key in
                                   ("hmi_channel_path", "hmi_var_name", "hmi_var_id", "mcgs_kind"))
        if not (isinstance(path, str) and path and isinstance(name, str) and name
                and type(ident) is int and type(kind) is int and kind in (1, 2, 3)):
            continue
        writable_flag, direction = _get(tag, "external_writable"), _get(tag, "rw_dir")
        if (_get(tag, "platform") == "tia_portal" and _get(tag, "access") == "RO"
                and writable_flag is False
                and type(direction) is int and direction in (0, 2)):
            allowed.add((path, name, ident, kind))
        else:
            denied.add((path, name, ident, kind))
    return allowed - denied


def _matches_image(expected, actual, native_ro):
    """Only the first native open can project a verified G2 RO direction from 0 to 2."""
    if expected == actual:
        return True
    if not native_ro or expected[1:] != actual[1:] or len(expected[0]) != len(actual[0]):
        return False
    return all(old == new or (old[:4] == new[:4] and old[:4] in native_ro and old[4] == 0 and new[4] == 2)
               for old, new in zip(expected[0], actual[0]))


def _preserves_identity(item):
    return (item.action in stu_inventory._UPDATES and item.old_tag and item.new_tag
            and item.old_tag.mcgs_kind == item.new_tag.mcgs_kind
            and item.old_tag.hmi_var_name == item.hmi_var_name)


def _archive(binding, sha, work, edits=(), manual_ids=()):
    names = [i.hmi_var_name for i in edits]
    inventory = McgsStuCleanupBridge(work_root=work, warm_read=True).read_offline(binding, reference_names=names)
    _require(inventory.receipt["project_sha256"] == sha and inventory.receipt["table_count"] > 0,
             "离线表清单与工程前像不一致")
    if edits:
        variables = {v.var_id: v for v in inventory.variables}
        peers = defaultdict(list)
        for ch in inventory.channels:
            peers[ch.hmi_var_id].append(ch)
        for item in edits:
            old = item.old_tag
            var = variables.get(old.hmi_var_id)
            proof = inventory.reference_map.get(item.hmi_var_name.casefold()) or {}
            _require(var and not var.is_system and var.var_id != inventory.receipt.get("status_variable_id")
                     and var.var_name == item.hmi_var_name and not proof.get("is_system")
                     and proof.get("project_sha256") == sha,
                     f"{item.hmi_var_name} 的变量身份或引用扫描前像已变化")
            manual = item.item_id in manual_ids
            group = peers[var.var_id]
            if _preserves_identity(item):
                _require(any(ch.hmi_channel_path == old.hmi_channel_path for ch in group), "未找到更新前的绑定")
                continue
            linked = linked_channel_paths(var, group, manual=manual)
            channel = None
            if item.action != DiffAction.ORPHAN_HMI_VARIABLE:
                channel = next((ch for ch in group if ch.hmi_channel_path == old.hmi_channel_path), None)
                _require(channel is not None, "未找到原设备通道及变量绑定")
            # Only the specific manually selected item may override business hits.
            # System objects, foreign devices and identity checks are unconditional.
            validate_cleanup_references(var, channel, proof, linked_paths=linked, manual=manual)
    return (_identities(inventory.channels),
            {v.var_id: (v.var_name, v.mcgs_kind, v.comment) for v in inventory.variables})


def _session(binding, work):
    writable(binding, required=True)
    _require(binding.hmi_platform == "mcgs_stu" and binding.hmi_mode == "online_stu"
             and binding.plc_platform in ("tia_portal", "inovance_ifa"), "仅支持已连接的 Stu 工程")
    return _Session.from_binding(binding, work_dir=work)


def _preimage(bridge, offline, sha, work, edits=(), manual_ids=(), native_ro=(), *, compare=_matches_image):
    bridge.ready(sha)
    current = bridge.inventory()
    image = _archive(offline, sha, work, edits, manual_ids)
    _require(compare(image, current[:2], native_ro), "在线目录与工程文件通道、变量、ID 或方向不符")
    for item in edits:
        old = item.old_tag
        ident = old.hmi_var_id
        record = current[1].get(ident)
        _require(record and record[0] == item.hmi_var_name == old.hmi_var_name and record[1] in (1, 2, 3),
                 "未找到对应的原生标量或变量 ID 已改变")
        _require(ident not in getattr(bridge, "protected_ids", ()), "系统或状态变量不可编辑")
        if _preserves_identity(item):
            continue
        proof = bridge.references(var_id=ident, name=record[0], native_type=record[1])
        bound = any(ch[1:3] == (record[0], ident) for ch in image[0])
        device, unique = getattr(bridge, "_reference_device", (offline.hmi_options.get("full_path", offline.hmi_device), False))
        business = stu_inventory.business_edges(proof, device, record[0], verified_binding=bound, unique_leaf=unique)
        _require(item.item_id in manual_ids or not business,
                 f"{record[0]} 存在原厂登记业务引用")
    bridge.pin(sha)
    return current


def _recover(bridge, proof):
    """Only a confirmed close and an untouched live file permit a single recovery open."""
    if (bridge.close_confirmed is not True or proof["write_attempted"]
            or bridge.open_attempted is not False):
        return ""
    session = bridge
    try:
        # A *read* of the closed state may have failed after the confirmed
        # close. Use a fresh observer pinned to precisely the same session.
        if bridge._uncertain:
            session = _session(bridge.binding, bridge.work_dir)
            session._session, session._connection_sha = bridge._session, bridge._connection_sha
            session.close_confirmed = True
        current = session.released_digest()
        proof["recovery_sha256"] = current
        session.open(current)
        proof["recovery_reopened"] = True
        return "未置换工程，已在原 Stu 会话重开工程。"
    except Exception as error:
        proof["recovery_reopened"] = False
        proof["recovery_error"] = type(error).__name__
        logging.exception("Stu 写前恢复重开未通过核验")
        return f"未置换工程，原会话恢复重开未确认（{error}）。"
    finally:
        proof["recovery_open_attempted"] = session.open_attempted


@contextmanager
def _handoff(bridge, sha, backup, *, restore=False):
    """Bind one native close to one publication, preserving the original ledger snapshot."""
    project = local_project_path(bridge.project)
    proof = dict(before_close_sha256=sha, write_attempted=False, restoring=restore)
    try:
        with tempfile.TemporaryDirectory(prefix="stu-handoff-") as root:
            if restore:
                # Hold the currently verified publication across a native
                # close. It is distinct from the image being restored.
                reference = Path(root) / "published.MCS"
                shutil.copyfile(project, reference)
                _require(_sha(reference) == sha, "回滚前发布副本与工程 SHA-256 不符")
            closed = bridge.close(sha)
            proof.update(closed_sha256=closed, closed_tables_checked=0, closed_logically_equivalent=False)
            if closed != sha:
                if not restore:
                    reference = Path(backup["backup_path"])
                verified = verify_equivalent(reference, project, sha, closed)
                count = verified.get("tables_checked")
                _require(type(count) is int and count > 0 and verified.get("logical_equivalence_verified") is True,
                         "Stu 关闭后缺少工程表等价证明")
                proof.update(closed_tables_checked=count, closed_logically_equivalent=True)

            handoff = backup
            rotated = False
            side = sidecar_digest(project)
            if restore:
                _require(side == _backup(bridge.binding, backup, closed), "回滚前旁文件变化")
            elif closed == sha and side in (backup.get("bak_sha256"), sha):
                rotated = _check_backup(project, sha, backup, online=True) is True
            else:
                # Never re-sign the ledger snapshot. The private handoff copy
                # pins the exact new bytes and sidecar until atomic replacement.
                verify_snapshot(project, sha, backup)
                if side not in (None, sha, closed, backup["bak_sha256"]):
                    verify_equivalent(Path(backup["backup_path"]), Path(str(project) + ".bak"), sha, side)
                handoff = create_backup(project, root, backup_id=backup["backup_id"])
                _require(handoff["source_sha256"] == closed and handoff["bak_sha256"] == side,
                         "生成关闭后镜像时工程或旁文件已变化")
            proof["closed_bak_sha256"] = side

            def guard(target):
                _require(target == project and not proof["write_attempted"], "无法确认唯一置换目标，禁止重放")
                verify_snapshot(project, backup["source_sha256"], backup)
                bridge.released(closed)
                _require(sidecar_digest(project) == side, "置换前 Stu 工程旁文件已变化")
                proof["write_attempted"] = True

            with guard_publication(guard):
                yield closed, handoff, rotated, side, proof
    except Exception as error:
        status = _recover(bridge, proof)
        if status:
            raise RuntimeError(f"{status}{error}") from error
        raise
    finally:
        if isinstance(bridge.close_evidence, Path):
            proof.update(bridge.open_proof or {})
            try:
                with (bridge.close_evidence / "handoff.json").open("x", encoding="utf-8") as log:
                    json.dump(proof, log, ensure_ascii=False)
            except OSError:
                logging.exception("无法写入 Stu 关闭交接核验记录")


def _close_proof(proof, bridge):
    keys = ("closed_sha256", "closed_tables_checked", "closed_logically_equivalent")
    return {k: proof[k] for k in keys} | (bridge.open_proof if isinstance(bridge.open_proof, dict) else {})


def _finish(bridge, offline, work, sha, expected, *, save, native_ro=()):
    reopened = bridge.open(sha)
    opened = bridge.inventory()
    _require(_matches_image(expected, opened, native_ro), "重开后的通道、方向、变量或其他设备不符，禁止保存")
    bridge.compile()
    _require(bridge.inventory(clean=False) == opened, "F4 后通道或变量不符，禁止保存")
    bridge.pin(reopened)
    if save:
        saved = bridge._call("project-save", spec={"save_device": True, "save_data": True})
        bridge._check_save(saved, data=True)
    final = _sha(local_project_path(bridge.project))
    _require(save or final == reopened, "回滚后的工程摘要发生变化")
    bridge.ready(final)
    # Saving may persist the native view. Never accept a new deviation after
    # open, or a direction change that was not observed in the editor.
    saved_image = _archive(offline, final, work)
    _require(bridge.inventory() == opened and _matches_image(expected[:2], saved_image, native_ro)
             and _matches_image(saved_image, opened[:2], native_ro),
             "原厂目录与独立文件回读未通过，禁止重放")
    bridge.pin(final)
    return final


def initialization_executor(binding, selected, row, work, missing):
    """Explicitly authorized clean close / first import / reopen, never an automatic fallback."""
    _require(isinstance(missing, StuMissingProjectKey) and binding.hmi_mode == "online_stu"
             and binding.plc_platform == "tia_portal"
             and selected and all(i.action == DiffAction.ADD and not i.old_tag and i.new_tag for i in selected),
             "首次关联仅支持显式确认的 Stu S7Plus 原生方向新增")
    plan = missing.plan
    cpu = binding.plc_cpu
    sha = row["snapshot_sha256"]
    digest = row["context"]["source_pin"].get("aglink_cache")
    roots = plan["root_aliases"]
    alias = root_alias(roots, cpu)
    _require(digest and digest == plan["cache_sha256"] and cpu and isinstance(alias, str)
             and plan["device"] == binding.hmi_device and plan["channels_before_count"] == 0
             and plan["operation_phase"] == "complete" and plan["status"] == "planned"
             and plan["apply_available"] is False and plan["apply_unavailable_reason"] == _NO_KEY
             and not plan.get("live_project_key") and plan["read_only"] is True
             and plan["write_attempted"] is False and plan["native_result_may_be_partial"] is False
             and plan["aglink_loaded"] is True and plan["aglink_status"] == 0
             and plan["naming_conflicts"] == plan["unsupported_types"] == [],
             "未核实空设备、唯一 CPU 及同源缓存，禁止初始化")
    wanted = {r["tag"]: (r["var_name"], r["native_type"], r["rw_dir"]) for r in plan["channels"]}
    ids = {i.item_id for i in selected}
    _require(len(wanted) == len(ids) == len(selected) == len(plan["channels"])
             and all(k.casefold().startswith(alias.casefold() + ".") and v[2] in (0, 1, 2) for k, v in wanted.items())
             and all(r["create_variable"] is True and r["existing_channel"] is False for r in plan["channels"])
             and {(i.hmi_var_name, i.new_tag.mcgs_kind) for i in selected} == {v[:2] for v in wanted.values()}
             and {(i.hmi_var_name, mcgs_stu_bridge._tia_direction(i.new_tag)) for i in selected}
             == {(v[0], v[2]) for v in wanted.values()},
             "原厂首次关联计划与选点不符")
    offline = replace(binding, hmi_mode="offline_mcs",
                      hmi_options=dict(binding.hmi_options, saved_root_alias=alias))
    bridge = _session(binding, work)
    if missing.session is not None:
        bridge._session = missing.session
    preview = None
    attempted = False

    def prepare(dry, backup=None, *, rotated_at_close=False, expected_sha=sha):
        pins = {"rotated_at_close": True} if rotated_at_close else {}
        result = mcgs_stu_bridge.execute_real(offline, selected, raw_root=row["raw_root"], dry_run=dry,
                                              expected_sha256=expected_sha, run_id=row["run_id"], backup=backup, **pins)
        info = result.receipt
        allocated = info["allocations"]
        _require(info.get("initialized_symbol_store") is True and info["aglink_sha256"] == digest
                 and info["table_count"] > 0 and info["direction_policy"] == binding.s7plus_direction_policy
                 and info["preflight_passed"] is True and info["committed"] is (not dry)
                 and all(info["proofs"].get(k) is True for k in mcgs_stu_bridge.PROOFS)
                 and result.accepted_ids == ids and len(allocated) == len(wanted)
                 and {r["path"]: (r["name"], r["kind"], r["access"]) for r in allocated} == wanted,
                 "非空符号存储或独立预检与原厂选点、类型、方向不一致，禁止初始化")
        info.update(execution_mode="online_stu", first_import=True, requires_clean_reopen=True)
        return result

    def submit(*, dry_run=True, backup=None):
        nonlocal preview, attempted
        _require(type(dry_run) is bool and not attempted, "首次关联原请求已进入执行阶段，禁止重放")
        if dry_run:
            preview = None
            before = _preimage(bridge, offline, sha, work)
            _require(not before[0], "目标设备已有通道，禁止初始化")
            result = prepare(True)
            bridge.pin(sha)
            preview = before, result.receipt["allocations"]
            return result
        _require(preview is not None, "请先完成只读预检")
        before, allocations = preview
        target = local_project_path(bridge.project)
        _check_backup(target, sha, backup, online=True)
        _require(_preimage(bridge, offline, sha, work) == before, "确认前设备或实时库已变化")
        attempted = True
        try:
            with _handoff(bridge, sha, backup) as (closed, handoff, rotated, _, proof):
                bridge.released(closed)
                result = prepare(False, handoff, rotated_at_close=rotated, expected_sha=closed)
                proof["write_attempted"] = True
                info = result.receipt
                _require(info["allocations"] == allocations and all(info.get(k) is True for k in (
                    "independent_readback", "supported_archives_roundtrip", "zero_dangling_channels")),
                    "首次导入未通过独立回读或新增 ID 与预检不符")
                after = info["project_sha256"]
                channels, variables = _archive(offline, after, work)
                _require(channels == _identities(result.channels) and len(variables) == len(before[1]) + len(wanted)
                         and all(variables.get(k) == v for k, v in before[1].items()), "首次导入后通道或变量身份不一致")
                final = _finish(bridge, offline, work, after, (channels, variables, before[2]), save=True)
                info.update(project_sha256=final, errors=0, native_compile_verified=True,
                            same_process_reopened=True, catalog_readback=True)
                info.update(_close_proof(proof, bridge))
                return result
        except Exception as exc:
            raise RuntimeError(f"Stu 首次关联、重开或 F4 核验失败，禁止重放。{exc}") from exc
    return submit


def lifecycle_executor(binding, selected, modes, row, work, allow_static_cleanup=False):
    """Preflight stays read-only. A backed-up automatic or manual commit can close the editor."""
    selected = list(selected)
    edits = [i for i in selected if i.action != DiffAction.ADD]
    _require(not any(i.action in stu_inventory._DELETES for i in edits),
             "在线删除必须使用原厂内存删除，禁止关闭或重开工程")
    if edits and len(edits) == len(selected) and all(i.action == DiffAction.UPDATE_METADATA for i in edits):
        from .stu_comments import comment_executor
        return comment_executor(binding, selected, row, work)
    manual_ids = frozenset(row.get("manual_item_ids", ()))
    row = dict(row, manual_item_ids=manual_ids)
    modes = dict(modes or {})
    _require(edits and all(i.action in stu_inventory._EDITS and i.old_tag
                           and i.execution_tier in ("auto_apply", "require_confirm")
                           and (i.action in stu_inventory._DELETES or i.new_tag) for i in edits),
             "不支持的在线变更或缺少原变量及目标信息")
    for item in selected:
        _require(item.cleanup_mode != "name_conflict", "目标实时库变量名冲突")
        _require(_preserves_identity(item) or item.item_id in manual_ids
                 or not (item.hmi_references or item.blocked_by_references),
                 f"{item.hmi_var_name} 存在业务引用，请手动勾选该项")
        if item.action == DiffAction.RENAME_CANDIDATE and modes.get(item.item_id) != "keep_hmi_alias":
            _require(item.cleanup_mode != "cascade_conflict" and not (
                     item.alias_locked or item.old_tag.alias_locked or item.new_tag.alias_locked),
                     "别名已锁定或目标名冲突，禁止级联改名")
    _require(type(allow_static_cleanup) is bool, "引用核验授权无效")
    sha = row["snapshot_sha256"]
    work = Path(work)
    bridge = _session(binding, work)
    offline = replace(binding, hmi_mode="offline_mcs")
    expected_ids = {i.item_id for i in selected}
    _require(len(expected_ids) == len(selected), "重复选择")
    before_ro = _native_ro(binding, [*row.get("current_mappings", ()), *row.get("context", {}).get("adoptable", ()),
                                    *(item.old_tag for item in edits)])
    changed_ids = {item.old_tag.hmi_var_id for item in edits}
    survivors = {key for key in before_ro if key[2] not in changed_ids}
    preflight = None
    attempted = False

    def submit(*, dry_run=True, backup=None):
        nonlocal preflight, attempted
        _require(type(dry_run) is bool and not attempted, "无效的请求或已尝试提交，禁止重放")
        if dry_run:
            preflight = None
            before = _preimage(bridge, offline, sha, work, edits, manual_ids, before_ro)
            run = stu_inventory.native_executor(offline, selected, modes, row, work, allow_static_cleanup)
            result = run(dry_run=True)
            _require(result.accepted_ids == expected_ids and result.receipt.get("preflight_passed") is True
                     and result.receipt.get("committed") is False, "变更预检没有覆盖全部选中项")
            bridge.pin(sha)
            result.receipt.update(execution_mode=mode_of(binding), requires_clean_reopen=True,
                                  native_compile_verified=False)
            preflight = before
            return result
        _require(preflight is not None, "必须先通过只读预检")
        target = local_project_path(bridge.project)
        _check_backup(target, sha, backup, online=True)
        bridge.pin(sha)
        attempted = True
        try:
            # The ACE transaction and independent table audit run on
            # the verified private preimage while the user's project is OPEN.
            # Neither the real target nor the ledger payload is a worker target.
            with tempfile.TemporaryDirectory(prefix="stu-candidate-") as folder:
                candidate = Path(folder) / "candidate.MCS"
                shutil.copyfile(backup["backup_path"], candidate)
                _require(_sha(candidate) == sha, "独立备份与候选工程前像不符")
                private = replace(offline, hmi_project_path=str(candidate))
                private_backup = create_backup(candidate, folder, backup_id=backup["backup_id"])
                run = stu_inventory.native_executor(private, selected, modes, row, work, allow_static_cleanup)
                result = run(dry_run=False, backup=private_backup)
                info = result.receipt
                _require(result.accepted_ids == expected_ids and all(info.get(k) is True for k in (
                    "published", "committed", "independent_readback", "zero_dangling_channels",
                    "references_rechecked", "all_unlisted_fields_unchanged")), "缺少独立发布与引用证明")
                after = info["project_sha256"]
                channels, variables = _archive(private, after, work)
                _require(channels == _identities(result.channels), "候选工程通道路径或变量 ID 不符")
                _require(_preimage(bridge, offline, sha, work, edits, manual_ids, before_ro) == preflight,
                         "预检后工程目录已改变")
                _check_backup(target, sha, backup, online=True)
                with _handoff(bridge, sha, backup) as (closed, handoff, rotated, _, proof):
                    # This exact candidate is safe only for the very same
                    # logical database. Recheck references against the actual
                    # released file, then pin its physical SHA until replace.
                    current = _archive(offline, closed, work, edits, manual_ids)
                    _require(_matches_image(current, preflight[:2], before_ro), "关闭后目录与原工程不符")
                    mcgs_stu_bridge._publish(target, candidate, closed, after, handoff, rotated_at_close=rotated)
                    _require(proof["write_attempted"], "缺少 Stu 原子置换证明")
                    final = _finish(bridge, offline, work, after, (channels, variables, preflight[2]), save=True,
                                    native_ro=survivors | _native_ro(binding, result.upserts))
                    info.update(execution_mode=mode_of(binding), project_sha256=final, errors=0,
                                native_compile_verified=True, requires_clean_reopen=True,
                                same_process_reopened=True, catalog_readback=True)
                    info.update(_close_proof(proof, bridge))
                    return result
        except Exception as error:
            if isinstance(error, ValueError) and not bridge.close_confirmed and not bridge._uncertain:
                raise
            raise RuntimeError(f"Stu 变更未完成，禁止重放。{error}。请核对原请求 "
                               f"{bridge.close_evidence or bridge.last_evidence} 及备份 {backup['manifest_path']}") from error

    return submit


def _backup(binding, record, closed=None):
    path = local_project_path(binding.hmi_project_path)
    manifest = Path(record["manifest_path"])
    saved = manifest.parent / ("original" + path.suffix)
    from engine.core.rollback import read_manifest
    data = read_manifest(manifest)
    _require(manifest.name == "manifest.json" and manifest.parent.name == record["backup_id"]
             and all(data.get(key) == record[key] for key in (
                 "source_path", "source_sha256", "backup_id", "manifest_path", "backup_path", "bak_path", "bak_sha256"))
             and record["source_path"] == str(path) and str(saved) == record["backup_path"]
             and not saved.samefile(path) and _sha(local_project_path(saved)) == record["source_sha256"],
             "在线回滚的独立备份归属或摘要不符")
    if record["bak_sha256"]:
        bak = saved.with_name(saved.name + ".bak")
        _require(str(bak) == record["bak_path"] and not bak.is_symlink() and _sha(bak) == record["bak_sha256"],
                 "在线回滚的旁文件备份无效")
    digest = sidecar_digest(path)
    if digest not in (None, closed, record["source_sha256"], record["published_sha256"], record["bak_sha256"]):
        from engine.core.rollback import verified_delete_checkpoint
        if verified_delete_checkpoint(path, record, digest):
            return digest
        side = Path(str(path) + ".bak")
        try:
            verify_equivalent(saved, side, record["source_sha256"], digest)
        except ValueError:
            published = manifest.with_name("published.MCS")
            verify_equivalent(published, side, record["published_sha256"], digest)
    return digest


def rollback_open(binding, record):
    """Only a positively identified, clean and still-open project takes this route."""
    _require(record["execution_mode"] == "online_stu" and record["published_sha256"]
             and not record.get("restored_at"), "缺少可核实的原始在线写入记录")
    work = Path(record["manifest_path"]).parent / ("restore-" + uuid4().hex)
    bridge = _session(binding, work)
    offline = replace(binding, hmi_mode="offline_mcs")
    published, source = record["published_sha256"], record["source_sha256"]
    _backup(binding, record)
    current = _preimage(bridge, offline, published, work,
                        native_ro=_native_ro(binding, record.get("current_mappings", ())))
    expected = _archive(replace(offline, hmi_project_path=record["backup_path"]), source, work)
    original_ro = _native_ro(binding, json.loads(record.get("baseline_json") or "[]"))
    try:
        with _handoff(bridge, published, record, restore=True) as (closed, _, _, side, proof):
            restored = restore_backup(record["manifest_path"], expected_source=bridge.project,
                                      expected_record=record, expected_project_sha256=closed,
                                      expected_bak_sha256=side)
            proof["write_attempted"] = True
            _require(restored["sha256"] == source, "回滚摘要不符")
            _finish(bridge, offline, work, source, (*expected, current[2]), save=False, native_ro=original_ro)
            return dict(restored, rollback_verification=dict(
                stu_closed_verified=True, published_sha256=published, before_restore_sha256=closed,
                same_process_reopened=True, native_compile_verified=True, catalog_readback=True,
                restored_bak_sha256=record["bak_sha256"], tables_checked=proof["closed_tables_checked"],
                **_close_proof(proof, bridge)))
    except Exception as error:
        raise RuntimeError(f"Stu 回滚或重开未完成验收，禁止重放。请核对原请求 {bridge.last_evidence}。{error}") from error


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(_worker(json.loads(sys.stdin.buffer.read())), ensure_ascii=False))
