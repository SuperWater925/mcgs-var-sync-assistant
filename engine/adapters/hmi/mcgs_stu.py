"""Native McgsStu catalogue reader and transactional HMI adapter."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import sys
import time
from tempfile import mkdtemp
from typing import Callable

from engine.bridge_paths import bridge_root, powershell_executable
from engine.core.errors import user_message
from engine.core.mapping_rules import apply_naming_rules
from engine.core.naming import native_driver, native_path, native_root, native_roots, planned_name
from .stu_bindings import device_candidates, device_selector, root_alias, valid_channel_index, valid_vector_indices
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem, HmiChannelSnapshot, encode
from .base import Execution, HmiCapabilities, IHmiTargetAdapter
from .stu_catalog_guard import REFRESH, dirty_modules, require_saved, verify_data_catalog
from .stu_python import SESSION_KEYS, digest, direct_argv, file_sha, publication_released
from .tool_runner import bridge_command


class StuPlanConflict(RuntimeError):
    """A native planning failure with positive evidence that nothing was written."""
    plan = None


class StuMissingProjectKey(StuPlanConflict):
    """Only a clean, empty, unassociated target can enter first-import review."""

    def __init__(self, message, plan, session=None):
        super().__init__(message)
        self.plan = plan
        self.session = session


_NO_KEY = "S7Plus live device has no verified project key."


def _unavailable(plan, cpu, device, session, *, empty):
    reason = plan.get("apply_unavailable_reason") or ""
    prefix = f"Stu 只读预检未通过，未写入工程。{device}"
    if reason == _NO_KEY:
        if empty and not plan.get("live_project_key") and root_alias(plan.get("root_aliases"), cpu):
            return StuMissingProjectKey(
                prefix + f" 尚未初始化 PLC 工程键 {cpu}。请保存并关闭该工程，在自动或离线模式重新扫描并首次同步，"
                "再打开工程使用在线同步。", plan, session)
        return StuPlanConflict(prefix + " 缺少可验证的 PLC 工程键。请核对设备及现有通道，禁止覆盖已有符号。")
    if "does not match the device's persisted project key" in reason:
        return StuPlanConflict(prefix + f" 的工程键与 CPU {cpu} 不匹配，请核对目标设备和 PLC 工程。")
    return StuPlanConflict(prefix + " 的原厂选点计划不可发布，请核对驱动、工程键及设备状态。"
                           + user_message(reason)[:160])


def _plan_message(plan, errors):
    if plan["status"] == "no_selected_channels":
        return "Stu 只读预检未通过，未写入工程。没有符合条件的 S7Plus 通道，请核对选点和符号路径。"
    conflicts = plan.get("naming_conflicts", [])
    # An import republishes the whole symbol tree. Name the surviving edges,
    # not whichever approved removals happened to appear first in the vector.
    missing = [c.get("tag") for c in conflicts if isinstance(c, dict)
               and c.get("reason") == "new_tree_would_orphan_channel" and c.get("tag")]
    if missing:
        shown = "、".join(user_message(tag)[:100] for tag in missing[:3])
        more = f" 等 {len(missing)} 条通道" if len(missing) > 3 else ""
        return (f"Stu 只读预检未通过，未写入工程。{shown}{more} 在新 PLC 中已不存在，"
                "本次同步仍会保留旧通道。请先处理拦截项并勾选对应的删除或改名，或恢复 PLC 变量后重新对比。")
    reasons = {"tag_not_found": "符号树中找不到标签", "tag_excluded": "标签已被排除",
               "casefold_alias_collision": "实时库名称重名", "invalid_alias": "实时库名称无效",
               "existing_variable_type_mismatch": "已有变量类型不符",
               "existing_channel_type_mismatch": "请同时处理该通道的类型或读写权限变化",
               "new_tree_would_orphan_channel": "请核对新 PLC 中已不存在的旧通道"}
    details = []
    for key, default in (("naming_conflicts", "选点或命名冲突"), ("unsupported_types", "不支持的通道类型")):
        for issue in plan.get(key, []):
            if isinstance(issue, str):
                issue = {"tag": issue}
            tag = issue.get("tag") or issue.get("var_name") or ""
            reason = issue.get("reason") or issue.get("type") or ""
            text = reasons.get(reason, default)
            code = reason and reason not in ("existing_channel_type_mismatch", "new_tree_would_orphan_channel")
            details.append(f"{tag} {text}" + (f"（{reason}）" if code else ""))
    if not details:
        details = plan.get("errors") or errors or ["请核对选点、变量名和通道类型"]
        if isinstance(details, str):
            details = [details]
    summary = "；".join(user_message(item)[:140] for item in details[:3])
    if len(details) > 3:
        summary += f" 等共 {len(details)} 项"
    return f"Stu 只读预检未通过，未写入工程。{summary}"


class _BridgeScript:
    def __get__(self, instance, owner):
        return bridge_root() / "run.ps1"


class StuBridge:
    """Bound Stu client. An injected runner(command, **options) never invokes PowerShell.

    The single-argument constructor retains the original unbound integration hooks.
    Only from_binding enables the packaged skill, with an explicit online_stu binding.
    """
    SCRIPT = _BridgeScript()
    SYNC = "sync-plc-online sync"
    DRIVER = "siemens-s7plus"
    # The integration API calls this read. The installed Stu CLI calls it inspect.
    STATE = "project-lifecycle-state"
    REOPEN = "project-reopen"
    CLOSE = "project-close-clean"
    OPEN = "project-open-closed"
    NATIVE = {STATE: STATE, REOPEN: REOPEN, "device-catalog": "device-catalog", "data-catalog": "data-catalog",
              "data-reference-read": "data-reference-inspect",
              "data-rename-referenced": "data-rename-referenced",
              "compile": "compile", "project-save": "project-save"}

    def __init__(self, runner: Callable):
        self.runner = runner
        self.bound = False
        self.last_evidence = None
        self._uncertain = False
        self._session = None
        self._ui_path = None
        self._catalog_ready = False
        self._last_catalogs = self._pin = self._verified_report = None
        self._verified_catalogs = {}

    @classmethod
    def from_binding(cls, binding: BindingConfig, runner=None, *, work_dir=None):
        if binding.hmi_mode != "online_stu" or binding.hmi_platform != "mcgs_stu":
            raise ValueError("仅 online_stu 绑定可以接入已连接的 Stu")
        bridge = cls(runner)
        bridge.bound = True
        bridge.binding = binding
        bridge.project = binding.hmi_project_path
        bridge.device = binding.hmi_device
        bridge.policy = binding.s7plus_direction_policy
        bridge.connection = binding.hmi_options.get("connection")
        bridge.cache = binding.hmi_options.get("aglink_cache")
        bridge.work_dir = Path(work_dir).resolve() if work_dir else None
        if (not isinstance(bridge.connection, str) or not bridge.connection.strip()
                or Path(bridge.project).suffix.lower() != ".mcs"):
            raise ValueError("Stu 需要 connection 和 .MCS 工程")
        if runner is None:
            if not all(Path(p).is_absolute() for p in (bridge.project, bridge.connection)):
                raise ValueError("Stu 工程及连接必须使用绝对路径")
            bridge.runner = bridge._run
            bridge._connection_sha = None
        return bridge

    def _device_candidates(self, devices):
        options = self.binding.hmi_options
        path = getattr(self, "_target_path", None)
        if path:
            options = dict(options, full_path=path)
        return device_candidates(devices, self.device, options)

    def _pin_device_path(self, target):
        """Keep the native parent chain across scans, unsaved edits and rereads."""
        path = target.get("full_path")
        previous = getattr(self, "_target_path", None)
        requested = self.binding.hmi_options.get("full_path")
        if path is None and not requested and previous is None:
            return
        if (not isinstance(path, (tuple, list)) or not path
                or any(not isinstance(p, str) or not p.strip() or "\0" in p for p in path)
                or path[-1] != target.get("name")
                or target.get("parent_name", path[-2] if len(path) > 1 else "") != (path[-2] if len(path) > 1 else "")
                or type(target.get("depth", 0)) is not int or target.get("depth", len(path) - 1) != len(path) - 1
                or previous is not None and tuple(path) != previous):
            raise ValueError("Stu 设备完整路径缺失或父链已变化，禁止继续操作")
        if requested and not device_candidates([target], self.device, self.binding.hmi_options):
            raise ValueError("Stu 设备完整路径与绑定不一致")
        self._target_path = tuple(path)

    def _native_target(self):
        path = getattr(self, "_target_path", None)
        if path:
            return dict(device="/".join(path), full_path=list(path))
        options = self.binding.hmi_options
        target = dict(device=device_selector(self.device, options))
        requested = options.get("full_path")
        if requested:
            target["full_path"] = (requested.replace("\\", "/").split("/") if isinstance(requested, str)
                                   else list(requested))
        return target

    def build_command(self, command, directory, *, spec=None, dry_run=True):
        """Build a fixed argument vector only. No shell, arbitrary flags or editor startup."""
        folder = Path(directory)
        if command == self.CLOSE:
            # The installed dispatcher only exposes the combined reopen. Use
            # its own Stu client and verified queue for the individual close.
            return [sys.executable, "-I", "-B", "-X", "utf8",
                    str(Path(__file__).with_name("mcgs_stu_bridge.py").resolve()),
                    self.CLOSE, self.connection, self.project]
        argv = bridge_command(self.SCRIPT.parent)
        if command == self.SYNC:
            selector = self._native_target()
            target = selector["device"]
            argv += ["sync-plc-online", "sync", "--driver", self.DRIVER, "--connection", self.connection,
                     "--project", self.project, "--device=" + target, "--aglink-cache", self.cache,
                     "--tags-file", str(folder / "tags.json"), "--out-dir", str(folder), "--timeout", "180"]
            if "full_path" in selector:
                argv.append("--stu-device-path=" + json.dumps(selector["full_path"], ensure_ascii=False, separators=(",", ":")))
            if self.policy == "native":
                argv.extend(["--s7plus-direction-policy", "native"])
            if dry_run:
                argv.append("--dry-run")
        else:
            argv += ["native-engineering", "--family", "stu", "--connection", self.connection,
                     self.NATIVE[command], "--project", self.project, "--timeout", "180"]
            if spec is not None:
                argv += ["--spec", str(folder / "spec.json")]
        return argv

    def _run(self, command, *, spec=None, tags=None, dry_run=True, driver=None):
        if command == self.SYNC and (driver != self.DRIVER or not Path(self.cache).is_absolute()):
            raise ValueError("在线同步只使用绑定中的 S7Plus 原厂缓存绝对路径")
        if command == self.SYNC:
            # Direct native callers can enter without the adapter's catalogue
            # read. Consume a fresh, validated device identity for each sync.
            if not self._catalog_ready:
                self.device_catalog()
            self._catalog_ready = False
        connection_sha = hashlib.sha256(Path(self.connection).read_bytes()).digest()
        if self._connection_sha is None:
            self._connection_sha = connection_sha
        if self._connection_sha != connection_sha:
            raise RuntimeError("Stu 连接已变化，禁止继续当前操作")
        if self.work_dir:
            self.work_dir.mkdir(parents=True, exist_ok=True)
        folder = Path(mkdtemp(prefix="stu-", dir=self.work_dir)).resolve()
        self.last_evidence = folder
        for filename, value in (("spec.json", spec), ("tags.json", tags)):
            if value is not None:
                (folder / filename).write_text(encode(value), encoding="utf-8")
        argv = self.build_command(command, folder, spec=spec, dry_run=dry_run)
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
        env.pop("PLCMCGSSYNC_STU_REVIEW", None)
        if command != self.CLOSE:
            argv = direct_argv(self.SCRIPT, *argv[argv.index("-File") + 2:])
        if command != self.SYNC:
            # Retain a known request ID even if the native client times out.
            argv += ["--id", folder.name]
        else:
            key = os.urandom(32)
            env["PLCMCGSSYNC_STU_KEY"] = key.hex()
            pin, self._pin = self._pin, None
            if pin is not None and not dry_run:
                kinds = pin.pop("kinds")
                if {t["var_name"] for t in tags} != kinds.keys():
                    raise ValueError("提交选点与审批变量名不一致")
                pin["selected"] = {t["tag"]: [t["var_name"], kinds[t["var_name"]], t["rw_dir"]]
                                   for t in tags}
                (folder / "review.json").write_text(encode(pin), encoding="utf-8")
                env["PLCMCGSSYNC_STU_REVIEW"] = digest(pin)
        from engine.core.sync_trace import stage, current_scan
        from contextlib import nullcontext
        field = {self.SYNC: "dry_sync_ms" if dry_run else "write_sync_ms",
                 "device-catalog": "device_catalog_ms", "data-catalog": "data_catalog_ms"}.get(command)
        with stage(field) if field else nullcontext():
            timeout = 1800 if command == self.SYNC else 240
            trace = current_scan()
            lifecycle_read = getattr(self, "_warm_reads", False) and command in (
                self.STATE, "device-catalog", "data-catalog", "data-reference-read")
            if lifecycle_read or command in getattr(self, "_warm_commands", ()) or (trace and trace.fast and command in (
                    self.SYNC, self.STATE, "device-catalog", "data-catalog")):
                from .stu_daemon import run_stu
                process = run_stu(argv, cwd=folder, env=env, timeout=timeout)
            else:
                process = subprocess.run(
                    argv, cwd=folder, shell=False, stdin=subprocess.DEVNULL, capture_output=True,
                    env=env, encoding="utf-8-sig", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=timeout)
        (folder / "stdout.json").write_text(process.stdout, encoding="utf-8")
        if process.stderr:
            (folder / "stderr.txt").write_text(process.stderr, encoding="utf-8")
        try:
            unchanged = hashlib.sha256(Path(self.connection).read_bytes()).digest() == connection_sha
        except OSError:
            unchanged = False
        if not unchanged or (process.returncode != 0 and command != self.STATE):
            if unchanged and command == self.SYNC:
                conflict = self._readonly_plan_error(folder, dry_run, pin=pin)
                if conflict:
                    raise conflict
            reason = "连接已变化" if not unchanged else "命令结果未确认"
            if command == self.SYNC and unchanged:
                from .stu_sync_receipts import failed_phase
                reason = failed_phase(folder)
            raise RuntimeError(f"Stu {reason}，请核对原请求，禁止重放。回执编号 {folder.name}")
        if command == self.SYNC:
            from .stu_sync_receipts import confirm_report
            try:
                return confirm_report(self, folder, dry_run, tags, key=key, catalogs=self._verified_catalogs,
                                      reuse=(pin or {}).get("reuse"))
            except (RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
                detail = str(exc) if isinstance(exc, RuntimeError) else "原厂回执缺失或格式不符"
                raise RuntimeError(f"Stu {detail}，请核对原请求，禁止重放。回执编号 {folder.name}") from exc
        report = json.loads(process.stdout)
        if report.get("operation_id" if command == self.REOPEN else "request_id") != folder.name:
            raise RuntimeError(f"Stu 回执与原请求 ID 不符。回执目录 {folder}")
        if command == self.STATE and process.returncode and not self._opening(report):
            raise RuntimeError(f"Stu 工程状态读取失败，请检查 {folder}")
        return report

    def _readonly_plan_error(self, folder, dry_run, *, pin=None):
        """Only the complete, same-session, read-only 01..04 sequence is conclusive."""
        def load(name):
            path = folder / (name + ".json")
            if path.resolve(strict=True).parent != folder.resolve(strict=True):
                raise ValueError("回执路径不符")
            return json.loads(path.read_text(encoding="utf-8-sig"))

        def unsafe(row):
            return (any(row.get(k, False) is not False for k in (
                "write_attempted", "saved", "tree_published", "native_result_may_be_partial",
                "native_outcome_unknown", "project_saved", "automatic_retry"))
                or "transport_state" in row or row.get("variables_created", 0) != 0
                or row.get("channels_added", 0) != 0)

        try:
            report = load("online_sync_report")
            if (report != load("stdout") or report["ok"] is not False or unsafe(report)
                    or report["driver"] != self.DRIVER or report["device"] != self.device
                    or report["dry_run"] is not dry_run or Path(report["project"]) != Path(self.project)):
                return None
            stages = report["stages"]
            ops = {"01_capabilities": "capabilities", "02_device_catalog_before": "device-catalog",
                   "04_device_s7plus_plan": "device-s7plus-plan"}
            ops.update({k: "data-catalog" for k in stages if re.fullmatch(r"03_data_catalog_before_\d{6}", k)})
            # Never follow an arbitrary path from the summary, or overlook a
            # later import/save receipt omitted from a partial summary.
            if ("03_data_catalog_before_000000" not in ops or not ops.keys() <= stages.keys()
                    or stages.keys() - ops.keys() - {"source", "direction_policy"}
                    or {p.stem for p in folder.glob("[0-9]*.json")} != ops.keys()
                    or any(unsafe(s) for s in stages.values())):
                return None
            plan, device, clean = None, None, True
            devices, records = [], []
            for key, op in sorted(ops.items()):
                summary = stages[key]
                if Path(summary["receipt"]) != folder / (key + ".json") or summary["ok"] is not True:
                    return None
                row = load(key)
                self._identity(row, op)
                # Catalogues omit write_attempted by design. The planner must
                # explicitly attest false in addition to read_only.
                if (not all(self._session) or row.get("read_only") is not True or unsafe(row)
                        or any(row.get(k) != summary.get(k) for k in ("status", "operation_phase"))):
                    return None
                if op == "device-catalog":
                    devices = row.get("devices", [])
                    matches = self._device_candidates(row.get("devices", []))
                    device = matches[0] if len(matches) == 1 else None
                    clean = row.get("device_doc_dirty") == 0
                if op == "data-catalog":
                    clean = clean and row.get("data_module_dirty") == 0
                    if pin and dry_run:
                        clean = (clean and row.get("offset") == len(records)
                                 and row.get("data_count") == pin["count"])
                        records.extend(row["records"])
                        clean = clean and row["next_offset"] == (None if len(records) == pin["count"] else len(records))
                if op == "device-s7plus-plan":
                    plan = row
            if (not plan or plan["write_attempted"] is not False or plan["device"] != self.device
                    or getattr(self, "_target_path", None) and plan.get("full_path") != list(self._target_path)):
                return None
            if (plan["status"] in ("plan_conflicts", "no_selected_channels")
                    and plan["operation_phase"] == "build_channel_plan"):
                if pin and dry_run and (not clean or digest(devices) != pin["devices"]
                                        or digest(records) != pin["records"]):
                    return StuPlanConflict(f"Stu 只读预检期间设备通道或实时库已改变，未写入工程。{REFRESH}")
                conflict = StuPlanConflict(_plan_message(plan, report.get("errors")))
                if dry_run and clean:
                    conflict.plan = plan
                return conflict
            if (plan["status"] == "planned" and plan["operation_phase"] == "complete"
                    and plan.get("apply_available") is False):
                empty = (clean and device and device.get("modified") is False and device.get("bound_channel_count") == 0
                         and device.get("channel_count") == 0 and device.get("channels") == []
                         and plan.get("channels_before_count") == 0 and plan.get("native_result_may_be_partial") is False
                         and plan.get("naming_conflicts") == [] and plan.get("unsupported_types") == [])
                return _unavailable(plan, self.binding.plc_cpu, self.device, self._session, empty=empty)
            if (dry_run and plan["status"] == "planned" and plan["operation_phase"] == "complete"
                    and report.get("errors")):
                return StuPlanConflict(_plan_message(plan, report["errors"]))
            return None
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
            # Missing, malformed or contradictory evidence is never a safe failure.
            return None

    def _opening(self, report):
        # During native open the app knows the path before the root document
        # does. This exact read-only mismatch is a wait condition, never success.
        if not isinstance(report, dict) or report.get("ok") is not False:
            return False
        state = report.get("native_receipt", {})
        return (report.get("status") == "native_receipt_identity_mismatch"
                and report.get("mismatches") == ["project_path"] and isinstance(state, dict)
                and state.get("ok") is True and state.get("op") == self.STATE
                and state.get("engine_family") == "McgsStu" and state.get("read_only") is True
                and state.get("write_attempted") is False and state.get("open_in_progress") is True
                and state.get("project_path") == "" and state.get("verified_same_project") is False
                and all(Path(state.get(k) or "").resolve() == Path(self.project).resolve()
                        for k in ("expected_project", "application_project_path")))

    def wait_until_ready(self, timeout=90):
        """Poll only the native lifecycle reader. Never retry an edit or dismiss dialogs."""
        if not self.bound or self._uncertain or type(timeout) is not int or not 0 <= timeout <= 600:
            raise ValueError("需要状态明确的 Stu 连接及 0 至 600 秒的等待时间")
        deadline = time.monotonic() + timeout
        pending = 0
        while True:
            report = self.runner(self.STATE)
            if not self._opening(report):
                self._identity(report, self.STATE)
                if (report.get("lifecycle_state") != "open" or report.get("read_only") is not True
                        or report.get("write_attempted") is not False or report.get("roots_agree") is not True
                        or report.get("current_root_present") is not True
                        or report.get("canonical_root_present") is not True
                        or report.get("project_file_available") is not True
                        or report.get("verified_same_project") is not True
                        or report.get("open_in_progress") is not False):
                    raise RuntimeError("原厂未确认 Stu 工程打开完成")
                return dict(report, pending_open_reads=pending)
            pending += 1
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Stu 仍在打开指定工程，请检查是否存在待处理提示，未提交写入")
            time.sleep(min(2, remaining))

    def close_editor(self, *, stu_pid, creation_filetime, timeout=30):
        """Request one normal exit for the caller-owned process, never force, save or discard."""
        if (not self.bound or self._uncertain or type(stu_pid) is not int or stu_pid <= 0
                or type(creation_filetime) is not int or creation_filetime <= 0
                or type(timeout) is not int or not 1 <= timeout <= 120):
            raise ValueError("退出需指定已启动的 Stu PID、创建时间和有效等待时间")
        connection = json.loads(Path(self.connection).read_bytes())
        target = connection["target"]
        editor = Path(target["editor"])
        if (connection.get("family") != "stu" or connection.get("status") != "connected"
                or not editor.is_absolute() or editor.name.casefold() != "mcgssetstu.exe"
                or target.get("pid") != stu_pid or target.get("creation_filetime") != creation_filetime):
            raise ValueError("退出目标与本次 Stu 启动记录不符")
        device, data = self.catalogs()
        if device.get("device_doc_dirty") != 0 or data.get("data_module_dirty") != 0:
            raise RuntimeError("设备或数据库有未保存修改，禁止退出")
        state = self.wait_until_ready(0)
        if (state.get("process_id") != stu_pid or state.get("creation_filetime") != creation_filetime
                or state.get("root_modified") not in (False, None)):
            raise RuntimeError("Stu 进程已变化或根文档有未保存修改")
        # The state reader can return null for root_modified. The native close
        # checks the root and every child document again before releasing them.
        from .mcgs_stu_bridge import _released
        close = self.close_project_clean()
        if not _released(Path(self.project)):
            raise RuntimeError("Stu 工程未独占释放，禁止退出")
        self._uncertain = True
        outcome = self._request_exit(stu_pid, creation_filetime, editor, timeout)
        return dict(outcome, project=self.project, lifecycle_request_id=state.get("request_id"),
                    root_modified=state.get("root_modified"), device_dirty=0, data_dirty=0, close=close)

    @staticmethod
    def exit_result(*, stu_pid, creation_filetime):
        """Observe only. A replacement PID must never receive a close request."""
        from engine.core.orchestrator import _stu_processes
        if type(stu_pid) is not int or stu_pid <= 0 or type(creation_filetime) is not int or creation_filetime <= 0:
            raise ValueError("需提供原 Stu PID 和创建时间")
        current = _stu_processes().get(stu_pid)
        return dict(pid=stu_pid, creation_filetime=creation_filetime,
                    exited=current != creation_filetime, pid_reused=current not in (None, creation_filetime),
                    read_only=True, exit_code=None)

    @staticmethod
    def _request_exit(stu_pid, creation_filetime, editor, timeout):
        script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$q = [Console]::In.ReadToEnd() | ConvertFrom-Json
$p = Get-Process -Id $q.pid -ErrorAction Stop
if ($p.ProcessName -ne 'McgsSetStu' -or $p.Path -ne $q.editor -or
    $p.StartTime.ToUniversalTime().ToFileTimeUtc() -ne [long]$q.created) { throw 'Stu identity mismatch' }
if (-not $p.CloseMainWindow()) { throw 'Stu normal exit request was not accepted' }
$exited = $p.WaitForExit([int]$q.wait)
$code = if ($exited) { $p.ExitCode } else { $null }
@{pid=$p.Id; exited=$exited; exit_code=$code} | ConvertTo-Json -Compress
"""
        payload = dict(pid=stu_pid, created=str(creation_filetime), editor=str(editor), wait=timeout * 1000)
        proc = subprocess.run([powershell_executable(), "-NonInteractive", "-NoProfile",
                               "-ExecutionPolicy", "Bypass", "-Command", script],
                              input=json.dumps(payload), encoding="utf-8", errors="replace", capture_output=True,
                              timeout=timeout + 10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode:
            raise RuntimeError(f"未确认 Stu 正常退出，禁止自动重试或强杀。{proc.stderr[-480:]}")
        result = json.loads(proc.stdout)
        if result.get("pid") == stu_pid and result.get("exited") is False:
            return dict(result, creation_filetime=creation_filetime, method="CloseMainWindow",
                        status="exit_pending", automatic_retry=False, forced=False)
        if result.get("pid") != stu_pid or result.get("exited") is not True or result.get("exit_code") != 0:
            raise RuntimeError(f"Stu 退出回执异常 {result}")
        return dict(result, creation_filetime=creation_filetime, method="CloseMainWindow", forced=False)

    def _call(self, command, **options):
        if self._uncertain:
            raise RuntimeError("上次原生请求结果未确认，请按原请求 ID 和 SHA 查询，禁止重放")
        try:
            receipt = self.runner(command, **options)
            if (not isinstance(receipt, dict) or receipt.get("ok") is not True
                    or receipt.get("native_result_may_be_partial", False) is not False
                    or receipt.get("native_outcome_unknown", False) is not False):
                state = receipt if isinstance(receipt, dict) else {}
                if isinstance(state.get("transport_state"), dict):
                    state = state["transport_state"]
                raise RuntimeError(f"Stu {command} 失败或结果未确认，禁止重放。"
                                   f"原请求 {state.get('request_id')} {state.get('queue_request_sha256')}")
            if command != self.SYNC:
                self._identity(receipt, self.NATIVE[command])
            return receipt
        except StuPlanConflict:
            raise
        except (subprocess.TimeoutExpired, TimeoutError) as exc:
            self._uncertain = True
            raise RuntimeError(f"Stu {command} 超时，执行状态未知，禁止重放。回执目录 {self.last_evidence}") from exc
        except Exception:
            self._uncertain = True
            raise

    def _identity(self, receipt, operation):
        closed = (isinstance(receipt, dict) and operation in (self.STATE, self.CLOSE)
                  and receipt.get("lifecycle_state") == "closed")
        paths = ("expected_project",) if closed else ("project_path", "application_project_path")
        if (not isinstance(receipt, dict) or receipt.get("ok") is not True
                or receipt.get("op") != operation or receipt.get("engine_family") != "McgsStu"
                or receipt.get("native_result_may_be_partial", False) is not False
                or receipt.get("native_outcome_unknown", False) is not False
                or any(not isinstance(receipt.get(k), str) or Path(receipt[k]).resolve() != Path(self.project).resolve()
                       for k in paths)):
            raise RuntimeError(f"Stu {operation} 回执身份不符")
        session = tuple(receipt.get(k) for k in SESSION_KEYS)
        if self._session is not None and self._session != session:
            raise RuntimeError(f"Stu 编辑器进程、线程或引擎连接已变化。{REFRESH}")
        self._session = session

    def _check_transition(self, receipt, *, closing):
        self._identity(receipt, self.CLOSE if closing else self.OPEN)
        before, after = receipt.get("state_before", {}), receipt.get("state_after", {})
        verb, status, kind = ("close", "project_closed", "closed") if closing else ("open", "project_opened", "open")
        if (receipt.get("status") != status or receipt.get("operation_phase") != "complete"
                or receipt.get(verb + "_entered") is not True or receipt.get(verb + "_returned") is not True
                or receipt.get("close_confirmed_empty" if closing else "open_confirmed_same_project") is not True
                or receipt.get("lifecycle_state") != kind or after.get("lifecycle_state") != kind
                or before.get("roots_agree") is not True or after.get("roots_agree") is not True
                or after.get("open_in_progress") is not False
                or any(after.get(k) is not (not closing) or receipt.get(k) is not (not closing)
                       for k in ("current_root_present", "canonical_root_present"))
                or (before if closing else after).get("verified_same_project") is not True
                or closing and before.get("root_modified") is not False):
            raise RuntimeError("Stu 关闭或重开未获得原生工程根和保存状态证明，禁止重发")

    def _transition(self, command):
        if not self.bound or self._uncertain:
            raise RuntimeError("仅支持已连接且状态明确的 Stu 工程")
        self.wait_until_ready(0)
        self._uncertain = True
        result = self.runner(command)
        if result.get("ok") is not True:
            raise RuntimeError(f"Stu 生命周期结果未确认，请查原请求 {self.last_evidence}")
        if command == self.REOPEN:
            if result.get("status") != "same_project_reopened" or Path(result.get("project") or "").resolve() != Path(self.project).resolve():
                raise RuntimeError("Stu 重开目标不符")
            for phase in ("close", "open"):
                row = result[phase]
                expected = result["requests"][phase]
                if (row.get("request_id") != expected["request_id"]
                        or row.get("queue_request_sha256") != expected["request_sha256"]):
                    raise RuntimeError("重开阶段请求 ID 或 SHA-256 不匹配")
                self._check_transition(row, closing=phase == "close")
        else:
            self._check_transition(result, closing=True)
        self._uncertain = False
        return result

    def reopen_project(self):
        """Use the installed skill's two-stage native reopen journal."""
        return self._transition(self.REOPEN)

    def closed_state(self):
        state = self._call(self.STATE)
        if (state.get("read_only") is not True or state.get("write_attempted") is not False
                or state.get("lifecycle_state") != "closed" or state.get("roots_agree") is not True
                or any(state.get(k) is not False for k in
                       ("current_root_present", "canonical_root_present", "open_in_progress"))):
            raise RuntimeError("未确认 Stu 两个工程根均为空")
        return state

    def close_project_clean(self):
        result = self._transition(self.CLOSE)
        return dict(result, independent_state=self.closed_state())

    def _verify_ui(self, path, *, module=None):
        """Pin the driver actually reported by this connected Stu session."""
        from .driver_registry import verify_ui_driver

        if not isinstance(path, str) or not path or "\x00" in path:
            raise ValueError("缺少有效的 Stu 驱动模块路径")
        verify_ui_driver(self.binding, path)
        actual = PureWindowsPath(path)
        if module is not None:
            verify_ui_driver(self.binding, module)
        if self._ui_path is not None and (
                self._ui_path.name.casefold() != actual.name.casefold()
                or self._ui_path.is_absolute() and actual.is_absolute() and self._ui_path != actual):
            raise ValueError("Stu 会话中的驱动模块路径发生变化")
        if self._ui_path is None or actual.is_absolute():
            self._ui_path = actual

    def device_catalog(self):
        self._catalog_ready = False
        result = self._call("device-catalog", spec={"include_channels": True})
        self._validate_device_catalog(result)
        self._catalog_ready = True
        return result

    def _validate_device_catalog(self, result):
        devices = result.get("devices")
        if (result.get("read_only") is not True or result.get("write_attempted", False) is not False
                or not isinstance(devices, list)
                or any(type(result.get(key)) is not int or result[key] != len(devices)
                       for key in ("device_count", "total_device_count"))
                or not all(isinstance(d, dict) for d in devices)):
            raise RuntimeError("Stu 设备目录不完整")
        matches = self._device_candidates(devices)
        if (len(matches) != 1 or matches[0].get("is_tag_device") is not True
                or not isinstance(matches[0].get("ui_path"), str)):
            raise RuntimeError("Stu S7Plus 设备或驱动不匹配")
        selected = matches[0]
        self._pin_device_path(selected)
        self._verify_ui(selected["ui_path"], module=selected.get("ui_module"))
        self.device = selected["name"]
        rows = selected.get("channels")
        if (not isinstance(rows, list) or type(selected.get("channel_count")) is not int
                or selected["channel_count"] != len(rows) or not valid_vector_indices(rows)):
            raise RuntimeError("Stu 通道目录不完整")
        seen, indices = set(), set()
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get("tag_name"), str)
                    or row.get("ch_index") != -2 and (not row["tag_name"] or row["tag_name"].casefold() in seen)
                    or not isinstance(row.get("var_name"), str)
                    or any(type(row.get(k)) is not int for k in ("vector_index", "ch_index", "rw_dir", "var_type", "data_type"))
                    or row["ch_index"] in indices
                    or not valid_channel_index(row["ch_index"])):
                raise RuntimeError("Stu 通道身份或顺序不符")
            if row["ch_index"] != -2:
                seen.add(row["tag_name"].casefold())
            indices.add(row["ch_index"])

    def data_catalog(self):
        rows, names, identities = [], set(), set()
        self._pages = []
        total = dirty = None
        while True:
            offset = len(rows)
            result = self._call("data-catalog", spec={"offset": offset, "limit": 2048})
            self._pages.append(result)
            page = result.get("records")
            count, state = result.get("data_count"), result.get("data_module_dirty")
            if (result.get("read_only") is not True or result.get("write_attempted", False) is not False
                    or not isinstance(page, list)
                    or type(count) is not int or type(state) is not int or state not in (0, 1)
                    or type(result.get("offset")) is not int or result["offset"] != offset
                    or "next_offset" not in result or offset + len(page) > count
                    or total is not None and (count, state) != (total, dirty)):
                raise RuntimeError("Stu 数据目录分页不完整或读取期间发生变化")
            total, dirty = count, state
            for row in page:
                if (not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"]
                        or any(type(row.get(k)) is not int for k in ("index", "native_id", "native_type"))
                        or row["index"] != len(rows) or row["native_id"] in identities
                        or row["name"].casefold() in names):
                    raise RuntimeError("Stu 数据目录身份、名称或索引不符")
                names.add(row["name"].casefold())
                identities.add(row["native_id"])
                rows.append(row)
            following = result["next_offset"]
            if following is None and len(rows) == total:
                return dict(result, offset=0, records=rows)
            if not page or type(following) is not int or following != len(rows) or following >= total:
                raise RuntimeError("Stu 数据目录分页游标异常")

    def catalogs(self):
        self._last_catalogs = self.device_catalog(), self.data_catalog()
        return self._last_catalogs

    def _check_snapshot(self, pair):
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or not all(isinstance(row, dict) for row in pair)):
            raise RuntimeError(f"缺少 McgsStu 设备或变量快照。{REFRESH}")
        device, data = pair
        self._identity(device, "device-catalog")
        self._identity(data, "data-catalog")
        if not self._session or not all(self._session):
            raise RuntimeError(f"无法核实 McgsStu 当前连接，请确认已打开绑定的工程。{REFRESH}")
        self._validate_device_catalog(device)
        verify_data_catalog(data)
        return device, data

    def pin_sync(self, items, *, aliases, project_sha256, catalogs=None):
        """Bind this one import to the reviewed preimage, verified again before 05."""
        if not hasattr(self, "_connection_sha"):
            return  # an injected runner has no child process
        self._pin = None
        self._catalog_ready = False
        pair = catalogs if catalogs is not None else self._last_catalogs
        device, data = self._check_snapshot(pair)
        from engine.core.sync_trace import current_scan
        trace = current_scan()
        if dirty_modules(device, data):
            # Saving may finish while PLC collection runs. Re-read ONCE on
            # this connection. Never save, clear a flag or retry a mutation.
            fresh = self.catalogs()
            dev, var = self._check_snapshot(fresh)
            require_saved(dev, var)
            if (dev["devices"] != device["devices"] or var["records"] != data["records"]
                    or file_sha(self.project) != project_sha256):
                raise RuntimeError(f"保存期间 McgsStu 工程、通道或变量已改变。{REFRESH}")
            device, data = dev, var
            if trace and trace.preimage and pair is trace.preimage[1]:
                trace.preimage = (trace.preimage[0], fresh)
                # The old 03 page signatures belong to the dirty snapshot.
                trace.prefetched_catalogs = None
        target, = self._device_candidates(device["devices"])
        connection_sha = bytes.fromhex(file_sha(self.connection))
        if self._connection_sha is not None and connection_sha != self._connection_sha:
            raise RuntimeError("Stu 连接已变化，禁止继续当前操作")
        self._connection_sha = connection_sha
        self._pin = dict(
            session=list(self._session), device=self.device, cpu=self.binding.plc_cpu, aliases=aliases,
            device_options={k: self.binding.hmi_options[k] for k in ("device_row", "full_path")
                            if k in self.binding.hmi_options},
            devices=digest(device["devices"]), records=digest(data["records"]), count=data["data_count"],
            channel_count=target["channel_count"], project_sha=project_sha256, cache=self.cache,
            cache_sha=file_sha(self.cache), connection=self.connection, connection_sha=connection_sha.hex(),
            kinds={item.hmi_var_name: item.new_tag.mcgs_kind for item in items})
        if getattr(self, "_target_path", None):
            self._pin["device_options"]["full_path"] = list(self._target_path)
        if (trace and trace.fast and trace.auto_route and trace.pins and trace.preimage
                and catalogs is trace.preimage[1] and trace.prefetched_catalogs):
            # Keep original page boundaries and request IDs. A collapsed data
            # catalog cannot serve as a signed set of queue responses.
            self._pin.update(fast=True, pins=trace.pins, before=[device, *trace.prefetched_catalogs[2]])
        self._catalog_ready = True

    def verified_catalogs(self, report, *, after):
        """Never reuse an unrelated, unsealed, incomplete or failed command."""
        if (self._uncertain or report is not self._verified_report
                or after not in self._verified_catalogs):
            return None
        if bytes.fromhex(file_sha(self.connection)) != self._connection_sha:
            self._uncertain = True
            raise RuntimeError("Stu 回读后连接已变化，请核对原请求，禁止重放")
        return self._verified_catalogs[after]

    @staticmethod
    def _check_compile(receipt, before=None, delta=None):
        from collections import Counter

        def diagnostics(report):
            if (not isinstance(report, dict) or report.get("ok", True) is not True
                    or type(report.get("errors")) is not int or report["errors"] < 0
                    or report.get("native_result_may_be_partial") is True):
                raise RuntimeError("原厂 F4 未完整验证，禁止保存")
            if report["errors"] == 0:
                if report.get("native_compile_verified") is not True:
                    raise RuntimeError("原厂 F4 未完整验证，禁止保存")
                return Counter()
            rows = report.get("diagnostics")
            if (not isinstance(rows, list) or (report.get("native_compile_executed") is not True
                                                and report.get("native_compile_verified") is not True)):
                raise RuntimeError("未取得原厂 F4 的完整错误明细，禁止保存")
            result = Counter(json.dumps(row, sort_keys=True) for row in rows
                             if not isinstance(row, dict) or str(row.get("severity", "")).strip().casefold()
                             not in ("warning", "info", "警告", "提示", "信息"))
            if sum(result.values()) != report["errors"]:
                raise RuntimeError("原厂 F4 错误明细与总数不符，禁止保存")
            return result

        after = diagnostics(receipt)
        if before is None:
            if receipt["errors"]:
                raise RuntimeError("原厂 F4 存在错误且无原始编译记录，禁止保存")
            return
        prior = diagnostics(before)
        expected = dict(errors_before=before["errors"], errors_after=receipt["errors"], new_errors=0)
        if (receipt["errors"] > before["errors"] or receipt["errors"] and after - prior
                or not isinstance(delta, dict)
                or any(type(delta.get(k)) is not int or delta[k] != v for k, v in expected.items())):
            raise RuntimeError("原厂 F4 新增错误或前后编译记录不符，禁止保存")

    @staticmethod
    def _check_save(receipt, *, data):
        if "channel_obj_ids_verified" in receipt or "ids_reindexed" in receipt:
            from .stu_reindex import verify_save
            verify_save(receipt)
        if (receipt.get("status") != "project_saved" or receipt.get("project_saved") is not True
                or receipt.get("device_module_saved") is not True
                or data and receipt.get("data_module_saved") is not True
                or any(receipt.get(k) is not False for k in
                       ("device_dirty_after", "data_dirty_after", "root_dirty_after"))):
            raise RuntimeError("Stu 文档保存未验证或仍为脏状态")

    def compile(self, **options):
        result = self._call("compile", **options) if self.bound else self.runner("compile", **options)
        self._check_compile(result)
        return result

    def check_and_save(self, **options):
        self.compile(**options)
        if not self.bound:
            return self.runner("project-save", **options)
        result = self._call("project-save", spec={"save_device": True, "save_data": True})
        self._check_save(result, data=True)
        return result

    def project_save(self):
        """Always check this exact active project immediately before a standalone save."""
        return self.check_and_save()

    def online(self, **options):
        self._verified_catalogs = {}
        self._verified_report = None
        if not self.bound:
            return self.runner(self.SYNC, driver=self.DRIVER, **options)
        tags, dry_run = options.get("tags"), options.get("dry_run", True)
        if (options.keys() - {"tags", "dry_run"} or type(dry_run) is not bool
                or not isinstance(tags, list) or not tags or not isinstance(self.cache, str)
                or Path(self.cache).suffix.lower() != ".aglink"):
            raise ValueError("Stu 同步需要原厂 aglink_cache 及非空精确选点")
        selected = {}
        for item in tags:
            if (not isinstance(item, dict) or item.keys() - {"tag", "var_name", "rw_dir"}
                    or not isinstance(item.get("tag"), str) or not item["tag"].strip() or item["tag"] in selected
                    or "var_name" in item and (not isinstance(item["var_name"], str)
                                               or not item["var_name"].strip() or item["var_name"].startswith("$"))
                    or "rw_dir" in item and (type(item["rw_dir"]) is not int or item["rw_dir"] not in (0, 1, 2))):
                raise ValueError("Stu 选点名称、方向或唯一性不符")
            selected[item["tag"]] = item
        report = self._call(self.SYNC, driver=self.DRIVER, tags=tags, dry_run=dry_run)
        try:
            self._verified_report = self._check_sync(report, selected, dry_run)
            return self._verified_report
        except (RuntimeError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if dry_run:
                raise
            self._uncertain = True
            raise RuntimeError(f"Stu 提交回执核验失败，请核对原请求，禁止重放。{exc}") from exc

    def _check_sync(self, report, selected, dry_run):
        stages = report.get("stages")
        if (report.get("driver") != self.DRIVER or report.get("device") != self.device
                or report.get("dry_run") is not dry_run or report.get("errors") != []
                or not isinstance(report.get("project"), str) or Path(report["project"]).resolve() != Path(self.project).resolve()
                or not isinstance(stages, dict)):
            raise RuntimeError("Stu 同步报告缺失或工程、设备、模式不符")
        plan = stages.get("04_device_s7plus_plan", {})
        if (not isinstance(plan, dict) or plan.get("ok") is not True or plan.get("status") != "planned"
                or plan.get("write_attempted") is not False or plan.get("read_only") is not True):
            raise RuntimeError("Stu 未返回已核验的选点计划")
        if not publication_released(plan):
            raise RuntimeError("Stu 预检发布资源未确认释放，禁止继续或重放")
        if plan.get("apply_available") is not True:
            raise RuntimeError("Stu 原厂计划未确认可写，须核对设备工程键")
        policy = stages.get("direction_policy", {})
        if "driver_path" in policy:
            self._verify_ui(policy["driver_path"])
        for stage in (plan, stages.get("05_device_s7plus_import")):
            if not isinstance(stage, dict):
                continue
            if getattr(self, "_target_path", None) and stage.get("full_path") != list(self._target_path):
                raise RuntimeError("Stu 同步回执的设备父路径不符，禁止重放")
            if "ui_path" in stage:
                self._verify_ui(stage["ui_path"], module=stage.get("ui_module"))
            location = stage.get("driver_location")
            if isinstance(location, dict) and "image_path" in location:
                self._verify_ui(location["image_path"])
        rows = plan.get("channels")
        keys = ("var_name", "rw_dir") if self.policy == "tia" else ("var_name",)
        if isinstance(rows, list) and any(isinstance(r, dict) and (type(r.get("rw_dir")) is not int
                or r["rw_dir"] not in (0, 1, 2)) for r in rows):
            raise RuntimeError("Stu 计划通道读写方向与驱动不符")
        if (not isinstance(rows, list) or len(rows) != len(selected)
                or not all(isinstance(r, dict) and isinstance(r.get("tag"), str) for r in rows)
                or {r["tag"] for r in rows} != selected.keys()
                or any(k in selected[r["tag"]] and selected[r["tag"]][k] != r.get(k)
                       for r in rows for k in keys)):
            raise RuntimeError("Stu 计划与提交的精确选点或别名不符")
        if dry_run:
            if any(k in stages for k in ("05_device_s7plus_import", "06_compile", "07_project_save")):
                raise RuntimeError("Stu 预检返回了执行阶段")
            return report
        # sync-plc-online has already performed import -> F4 -> save -> readback.
        # Never submit a second save, even on a missing or uncertain receipt.
        applied = stages.get("05_device_s7plus_import", {})
        if (not isinstance(applied, dict) or applied.get("ok") is not True or applied.get("status") != "imported_unsaved"
                or applied.get("saved") is not False or applied.get("native_result_may_be_partial") is not False
                or applied.get("read_only") is not False or applied.get("write_attempted") is not True
                or applied.get("bindings_verified") is not True or applied.get("tree_published") is not True
                or applied.get("channels") != plan.get("channels")):
            raise RuntimeError("Stu 未确认完整内存导入")
        compiled, saved = stages.get("06_compile"), stages.get("07_project_save")
        self._identity(compiled, "compile")
        self._check_compile(compiled, stages.get("04c_compile_before"), stages.get("compile_delta"))
        self._identity(saved, "project-save")
        self._check_save(saved, data=plan.get("planned_variables_created", 1) != 0)
        if any(not isinstance(stages.get(k), dict) or stages[k].get("readback_ok") is not True
               for k in ("before_save_readback_verify", "readback_verify")):
            raise RuntimeError("Stu 保存前后通道与变量回读未通过")
        return report

    def offline(self, **options):
        if self.bound:
            raise ValueError("online_stu 连接不能切换到离线写入")
        return self.runner("sync-plc-offline", driver=self.DRIVER, **options)

    def references(self, **options):
        if not self.bound:
            return self.runner("data-reference-read", **options)
        var_id, kind, name = options.get("var_id"), options.get("native_type"), options.get("name")
        if (type(var_id) is not int or type(kind) is not int or not isinstance(name, str) or not name.strip()):
            raise ValueError("引用读取必须提供原生 ID、类型及准确变量名")
        spec = {"native_id": var_id, "native_type": kind, "name": name}
        result = self._call("data-reference-read", spec=spec)
        state, edges, record = (result.get(k) for k in ("before_reference", "registered_incoming_edges", "record"))
        if (result.get("read_only") is not True or result.get("write_attempted", False) is not False
                or not isinstance(record, dict)
                or any(type(record.get(k)) is not type(v) or record[k] != v for k, v in spec.items())
                or not isinstance(state, dict) or not {"target_linker", "first_reference_linker", "status"} <= state.keys()
                or not isinstance(state["target_linker"], str)
                or not (state["target_linker"].casefold() == name.casefold()
                        or state["target_linker"].casefold().endswith("." + name.casefold()))
                or type(state["status"]) is not int or state["status"] < 0
                or not isinstance(state["first_reference_linker"], str)
                or (state["status"] == 0) != (state["first_reference_linker"] == "")
                or not isinstance(edges, list) or (state["status"] != 0 and not edges)
                or any(not isinstance(edge, dict) or not all(isinstance(edge.get(k), str) and edge[k]
                       for k in ("source", "target")) for edge in edges)):
            raise RuntimeError("Stu 引用登记图不完整或目标不符")
        return result

    def cascade_rename(self, **options):
        if not self.bound:
            return self.runner("data-rename-referenced", **options)
        name, old = options.get("name"), options.get("old_name")
        if not isinstance(name, str) or not name.strip() or not isinstance(old, str) or old.casefold() == name.casefold():
            raise ValueError("级联改名必须给出不同的原名和新名")
        current = self.references(var_id=options.get("var_id"), native_type=options.get("native_type"), name=old)
        state = current["before_reference"]
        edges = current["registered_incoming_edges"]
        consumer = options.get("expected_consumer")
        from .stu_delete_proof import under_reference_path
        expected_edges = options.get("expected_edges")
        if expected_edges is None:
            expected_edges = ([{"source": state["first_reference_linker"], "target": state["target_linker"]}]
                              if state["status"] else [])
        if (state != options.get("expected_reference") or expected_edges != edges
                or bool(edges) != bool(state["status"])
                or bool(edges) != isinstance(consumer, dict)
                or edges and state["first_reference_linker"] not in {e["source"] for e in edges}
                or any(not under_reference_path(e["target"], {state["target_linker"].casefold()}) for e in edges)):
            raise RuntimeError("引用前像变化或缺少完整的登记图与策略消费者证据，禁止改名")
        spec = dict(name=old, native_id=options["var_id"], native_type=options["native_type"],
                    after=name, expected_reference=state)
        if consumer is not None:
            if (not isinstance(consumer, dict)
                    or not {"block_id", "block_name", "row_index", "source_sha256_utf16le"} <= consumer.keys()
                    or any(type(consumer[k]) is not int or consumer[k] < 0 for k in ("block_id", "row_index"))
                    or not isinstance(consumer["block_name"], str) or not consumer["block_name"].strip()
                    or not isinstance(consumer["source_sha256_utf16le"], str)
                    or not re.fullmatch("[0-9a-f]{64}", consumer["source_sha256_utf16le"])):
                raise ValueError("级联改名必须提供完整的策略块、行号及源码摘要")
            spec["expected_consumer"] = consumer
        # This native command saves the data module and root itself.
        self.compile()
        result = self._call("data-rename-referenced", spec=spec)
        record = result.get("record", {})
        if (result.get("status") != "applied_and_saved" or result.get("read_only") is not False
                or result.get("before_reference") != state or not isinstance(record, dict)
                or result.get("after_reference") != dict(state, target_linker=state["target_linker"][:-len(old)] + name)
                or result.get("old_reference_after") != dict(state, status=0, first_reference_linker="")
                or result.get("registered_incoming_edges") != edges
                or result.get("old_name") != old or result.get("new_name") != name
                or record.get("name") != name or record.get("native_id") != spec["native_id"]
                or record.get("native_type") != spec["native_type"]
                or result.get("native_result_may_be_partial") is not False
                or type(result.get("completed_count")) is not int or result["completed_count"] != 1
                or any(result.get(k) is not True for k in (
                    "write_attempted", "complete_registered_graph_preserved", "data_module_saved",
                    "project_saved", "root_save_verified", "unselected_native_records_verified",
                    "original_active_view_preserved"))):
            raise RuntimeError("Stu 级联改名未通过身份、登记图和持久化核验，不可重放")
        self.compile()
        return result


def _add_name(binding: BindingConfig, item: DiffItem, tag: CanonicalTagIR) -> str:
    """Recheck the channel independently of the reviewed alias or naming rule."""
    from engine.core.naming import alias_error, reviewed_channel

    if item.cleanup_mode == "name_conflict":
        raise ValueError(item.reason or "实时库变量名冲突，请核对 PLC 名称")
    name = item.hmi_var_name
    if alias_error(name):
        raise ValueError("实时库变量名为空、受系统保护或含首尾空白或控制字符")
    if type(item.alias_locked) is not bool or item.alias_locked is not tag.alias_locked:
        raise ValueError("新增变量别名锁定状态与 PLC 选点不符")
    if item.alias_locked and name != tag.hmi_var_name:
        raise ValueError("锁定别名与待新增名称不符")
    pending = binding.hmi_options.get("pending_aliases", {}).get(tag.normalized_key)
    if pending and (pending["alias_locked"] is not item.alias_locked or pending["hmi_var_name"] != name):
        raise ValueError("已导入的别名或锁定状态已变化，请重新扫描")
    driver = native_driver(binding)
    path = None
    if driver:
        root = native_root(item.native_channel_path, tag=item.new_tag) if driver == "siemens_s7plus" else None
        path = reviewed_channel(binding, tag, native_path(binding, tag, root), item.native_channel_path)
    try:
        if driver or pending:
            expected = planned_name(binding, tag, channel_path=path)
        else:
            rules = binding.hmi_options.get("naming_rules", binding.plc_filter.get("naming_rules"))
            expected = apply_naming_rules([tag], rules)[0].hmi_var_name
    except TypeError as exc:
        raise ValueError("无效的 PLC 变量命名规则") from exc
    if name != expected:
        raise ValueError(f"实时库变量名须与 PLC 和命名规则一致，应为 {expected}")
    return name


class McgsStuAdapter(IHmiTargetAdapter):
    project_extension = ".MCS"
    capabilities = HmiCapabilities("mcgs_stu", add=True, update=True, change_path=True, delete=True,
                                   reference_scan=True, cascade_rename=True, online_f4=True,
                                   offline_transaction=True)

    def capabilities_for(self, binding):
        if not self._can_write(binding):
            return HmiCapabilities("mcgs_stu")
        online = binding.hmi_mode in ("auto", "online_stu")
        offline = binding.hmi_mode in ("auto", "offline_mcs")
        return HmiCapabilities("mcgs_stu", add=True, update=offline or online,
                               change_path=offline or online, delete=offline or online, online_f4=online,
                               reference_scan=True, cascade_rename=True, offline_transaction=offline)

    def wait_until_ready(self, binding):
        """Wait for both native paths before fingerprinting the open database."""
        return StuBridge.from_binding(binding).wait_until_ready(binding.hmi_options.get("open_timeout", 90))

    @staticmethod
    def from_catalogs(device_catalog: dict, data_catalog: dict, device: str,
                      *, cpu: str = "", options=None) -> list[HmiChannelSnapshot]:
        """Join a device-catalog to complete data-catalog records by variable name."""
        devices, rows = device_catalog["devices"], data_catalog["records"]
        targets = device_candidates(devices, device, options)
        if (len(targets) != 1 or data_catalog.get("data_count", len(rows)) != len(rows)
                or device_catalog.get("total_device_count", len(devices)) != len(devices)):
            raise ValueError("设备或变量目录不完整")
        by_name = {row["name"].casefold(): row for row in rows}
        target = targets[0]
        if len(by_name) != len(rows) or target["channel_count"] != len(target["channels"]):
            raise ValueError("变量重名或通道目录不完整")
        result = []
        for ch in target["channels"]:
            name, path = ch["var_name"], ch["tag_name"]
            var = by_name.get(name.casefold())
            if name and var is None:
                raise ValueError(f"通道绑定的变量不存在 {name}")
            var = var or {}
            if ch.get("ch_index") == -2:
                if name and (var.get("native_type") not in (1, 2) or var.get("native_type") != ch.get("var_type")):
                    raise ValueError("通讯状态槽或原生变量身份不一致")
                continue
            # Display labels are not ownership evidence. Keep ambiguous paths intact.
            root = native_root(path)
            symbolic = path[len(root) + 1:] if root else path
            if not root and not native_roots(path) and cpu and path.casefold().startswith(cpu.casefold() + "."):
                symbolic = path[len(cpu) + 1:]
            result.append(HmiChannelSnapshot(
                canonical_key="tia::" + symbolic, symbolic_path=symbolic, hmi_channel_path=path,
                hmi_var_name=var.get("name", name), hmi_var_id=var.get("native_id"),
                mcgs_kind=var.get("native_type", ch.get("var_type")),
                rw_dir=ch["rw_dir"], comment=var.get("comment"), references=var.get("references"),
                native_scope="unknown" if cpu else ""))
        return result

    def snapshot(self, binding, *, raw_root=None):
        if not self._can_write(binding):
            from .readonly_inventory import read_inventory
            return read_inventory(binding)[0]
        binding = self._native_binding(binding)
        if native_driver(binding) == "inovance_freetag":
            from .mcgs_stu_freetag import McgsStuFreeTagBridge
            bridge = McgsStuFreeTagBridge(work_root=self.state_dir)
            return (bridge.read_offline(binding) if binding.hmi_mode == "offline_mcs"
                    else bridge.read_online(binding))
        if binding.hmi_mode == "offline_mcs":
            from .mcgs_stu_bridge import read_offline
            return read_offline(binding, raw_root=raw_root)[0]
        if binding.hmi_mode == "online_stu":
            from .mcgs_stu_bridge import read_online
            return read_online(binding, raw_root=raw_root)
        raise ValueError("未解析到有效的 McgsStu 工程访问模式")

    def snapshot_full(self, binding, *, raw_root=None, tags=()):
        if not self._can_write(binding):
            from .readonly_inventory import read_inventory
            return read_inventory(binding, plc_tags=tags)
        from .stu_inventory import snapshot_full
        binding = self._native_binding(binding)
        sha = self.fingerprint(binding)
        if binding.hmi_mode == "offline_mcs" and native_driver(binding) == "inovance_freetag":
            from .driver_registry import verify_project_driver
            binding = verify_project_driver(binding, expected_sha256=sha)
        return snapshot_full(binding, raw_root, tags, sha, self.state_dir)

    def read_references(self, channel):
        if channel.references is None:
            raise ValueError("缺少完整引用扫描结果")
        return list(channel.references)

    @staticmethod
    def to_operation(item: DiffItem, mode: str) -> dict:
        return dict(item_id=item.item_id, action=item.action.value,
                    tag=item.symbolic_path, var_name=item.hmi_var_name,
                    requires_reference_check=item.requires_reference_check,
                    rename_mode=mode if item.action == DiffAction.RENAME_CANDIDATE else None)

    def execute(self, binding, items, *, rename_modes=None, dry_run=True, raw_root=None, xml_path=None,
                expected_sha256=None, backup=None, run_id=None, retiring_channels=(), reuse=None) -> Execution:
        if type(dry_run) is not bool:
            raise ValueError("dry_run 必须为布尔值")
        binding = self._native_binding(binding)
        if reuse and binding.hmi_mode != "online_stu":
            raise ValueError("已核验的变量复用仅适用于在线 Stu 重绑")
        reuse_options = {"reuse": reuse} if reuse else {}
        if native_driver(binding) == "inovance_freetag":
            from .mcgs_stu_freetag import McgsStuFreeTagBridge
            if not xml_path:
                raise ValueError("缺少采集时的 FreeTag XML 证据")
            bridge = McgsStuFreeTagBridge(work_root=self.state_dir)
            run = bridge.execute_offline if binding.hmi_mode == "offline_mcs" else bridge.execute_online
            return run(binding, items, dry_run=dry_run, xml_path=xml_path,
                       expected_sha256=expected_sha256, backup=backup, run_id=run_id, **reuse_options)
        from .mcgs_stu_bridge import execute_real
        return execute_real(binding, list(items), dry_run=dry_run, raw_root=raw_root,
                            expected_sha256=expected_sha256, backup=backup, run_id=run_id,
                            retiring_channels=retiring_channels, **reuse_options)
