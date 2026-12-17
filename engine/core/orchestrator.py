"""One active plan per binding. Resolve and revalidate native routes at each operation."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import replace
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading

from engine.adapters.hmi.mcgs_stu import McgsStuAdapter, StuMissingProjectKey, StuPlanConflict
from engine.adapters.hmi.mcgs_pro import McgsProAdapter
from engine.adapters.hmi import driver_registry, stu_inventory
from engine.adapters.plc.codesys_plcopen import CodesysPlcopenAdapter
from engine.adapters.plc.inovance_ifa import InovanceIfaAdapter
from engine.adapters.plc.tabular_plc import TabularPlcAdapter
from engine.adapters.plc.tia_portal import TiaPortalAdapter, _catalog_incomplete, _is_preview
from engine.adapters.plc.tia_daemon import TiaDaemonClient
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, new_id
from .diff_engine import align_ifa_programs
from .errors import report_error
from .execution import evidence, mode_of, public_evidence, writable
from .ifa_watcher import IfaProjectWatcher
from .mapping_rules import AliasImportPlan, AliasLockTableIO
from .unified import filter_view, plan_inventory
from .stale_mappings import retired_mappings
from .registry_db import RegistryDB
from .rollback import create_backup, restore_backup, sidecar_digest
from .watcher import ProjectWatcher, SingleFileWatcher, wait_for_saved_project
from .sync_trace import current_scan, scan_trace, stage


def _stu_processes() -> dict[int, int]:
    return _editor_processes("McgsSetStu.exe")


def _editor_processes(executable: str) -> dict[int, int]:
    """Return PID and creation FILETIME, including instances with no visible window."""
    if os.name != "nt":
        raise OSError(f"无法在非 Windows 主机核实 {executable} 运行状态")
    import ctypes as ct
    from ctypes import wintypes as wt

    class Entry(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("usage", wt.DWORD), ("pid", wt.DWORD),
                    ("heap", ct.c_size_t), ("module", wt.DWORD), ("threads", wt.DWORD),
                    ("parent", wt.DWORD), ("priority", wt.LONG), ("flags", wt.DWORD),
                    ("name", wt.WCHAR * 260)]

    api = ct.WinDLL("kernel32", use_last_error=True)
    api.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    api.CreateToolhelp32Snapshot.restype = wt.HANDLE
    api.Process32FirstW.argtypes = api.Process32NextW.argtypes = [wt.HANDLE, ct.POINTER(Entry)]
    api.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    api.OpenProcess.restype = wt.HANDLE
    api.GetProcessTimes.argtypes = [wt.HANDLE] + [ct.POINTER(wt.FILETIME)] * 4
    api.CloseHandle.argtypes = [wt.HANDLE]
    snapshot = api.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snapshot == wt.HANDLE(-1).value:
        raise ct.WinError(ct.get_last_error())
    result = {}
    try:
        row = Entry(ct.sizeof(Entry))
        if not api.Process32FirstW(snapshot, ct.byref(row)):
            raise ct.WinError(ct.get_last_error())
        while True:
            if row.name.casefold() == executable.casefold():
                handle = api.OpenProcess(0x1000, False, row.pid)  # PROCESS_QUERY_LIMITED_INFORMATION
                if not handle:
                    raise ct.WinError(ct.get_last_error())
                try:
                    times = [wt.FILETIME() for _ in range(4)]
                    if not api.GetProcessTimes(handle, *(ct.byref(t) for t in times)):
                        raise ct.WinError(ct.get_last_error())
                    result[row.pid] = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                finally:
                    api.CloseHandle(handle)
            if not api.Process32NextW(snapshot, ct.byref(row)):
                error = ct.get_last_error()
                if error != 18:  # ERROR_NO_MORE_FILES
                    raise ct.WinError(error)
                return result
    finally:
        api.CloseHandle(snapshot)


def _stu_identity(binding):
    connection = binding.hmi_options.get("connection")
    if not isinstance(connection, str) or not Path(connection).is_absolute():
        raise ValueError("在线回滚缺少已登记的 Stu 连接路径")
    receipt = json.loads(Path(connection).read_text(encoding="utf-8-sig"))
    target = receipt.get("target") if isinstance(receipt, dict) else None
    if not isinstance(target, dict) or receipt.get("status") != "connected":
        raise ValueError("在线回滚需要已登记的 Stu 连接回执")
    pid, created, editor = target.get("pid"), target.get("creation_filetime"), target.get("editor")
    if (type(pid) is not int or not 0 < pid <= 0xffffffff
            or type(created) is not int or not 0 < created <= 0x7fffffffffffffff
            or not isinstance(editor, str) or not Path(editor).is_absolute()
            or Path(editor).name.casefold() != "mcgssetstu.exe"):
        raise ValueError("Stu 连接的编辑器、PID 或创建时间无效")
    return pid, created


def _require_stu_closed(binding):
    pid, created = _stu_identity(binding)
    running = _stu_processes()
    if running.get(pid) == created:
        raise ValueError("绑定的 Stu 实例尚未退出，禁止回滚")
    if running:
        from engine.adapters.hmi.auto_route import _peer_has_handle
        if _peer_has_handle(Path(binding.hmi_project_path), set(running)):
            raise ValueError("其他 Stu 实例正在占用工程，禁止回滚")


def _rollback_sha(path: Path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("回滚校验需要独立的常规文件")
    try:
        with path.open("rb") as stream:
            return file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def _source_evidence(binding):
    """Pin both the symbol tree and editor identity for a single scan."""
    options = binding.hmi_options
    keys = []
    if binding.plc_platform == "tia_portal" and options.get("tia_tags_manifest"):
        keys.extend(("tia_tags_manifest", "aglink_cache", "cache_receipt", "native_paths_file"))
    if binding.hmi_mode in ("online_stu", "online_pro"):
        keys.extend(("connection", "scope_config"))
    result = {}
    for key in keys:
        if options.get(key):
            digest = _rollback_sha(Path(options[key]))
            if not digest:
                raise ValueError("缺失同源符号或连接回执，请重新扫描")
            result[key] = digest
    if options.get("logical_device_row") is not None:
        result["device"] = [str(options["logical_device_row"]), str(options["window_key"]),
                            binding.hmi_device, options.get("full_path")]
    return result


def _compare_closed_stu(published, project, published_sha, current_sha):
    """The native provider only sees disposable copies of the two pinned images."""
    from engine.adapters.hmi.mcgs_stu_bridge import _baseline, _ps

    with tempfile.TemporaryDirectory(prefix="stu-rollback-") as folder:
        work = Path(folder)
        left = work / "published.MCS"
        right = work / "closed.MCS"
        shutil.copyfile(published, left)
        shutil.copyfile(project, right)
        if _rollback_sha(left) != published_sha or _rollback_sha(right) != current_sha:
            raise ValueError("复制期间发布副本或当前工程已变化")
        before = _baseline(left, work, "published", published_sha)
        after = _baseline(right, work, "closed", current_sha)
        if not before.get("table_count") or before.get("table_count") != after.get("table_count"):
            raise ValueError("Stu 回滚需要两份完整的 工程表基线")
        delta = _ps(work, "compare", "-Left", before["fingerprints"], "-Right", after["fingerprints"])
        if (delta.get("left_sha256") != published_sha or delta.get("right_sha256") != current_sha
                or delta.get("equal") is not True or delta.get("source_written") is not False
                or type(delta.get("count")) is not int or delta["count"] != 0 or delta.get("changes") != []
                or _rollback_sha(left) != published_sha or _rollback_sha(right) != current_sha):
            raise ValueError("发布副本与退出后的工程未通过工程表等价校验，禁止回滚")
        return before["table_count"]


class Orchestrator:
    def __init__(self, db: RegistryDB, state_dir=None, *, collector_path=None,
                 debounce_seconds=None, poll_interval=None, allow_real_bindings=None, ifa_probe=None):
        self.db = db
        # Legacy allow_real_bindings is accepted so existing launchers keep working.
        self._ipc = allow_real_bindings is not None
        self.root = Path(state_dir) if state_dir else db.path.with_name(db.path.name + ".state")
        self.collector_path = collector_path
        self.tia_daemon = TiaDaemonClient(collector_path)
        self.hmi = McgsStuAdapter(self.root / "hmi")
        self.pro = McgsProAdapter(self.root / "hmi")
        self.ifa_probe = ifa_probe
        self._plcs = {}
        self._guard = threading.RLock()
        self._locks = {}
        self._watchers = {}
        self._warmup = None
        self._timing = dict(debounce_seconds=debounce_seconds, poll_interval=poll_interval)

    def _lock(self, bid):
        with self._guard:
            return self._locks.setdefault(bid, threading.RLock())

    def _binding(self, bid, *, edit=False):
        return self.db.get_binding(bid)

    def _route(self, binding):
        from engine.adapters.hmi.auto_route import resolve_route
        driver_registry.local_project_path(binding.hmi_project_path)
        if not writable(binding):
            return binding
        return resolve_route(binding, self.root)

    def _verify(self, binding, sha=None):
        if not writable(binding):
            return binding
        return driver_registry.verify_project_driver(binding, expected_sha256=sha)

    def _prepare_source(self, binding, raw, *, reuse_only=False, prefetched=None):
        if binding.plc_platform == "tia_portal" and writable(binding):
            from engine.adapters.hmi.s7_cache import prepare_s7
            if not raw:
                raise ValueError("缺少 TIA 采集目录，无法核实原生符号")
            return prepare_s7(binding, Path(raw), self.root / "cache", reuse_only=reuse_only, prefetched=prefetched)
        return binding

    def _snapshot(self, binding, raw, tags, sha, *, device_evidence=None, baseline=()):
        if not writable(binding):
            from engine.adapters.hmi.readonly_inventory import read_inventory
            return read_inventory(binding, plc_tags=tags, device_evidence=device_evidence)
        if binding.hmi_platform == "mcgs_pro":
            return self.pro.snapshot_full(binding, raw_root=raw)
        return stu_inventory.snapshot_full(binding, raw, tags, sha, self.root / "stu", baseline=baseline)

    def _executor(self, binding, selected, modes, row, allow_static_cleanup):
        if binding.plc_platform == "tia_portal" and not binding.plc_cpu:
            raise ValueError("写入 S7Plus 前请核实源 CPU")
        if not row["raw_root"] or not row["snapshot_sha256"]:
            raise ValueError("缺少采集目录或工程前像，请重新扫描")

        if binding.hmi_platform == "mcgs_stu":
            if binding.hmi_mode == "online_stu" and any(i.action in stu_inventory._HOT_REMOVALS for i in selected):
                from engine.adapters.hmi.stu_delete import deletion_executor
                def tail(active, rest, context):
                    return self._executor(active, rest, {}, context, allow_static_cleanup)
                return deletion_executor(binding, selected, row, self.root, tail, modes=modes)
            if (binding.hmi_mode == "online_stu"
                    and any(i.action == DiffAction.UPDATE_METADATA for i in selected)
                    and all(i.action in (DiffAction.UPDATE_METADATA, DiffAction.ADD) for i in selected)):
                from engine.adapters.hmi.stu_comments import comment_executor
                adds = [i for i in selected if i.action == DiffAction.ADD]
                add = self._executor(binding, adds, {}, row, allow_static_cleanup) if adds else None
                return comment_executor(binding, selected, row, self.root / "stu", add=add)
            if binding.hmi_mode == "online_stu" and any(item.action in stu_inventory._EDITS for item in selected):
                raise ValueError("当前在线批次包含不支持的操作，工程保持打开，请重新对比。")
            native = stu_inventory.native_executor(
                binding, selected, modes, row, self.root / "stu", allow_static_cleanup)
            if native:
                return native
        def execute(*, dry_run, backup=None):
            transition = {}
            if dry_run and row.get("retiring_channels") and binding.hmi_mode == "online_stu":
                transition["retiring_channels"] = row["retiring_channels"]
            if row.get("rebind_targets") and binding.hmi_mode == "online_stu":
                transition["reuse"] = row["rebind_targets"]
            return self._hmi(binding).execute(
                binding, selected, rename_modes=modes, dry_run=dry_run, backup=backup,
                raw_root=Path(row["raw_root"]), expected_sha256=row["snapshot_sha256"], run_id=row["run_id"],
                **transition)
        return execute

    def _hmi(self, binding):
        return self.pro if binding.hmi_platform == "mcgs_pro" else self.hmi

    @staticmethod
    def _for_cpu(binding, cpu, identity=None):
        # Only the verified receipt (or the saved scan context on replay)
        # establishes station identity. Never consult user HMI options here.
        if binding.plc_platform == "tia_portal" and identity:
            from engine.adapters.plc.tia_portal import _check_cpu
            key = _check_cpu(dict(identity, cpu_name=cpu or identity.get("plc_name")), binding.plc_cpu)
            return replace(binding, plc_cpu=key)
        if not cpu:
            # A detached XML directory can lack a collector receipt entirely.
            # It remains useful for a read-only diff, never guess a CPU name.
            return binding
        if not isinstance(cpu, str) or not cpu.strip():
            raise ValueError("采集回执的 CPU 名称无效")
        allowed = {cpu.casefold()}
        if "/" in cpu:
            allowed.update(cpu.casefold().split("/", 1))
        if binding.plc_cpu and binding.plc_cpu.casefold() not in allowed:
            raise ValueError("采集 CPU 与绑定不符，请重新扫描")
        return replace(binding, plc_cpu=cpu)

    def _plc(self, binding):
        bid = binding.binding_id
        if bid not in self._plcs or self._plcs[bid].capabilities.platform != binding.plc_platform:
            factory = {
                "tia_portal": lambda: TiaPortalAdapter(self.db, self.root / "tia", self.collector_path,
                                                      daemon=self.tia_daemon),
                "inovance_ifa": lambda: InovanceIfaAdapter(self.db, self.root / "ifa"),
                "tabular_plc": lambda: TabularPlcAdapter(retain_filtered=True),
                "codesys_plcopen": lambda: CodesysPlcopenAdapter(retain_filtered=True),
            }
            self._plcs[bid] = factory[binding.plc_platform]()
        return self._plcs[bid]

    @staticmethod
    def _target_identity(binding, *, stored=False):
        decision = driver_registry.evaluate_driver_compatibility(
            binding.plc_platform, binding.hmi_platform, binding.hmi_driver, binding.hmi_mode)
        if not stored and not decision["compatible"]:
            raise ValueError(decision["reason"])
        row = str(binding.hmi_options.get("device_row", ""))
        if not stored and row and not row.isdecimal():
            raise ValueError("设备行号须为非负整数")
        path = binding.hmi_options.get("full_path") or ()
        return (os.path.normcase(binding.hmi_project_path), binding.hmi_platform, binding.hmi_device.casefold(),
                row, tuple(str(p).casefold() for p in path), decision["resolved_driver"])

    def save_binding(self, binding: BindingConfig):
        openapi = binding.plc_platform == "inovance_ifa" and binding.plc_filter.get("ifa_mode") == "openapi"
        if not binding.name.strip() or not binding.hmi_project_path.strip() or (
                not openapi and not binding.plc_project_path.strip() and not binding.plc_filter.get("raw_root")):
            raise ValueError("请填写工程名、PLC 来源和 HMI 工程路径")
        binding = BindingConfig.from_dict(binding.to_dict())
        path = driver_registry.local_project_path(binding.hmi_project_path, require_file=False)
        suffix = ".mcp" if binding.hmi_platform == "mcgs_pro" else ".mcs"
        if path.suffix.casefold() != suffix:
            raise ValueError(f"请选择独立的 {binding.hmi_platform} {suffix.upper()} 工程文件")
        binding = replace(binding, hmi_project_path=str(path.resolve()))
        identity = self._target_identity(binding)
        bid = binding.binding_id
        with self._lock(bid):
            with self.db.transaction():
                try:
                    previous = self._binding(bid, edit=True)
                except KeyError:
                    previous = None
                self._stop(bid)
                saved = self.db.save_binding(binding)
                if previous and self._target_identity(previous, stored=True) != identity:
                    self.db.save_mappings(bid, [], replace_all=True)
                if previous and (previous.plc_cpu, previous.plc_project_path, previous.plc_platform) != (
                        saved.plc_cpu, saved.plc_project_path, saved.plc_platform):
                    self.db.replace_blocks(bid, [])
                    self._plcs.pop(bid, None)
            if saved.auto_watch_enabled:
                self.start_watch(bid)
            return saved

    def delete_binding(self, bid):
        with self._lock(bid):
            with self.db.transaction():
                self._binding(bid, edit=True)
                self._stop(bid)
                self.db.delete_binding(bid)
            self._plcs.pop(bid, None)

    def scan(self, bid, *, trigger="manual", raw_root=None, force_full=False, auto_execute_safe=False):
        if (not isinstance(trigger, str) or not trigger
                or type(force_full) is not bool or type(auto_execute_safe) is not bool):
            raise ValueError("无效的扫描参数")
        with self._lock(bid), scan_trace(self.db) as trace:
            with self.db.transaction():
                binding = self._binding(bid)
                run_id = new_id("run")
                self.db.begin_run(binding, run_id, trigger)
            trace.run_id = run_id
            if trigger == "watch":
                delay = getattr(self._watchers.get(bid), "last_dispatch_ms", None)
                if type(delay) is int:
                    trace.times["dispatch_ms"] = delay
            config = binding
            try:
                can_write = writable(config)
                if raw_root is None:
                    raw_root = binding.plc_filter.get("raw_root")
                baseline = self.db.list_mappings(bid)
                options = {"baseline_tags": baseline} if binding.plc_platform == "inovance_ifa" else {}
                tia = binding.plc_platform == "tia_portal"
                watching = trigger == "watch" and tia and raw_root is None
                prefetched = None
                if watching and self._can_parallel(config):
                    from .parallel_scan import acquire
                    plc = self._plc(config)
                    route, binding, sha, collected, prefetched = acquire(self, config, plc, force_full)
                    self.db.set_evidence(run_id, evidence(config, binding))
                else:
                    with stage("route_ms"):
                        route = binding = self._route(config)
                    self.db.set_evidence(run_id, evidence(config, binding))
                    with stage("verify_ms"):
                        binding = self._verify(binding)
                    plc = self._plc(binding)
                    if watching:
                        with stage("stable_ms"):
                            wait_for_saved_project(binding.plc_project_path)
                    with stage("tia_ms" if tia else "collect_ms"):
                        collected = plc.collect(binding, raw_root=raw_root, force_full=force_full, **options)
                trace.collected(plc.last_receipt)
                cpu = plc.last_receipt.get("resolved_cpu") or plc.last_receipt.get("cpu_name")
                identity = {k: plc.last_receipt.get(k) for k in
                            ("device_name", "plc_name", "qualified_name") if plc.last_receipt.get(k)} if tia else {}
                receipt = plc.last_receipt
                incomplete = (_catalog_incomplete(receipt) if tia else receipt.get("complete") is not True)
                partial = bool(incomplete or receipt.get("partial_export") or receipt.get("skipped_blocks")
                               or receipt.get("incomplete_reasons") or receipt.get("catalog_errors"))
                preview = bool(incomplete or (_is_preview(receipt) if tia else
                               receipt.get("preview_only") or partial))
                if preview:
                    can_write = False
                binding = self._for_cpu(binding, cpu, identity)
                tags = filter_view(binding, collected, baseline)
                if partial:
                    # An omitted block is not evidence that its variables disappeared.
                    observed_keys = {t.normalized_key for t in tags}
                    tags = [*tags, *(replace(t, eligibility="pending_validation", content_hash="")
                                     for t in baseline if t.normalized_key not in observed_keys)]
                hmi = self._hmi(binding)
                if not trace.fast and can_write and binding.hmi_mode == "online_stu":
                    with stage("ready_ms"):
                        hmi.wait_until_ready(binding)
                if not trace.fast:
                    sha = hmi.fingerprint(binding)
                raw = plc.last_receipt.get("raw_root")
                if not sha:
                    raise ValueError("缺少真实 HMI 工程前像")
                with stage("s7_cache_ms"):
                    if preview:
                        # A saved AGLink tree cannot attest unsaved symbols.
                        # Compare the exported symbols to the current HMI catalogue.
                        binding = replace(binding, hmi_options={k: v for k, v in binding.hmi_options.items()
                                                               if k not in ("native_paths_file", "native_paths")})
                    elif prefetched is None:
                        binding = self._prepare_source(binding, raw)
                    else:
                        binding = self._prepare_source(binding, raw, prefetched=prefetched)
                source_pin = _source_evidence(binding)
                device_evidence = {}
                with stage("snapshot_ms"):
                    channels, variables, refs = self._snapshot(binding, raw, tags, sha, device_evidence=device_evidence,
                                                              baseline=baseline)
                trace.snapshot_complete = True
                if binding.hmi_mode == "online_stu" and (trace.hmi_preview or not self._clean_stu_scan(trace)):
                    preview, can_write = True, False
                if hmi.fingerprint(binding) != sha:
                    raise ValueError("读取期间 HMI 已变化，请重新扫描")
                # Only an observed module identifies the two Pro subtypes with
                # archive spelling evidence. Never persist this as user input.
                planning = binding if can_write else replace(binding, hmi_options=dict(
                    binding.hmi_options, observed_ui_module=device_evidence.get("module", "")))
                with stage("diff_ms"):
                    moves, review = [], set()
                    if binding.plc_platform == "inovance_ifa" and not partial:
                        baseline, channels, moves, review = align_ifa_programs(
                            binding, receipt, tags, baseline, channels, variables)
                    retired = [] if partial or preview else retired_mappings(
                        planning, baseline, tags, channels, variables)
                    if review:
                        # A coalesced removal can be represented by a different
                        # channel of the same variable. Protect both the ledger
                        # and live IDs before archiving, adopting or projecting.
                        blocked_ids = {row.hmi_var_id for rows in (baseline, channels) for row in rows
                                       if row.hmi_var_id is not None
                                       and (row.canonical_key or "ifa::" + row.symbolic_path).casefold() in review}
                        retired = [t for t in retired if t.normalized_key not in review
                                   and t.hmi_var_id not in blocked_ids]
                    if retired:
                        keys = {t.normalized_key for t in retired}
                        baseline = [t for t in baseline if t.normalized_key not in keys]
                    refresh = []
                    plan, adopted = plan_inventory(planning, run_id, baseline, tags, channels, variables, refs,
                                                   refresh=refresh)
                if review:
                    plan = replace(plan, items=[
                        replace(i, action=DiffAction.CONFLICT_HMI_DRIFT, execution_tier="require_confirm",
                                cleanup_mode="review_only", approved_channel_paths=(),
                                reason="旧程序与当前实例无法唯一对应，请核对控制器、程序声明和通道")
                        if (i.canonical_key.casefold() in review or (i.old_key or "").casefold() in review
                            or i.hmi_var_id in blocked_ids
                            or i.old_tag and i.old_tag.hmi_var_id in blocked_ids) else i for i in plan.items])
                    adopted = [t for t in adopted if t.normalized_key not in review and t.hmi_var_id not in blocked_ids]
                    refresh = [t for t in refresh if t.normalized_key not in review and t.hmi_var_id not in blocked_ids]
                scan_info = evidence(config, binding, dict(project_sha256=sha, channel_count=len(channels),
                                                            variable_count=len(variables)))
                if preview:
                    scan_info.update(real_write_supported=False, execution_mode="read_only")
                    scan_info["receipt"].update(real_write_supported=False, execution_mode="read_only")
                if partial:
                    # A cold-start inventory may also contain untracked points.
                    uncertain = {DiffAction.DELETE, DiffAction.RENAME_CANDIDATE, DiffAction.ORPHAN_HMI_VARIABLE,
                                 DiffAction.VISIBILITY_REVOKED}
                    plan = replace(plan, items=[
                        replace(i, action=DiffAction.CONFLICT_HMI_DRIFT, execution_tier="require_confirm",
                                cleanup_mode="review_only", approved_channel_paths=(), reason="来源不完整，无法据此推断变量已删除、撤权或改名")
                        if i.action in uncertain else i for i in plan.items])
                plan = replace(plan, **scan_info)
                safe = [i.item_id for i in plan.items if i.execution_tier == "auto_apply"]
                risks = plan.summary["require_confirm_count"]
                status = "pending_confirmation" if risks else ("planned" if safe else "unchanged")
                context = {k: plc.last_receipt.get(k) for k in ("xml_path", "xml_sha256")}
                context.update(preview_only=preview, partial_export=partial, cpu_identity=identity,
                               plan_safety_version=self.db.PLAN_SAFETY_VERSION)
                context["source_pin"] = source_pin
                if preview or partial:
                    adopted = []
                context["adoptable"] = [tag.to_dict() for tag in adopted]
                refresh_now = can_write and not partial and (binding.hmi_mode != "online_stu" or self._clean_stu_scan(trace))
                archive_now = retired and refresh_now
                if retired and not archive_now and not preview and not partial:
                    context["retired_mappings"] = [t.to_dict() for t in retired]
                with self.db.transaction():
                    self.db.save_plan(plan, status, sha, raw_root=str(raw) if raw else None,
                                      context=context, resolved_cpu=binding.plc_cpu)
                    if archive_now:
                        self.db.archive_retired_mappings(bid, retired)
                    if refresh_now and moves:
                        self.db.migrate_program_keys(bid, moves)
                    if refresh_now and refresh:
                        self.db.save_mappings(bid, refresh)
                        updates = {t.normalized_key: t for t in refresh}
                        baseline = [updates.get(t.normalized_key, t) for t in baseline]
                    if auto_execute_safe and can_write and not partial and config.sync_policy == "option_a" and adopted:
                        self._refresh_matches(bid, baseline, adopted)
                result = None
                if safe and auto_execute_safe and can_write:
                    if tia and binding.hmi_mode == "online_stu" and trace.preimage is not None:
                        trace.auto_route = (config, self._for_cpu(route, cpu, identity))
                    with stage("apply_ms"):
                        result = self.apply(bid, run_id, item_ids=safe, automatic=True)
                    if result["applied_count"]:
                        scan_info = public_evidence(result)
                        plan = replace(plan, **scan_info)
                if risks:
                    self.db.add_event(bid, run_id, "confirm_required", binding.name,
                                      f"{risks} 项变更待确认，请检查引用及重命名策略" if can_write else f"{risks} 项变更仅供只读核对")
                collection = {key: plc.last_receipt.get(key) for key in (
                    "access_mode", "exported_count", "reused_count", "removed_count",
                    "xml_cache_hits", "support_counts", "elapsed_ms", "tag_count", "filtered_count",
                    "ir_cache_hit", "reused_connection", "connect_ms", "collection_ms",
                    "warnings", "skipped_blocks", "preview_only")}
                collection.update(resolved_cpu=binding.plc_cpu, preview_only=preview, complete=not partial,
                                  partial_export=partial, **identity)
                diagnostics = trace.finish()
                scan_info["receipt"].update(diagnostics)
                if result is not None:
                    result["receipt"].update(diagnostics)
                plan = replace(plan, **scan_info)
                return dict(run_id=run_id, plan=plan.public_dict(), auto_applied_result=result,
                            resolved_cpu=binding.plc_cpu,
                            adoptable_count=len(adopted), channel_count=len(channels), variable_count=len(variables),
                            collection=collection, **scan_info)
            except Exception as error:
                message = report_error(error)
                # Preserve a more specific commit failure (including its backup
                # ID), or an already recorded, provably read-only refusal.
                current = self.db.get_run(bid, run_id)
                if current["status"] != "failed" and not current.get("error_message"):
                    self.db.fail_run(bid, run_id, error)
                if message != str(error) and type(error) in (RuntimeError, ValueError):
                    raise type(error)(message) from None
                raise

    @staticmethod
    def _clean_stu_scan(trace):
        if not trace or not trace.preimage:
            return False
        device, data = trace.preimage[1]
        return device.get("device_doc_dirty") == 0 and data.get("data_module_dirty") == 0

    def _refresh_matches(self, bid, tracked, rows):
        """Replace identities as a set, preserving every locked alias and peer mapping."""
        from .reconciler import protected_name
        keys = {t.normalized_key for t in rows}
        prior = {t.normalized_key: t for t in tracked}
        # The join already proved one current owner. An absent historical
        # record may legitimately have used this same name or numeric ID.
        aliases, ids = set(), set()
        if len(keys) != len(rows):
            raise ValueError("存量映射规范键重复，请核对")
        updates = []
        for tag in rows:
            old = prior.get(tag.normalized_key)
            name = tag.hmi_var_name
            if (not name or protected_name(name) or name.casefold() in aliases or tag.hmi_var_id in ids
                    or type(tag.hmi_var_id) is not int or not 0 <= tag.hmi_var_id < 0xffffffff):
                raise ValueError("当前实时库变量名或编号重复或受保护，请核对")
            if old and old.alias_locked:
                tag = replace(tag, alias_locked=True)
            aliases.add(name.casefold())
            ids.add(tag.hmi_var_id)
            updates.append(tag)
        if updates:
            self.db.save_mappings(bid, updates)

    def adopt_baseline(self, bid, *, run_id=None):
        """Refresh identities from verified path and type matches of the current scan."""
        with self._lock(bid), self.db.transaction():
            binding = self._binding(bid)
            if run_id is None:
                run_id = self.db.current_run_id(bid)
            if not isinstance(run_id, str) or not run_id:
                raise ValueError("请先扫描存量工程")
            self.db.assert_current(bid, run_id)
            row = self.db.get_run(bid, run_id)
            if row["context"].get("preview_only") or row["context"].get("partial_export"):
                raise ValueError("来源不完整或保存状态未确认，预览不能更新正式台账")
            if (not row["plan"] or row["status"] in ("failed", "superseded")
                    or self._hmi(binding).fingerprint(binding) != row["snapshot_sha256"]):
                raise ValueError("对账证据缺失或 HMI 已变化，请重新扫描")
            self.db.require_safe_plan(row)
            rows = [CanonicalTagIR.from_dict(t) for t in row["context"].get("adoptable", ())]
            # A partial commit may already have superseded the scanned
            # metadata or removed the identity on another linked channel.
            done = row["applied_ids"]
            retired = [] if done else [CanonicalTagIR.from_dict(t) for t in row["context"].get("retired_mappings", ())]
            if retired:
                self.db.archive_retired_mappings(bid, retired)
            tracked = self.db.list_mappings(bid)
            changed = {i.hmi_var_id for i in row["plan"].items if i.item_id in done}
            rows = [t for t in rows if t.hmi_var_id not in changed]
            if rows:
                self._refresh_matches(bid, tracked, rows)
            if rows or retired:
                self.db.invalidate(bid)
            info = evidence(binding)
            info["execution_mode"] = info["receipt"]["execution_mode"] = row["plan"].execution_mode
            return dict(binding_id=bid, run_id=run_id, adopted_count=len(rows), retired_count=len(retired), **info)

    def aliases(self, bid):
        with self._lock(bid):
            self._binding(bid)
            rows = json.loads(AliasLockTableIO.export_json(self.db.list_mappings(bid)))
            return dict(binding_id=bid, aliases=rows)

    def preview_aliases(self, bid, rows):
        with self._lock(bid):
            self._binding(bid)
            if isinstance(rows, bytes):
                content = rows.decode("utf-8-sig", errors="replace").lstrip()
                preview = AliasLockTableIO.preview_json if content.startswith("[") else AliasLockTableIO.preview_csv
            elif isinstance(rows, list):
                preview = AliasLockTableIO.preview
            else:
                raise ValueError("对表内容须为数组或本机 CSV / JSON 数据")
            plan = preview(rows, self.db.list_mappings(bid), binding_id=bid)
            return dict(binding_id=bid, valid=plan.ok, preview=plan.to_dict())

    def apply_aliases(self, bid, preview):
        with self._lock(bid), self.db.transaction():
            self._binding(bid)
            plan = AliasImportPlan.from_dict(preview)
            count = AliasLockTableIO.apply(self.db, bid, plan)
            return dict(binding_id=bid, applied_count=count)

    @contextmanager
    def _commit_snapshot(self, binding, row):
        """Compensate only our own offline replacement if the ledger commit fails."""
        hmi = self._hmi(binding)
        path = hmi.path(binding)
        if not path.samefile(binding.hmi_project_path):
            raise ValueError("MCS 写入目标与绑定路径不符")
        backup = None
        submitted = False
        try:
            with self.db.transaction():
                self.db.assert_progress(binding.binding_id, row["run_id"], row["applied_ids"])
                if hmi.fingerprint(binding) != row["snapshot_sha256"]:
                    raise ValueError("预检期间 HMI 已改变")
                if _source_evidence(binding) != row["context"].get("source_pin", {}):
                    raise ValueError("预检期间同源符号或连接回执已改变，请重新扫描")
                if binding.hmi_mode in ("offline_mcs", "offline_mcp"):
                    from engine.adapters.hmi.auto_route import assert_offline_available
                    assert_offline_available(binding)
                with stage("backup_ms"):
                    candidate = create_backup(path, self.root / "backups")
                if row["snapshot_sha256"] and candidate["source_sha256"] != row["snapshot_sha256"]:
                    raise ValueError("备份期间 HMI 已改变")
                backup = candidate
                connection_digest = None
                if binding.hmi_mode == "online_stu":
                    # Auto-discovered connections are private to this publication.
                    connection = Path(binding.hmi_options["connection"])
                    saved = Path(backup["manifest_path"]).with_name("stu_connection.json")
                    with connection.open("rb") as source, saved.open("xb") as target:
                        shutil.copyfileobj(source, target)
                    if _rollback_sha(saved) != row["context"]["source_pin"]["connection"]:
                        raise ValueError("备份期间 Stu 连接已变化")
                    connection_digest = row["context"]["source_pin"]["connection"]
                baseline = self.db.list_mappings(binding.binding_id)
                self.db.add_backup(binding.binding_id, backup, baseline,
                                   execution_mode=binding.hmi_mode, connection_sha256=connection_digest)
                submitted = True
                yield backup
        except BaseException as error:
            if backup and binding.hmi_mode in ("online_stu", "online_pro"):
                # A timed-out native request may still reach the editor. Never
                # replay the same plan or replace an editor-owned file.
                message = report_error(error).rstrip("。")
                if not isinstance(error, StuPlanConflict):
                    message += f"。请核对原请求和备份 {backup['backup_id']}，禁止重放"
                self.db.fail_run(binding.binding_id, row["run_id"], message)
                self.db.add_event(binding.binding_id, row["run_id"], "apply_failed", "同步提交未通过", message)
                if submitted and not isinstance(error, StuPlanConflict):
                    # The publication transaction rolled back. Keep the preimage
                    # discoverable for investigation, never as a restorable write.
                    self.db.archive_unconfirmed(binding.binding_id, row["run_id"], backup, baseline, connection_digest)
            elif backup:
                self._compensate(binding, backup)
            raise

    def _compensate(self, binding, backup):
        published = backup.get("published_sha256")
        if not published or published == backup["source_sha256"]:
            return
        if binding.hmi_mode == "offline_mcp":
            from engine.adapters.hmi.mcgs_pro_bridge import rollback_offline
            rollback_offline(binding, backup, expected_sha256=published)
        elif binding.hmi_mode == "offline_mcs" and self.hmi.fingerprint(binding) == published:
            path = self.hmi.path(binding)
            if backup["bak_sha256"] and _rollback_sha(path.with_name(path.name + ".bak")) != backup["bak_sha256"]:
                raise ValueError("工程备份旁文件已变化，无法自动恢复")
            restore_backup(backup["manifest_path"], expected_source=path, expected_record=backup,
                           expected_project_sha256=published, expected_bak_sha256=backup["bak_sha256"])

    def apply(self, bid, run_id, *, item_ids=None, rename_modes=None, dry_run=False, automatic=False,
              allow_static_cleanup=False, allow_stu_initialization=False):
        if (type(allow_stu_initialization) is not bool or allow_stu_initialization
                and (automatic or not item_ids or allow_static_cleanup or rename_modes)):
            raise ValueError("首次关联须由人工明确勾选新增项，不能与清理或改名合并")
        if type(allow_static_cleanup) is not bool or type(automatic) is not bool:
            raise ValueError("自动执行与静态清理选项必须为布尔值")
        if not run_id or not isinstance(run_id, str) or type(dry_run) is not bool:
            raise ValueError("请指定 run_id 与布尔值 dry_run")
        if item_ids is not None and (not isinstance(item_ids, list)
                                     or not all(isinstance(x, str) for x in item_ids)
                                     or len(item_ids) != len(set(item_ids))):
            raise ValueError("item_ids 必须是无重复的字符串数组")
        modes = {} if rename_modes is None else rename_modes
        if not isinstance(modes, dict) or any(m not in ("keep_hmi_alias", "cascade_rename")
                                               for m in modes.values()):
            raise ValueError("无效的 rename_modes")
        with self._lock(bid), ExitStack() as scope:
            config = self._binding(bid)
            writable(config, required=True)
            row = self.db.get_run(bid, run_id)
            self.db.assert_current(bid, run_id)
            if row["context"].get("preview_only"):
                raise ValueError("未保存或未确认完整保存的工程仅供预览，请保存后重新扫描再写入")
            plan, done = row["plan"], row["applied_ids"]
            if not plan or row["status"] in ("failed", "superseded"):
                raise ValueError("计划不可执行，请重新扫描")
            # A caller may replay an old mixed plan with only a subset selected.
            # Gate the entire plan before routing, preflight, dry run or backups.
            if any(i.action not in (DiffAction.ADD, DiffAction.UPDATE_METADATA)
                   or i.approved_channel_paths or i.cleanup_mode for i in plan.items):
                self.db.require_safe_plan(row)
            binding = self._for_cpu(config, row["resolved_cpu"], row["context"].get("cpu_identity"))
            choices = {i.item_id: i for i in plan.items}
            # Only an explicit selection on this request can override business
            # references. Never persist the grant, including across dry runs.
            row["manual_item_ids"] = frozenset(item_ids or ()) if not automatic else frozenset()
            if item_ids is None:
                item_ids = [k for k, i in choices.items() if i.execution_tier == "auto_apply" and k not in done]
            if any(k not in choices for k in item_ids):
                raise ValueError("选择项不属于此计划")
            if any(k not in item_ids or choices[k].action != DiffAction.RENAME_CANDIDATE for k in modes):
                raise ValueError("仅可为勾选的重命名候选指定模式")
            if automatic and any(choices[k].execution_tier != "auto_apply" for k in item_ids):
                raise ValueError("禁止自动执行待确认项")
            selected = [choices[k] for k in item_ids if k not in done]
            for item in selected:
                if item.action == DiffAction.CONFLICT_HMI_DRIFT and item.cleanup_mode == "review_only":
                    raise ValueError("当前绑定无法核实或未获完整退役授权，请先核对")
                if item.action in (DiffAction.DELETE, DiffAction.VISIBILITY_REVOKED,
                                   DiffAction.RENAME_CANDIDATE, DiffAction.ORPHAN_HMI_VARIABLE):
                    if row["context"].get("partial_export"):
                        raise ValueError("来源不完整或尚未取得全部绑定授权，禁止删除或改名")
                if binding.hmi_platform == "mcgs_pro" and item.new_tag is not None:
                    from .comments import checked_comment
                    checked_comment(item.new_tag.comment, max_units=4096)
            online_delete = (plan.execution_mode in ("online_stu", "online_stu_freetag")
                             and any(i.action in stu_inventory._HOT_REMOVALS for i in selected))
            if online_delete:
                from engine.adapters.hmi import stu_delete, stu_delete_capability
                stu_delete.check_selection(selected)
                row["immediate_delete"] = not dry_run
                # A separate manual request cannot inherit a previous scan's
                # catalogues. It can still reuse the isolated decoder and CLI.
                if current_scan() is None:
                    scope.enter_context(scan_trace(self.db)).fast = True
            trace = current_scan()
            if automatic and trace and trace.run_id == run_id and trace.auto_route:
                from engine.adapters.hmi.auto_route import verify_stu_reuse
                expected, routed = trace.auto_route
                # Reconcile both cached and configured selectors against the same
                # station/software pair before reusing the live connection.
                routed = self._for_cpu(routed, binding.plc_cpu, row["context"].get("cpu_identity"))
                if expected != config or routed.plc_cpu.casefold() != binding.plc_cpu.casefold() or done:
                    raise ValueError("自动提交前绑定或执行进度已变化，请重新扫描")
                with stage("route_recheck_ms"):
                    binding = verify_stu_reuse(routed, self.root, row["context"]["source_pin"]["connection"])
            else:
                binding = self._route(binding)
            if plan.execution_mode != mode_of(binding):
                raise ValueError("工程打开状态或执行路线已改变，请重新扫描")
            binding = self._verify(binding, row["snapshot_sha256"])
            hmi = self._hmi(binding)
            if hmi.fingerprint(binding) != row["snapshot_sha256"]:
                raise ValueError("触摸屏工程已变化，请点击“仅对比查看”重新扫描后再同步。")
            if allow_stu_initialization and (binding.hmi_mode != "online_stu"
                    or binding.plc_platform != "tia_portal"
                    or done or any(i.action != DiffAction.ADD for i in selected)):
                raise ValueError("首次关联仅适用于未执行的在线 Stu G2 新增")
            modes = {i.item_id: modes.get(i.item_id, "keep_hmi_alias" if i.alias_locked else "cascade_rename")
                     for i in selected
                     if i.action == DiffAction.RENAME_CANDIDATE}
            for item in selected:
                if item.cleanup_mode == "name_conflict" or (item.action == DiffAction.ADD and not item.hmi_var_name):
                    raise ValueError(item.reason or "实时库命名冲突，请调整名称后重新扫描")
                if modes.get(item.item_id) == "cascade_rename":
                    if item.cleanup_mode == "cascade_conflict" and not item.alias_locked:
                        raise ValueError(item.reason)
                    if item.alias_locked or item.old_tag.alias_locked:
                        raise ValueError("原别名已锁定，请显式选择保留旧名或先解锁")
            binding = self._prepare_source(binding, row["raw_root"], reuse_only=True)
            if online_delete:
                stu_delete_capability.reconcile_pin(binding, row, self.root / "connections")
            if _source_evidence(binding) != row["context"].get("source_pin", {}):
                raise ValueError("同源符号或编辑器连接与扫描时不符，请重新扫描")
            if binding.hmi_mode == "online_stu" and any(i.action in stu_inventory._EDITS for i in selected):
                row["current_mappings"] = self.db.list_mappings(bid)
            try:
                if online_delete:
                    binding = stu_delete.connect(binding, row, self.root)
                    stu_delete_capability.reconcile_pin(binding, row, self.root / "connections")
                    if _source_evidence(binding) != row["context"]["source_pin"]:
                        raise ValueError("在线删除能力核验后工程连接或符号摘要变化，请重新扫描")
                execute = self._executor(binding, selected, modes, row, allow_static_cleanup)
                try:
                    with stage("preflight_ms"):
                        execution = execute(dry_run=True)
                except StuMissingProjectKey as missing:
                    if not allow_stu_initialization:
                        raise
                    from engine.adapters.hmi.stu_lifecycle import initialization_executor
                    execute = initialization_executor(binding, selected, row, self.root / "stu", missing)
                    execution = execute(dry_run=True)
                else:
                    if allow_stu_initialization:
                        raise ValueError("未确认空白设备缺少工程键，禁止使用首次关联模式")
            except (ValueError, RuntimeError) as error:
                if binding.hmi_mode == "online_stu":
                    message = report_error(error)
                    self.db.record_preflight(bid, run_id, done, message, uncertain="禁止重放" in message)
                raise
            if row.get("error_message") and binding.hmi_mode == "online_stu":
                self.db.record_preflight(bid, run_id, done)
            accepted = execution.accepted_ids
            if not accepted.issubset(i.item_id for i in selected):
                raise ValueError("HMI 预检返回了未选中的变更")
            backup_id = None
            if accepted and not dry_run:
                completed = done | accepted
                outstanding = [i for k, i in choices.items() if k not in completed]
                pending = any(i.execution_tier == "require_confirm" for i in outstanding)
                status = "pending_confirmation" if pending else ("partial" if outstanding else "applied")
                with self._commit_snapshot(binding, row) as backup:
                    backup_id = backup["backup_id"]
                    with stage("commit_ms"):
                        execution = execute(dry_run=False, backup=dict(backup))
                    published = execution.receipt.get("project_sha256")
                    if not published or published != hmi.fingerprint(binding):
                        raise RuntimeError("写入后的 HMI 与回执 SHA-256 不符，请保留现场")
                    backup["published_sha256"] = published
                    self.db.record_publication(bid, backup_id, published)
                    if execution.accepted_ids != accepted:
                        raise RuntimeError("实际写入范围与预检不符")
                    if binding.hmi_mode == "online_stu":
                        # Jet may compact the file at close without changing
                        # a single table. Retain a pinned image for comparison.
                        image = Path(backup["manifest_path"]).with_name("published.MCS")
                        with self.hmi.path(binding).open("rb") as source, image.open("xb") as saved:
                            shutil.copyfileobj(source, saved)
                        if _rollback_sha(image) != published or self.hmi.fingerprint(binding) != published:
                            raise RuntimeError("保留发布副本期间 MCS 发生变化")
                    if not done and row["context"].get("retired_mappings"):
                        self.db.archive_retired_mappings(bid, [
                            CanonicalTagIR.from_dict(t) for t in row["context"]["retired_mappings"]])
                    removed_keys = set(execution.removed)
                    # Native paths of secondary channels can differ from the
                    # historical PLC keys. Drop every mapping of a deleted ID.
                    deleted_ids = {i.old_tag.hmi_var_id for i in selected if i.item_id in accepted and i.old_tag
                                   and i.old_tag.hmi_var_id is not None and i.action in
                                   (DiffAction.DELETE, DiffAction.VISIBILITY_REVOKED, DiffAction.ORPHAN_HMI_VARIABLE)}
                    if deleted_ids:
                        removed_keys.update(t.canonical_key for t in self.db.list_mappings(bid)
                                            if t.hmi_var_id in deleted_ids)
                    for key in removed_keys:
                        self.db.delete_mapping(bid, key)
                    self.db.save_mappings(bid, execution.upserts)
                    self.db.record_apply(run_id, status, completed, backup_id, published)
                    info = evidence(config, binding, execution.receipt, committed=True)
                    if not automatic:
                        for key in ("timings_ms", "collection"):
                            if key in row.get("receipt", {}):
                                info["receipt"][key] = {**row["receipt"][key], **info["receipt"].get(key, {})}
                    self.db.set_evidence(run_id, info)
                    if automatic:
                        mode = mode_of(binding)
                        self.db.add_event(bid, run_id, "auto_synced", binding.name,
                                          f"已自动同步 {len(accepted)} 项（{mode}）")
            details = execution.details
            for detail in details:
                detail["dry_run"] = dry_run
            details.extend(dict(item_id=k, accepted=False, reason="此前已执行") for k in item_ids if k in done)
            receipt = getattr(execution, "receipt", {}) or {}
            skipped = len(item_ids) - len(accepted)
            return dict(run_id=run_id, status="dry_run" if dry_run else ("partial" if skipped else "applied"),
                        applied_count=len(accepted), skipped_count=skipped, backup_id=backup_id,
                        details=details, **evidence(config, binding, receipt, committed=bool(backup_id)))

    def rollback(self, bid, backup_id, *, published_copy=None, force=False, confirm_backup_id=None):
        if type(force) is not bool:
            raise ValueError("force 须为布尔值")
        with self._lock(bid), self.db.transaction():
            config = self._binding(bid)
            writable(config, required=True)
            record = self.db.get_backup(bid, backup_id)
            if record["investigation_only"]:
                raise ValueError("写入结果未确认，该备份仅供调查，禁止回滚")
            if record["execution_mode"] == "archived" or record["restored_at"]:
                raise ValueError("旧工程备份或已还原的备份不能用于本次回滚")
            if force and (not backup_id or confirm_backup_id != backup_id or published_copy is not None):
                raise ValueError("强制恢复须明确确认同一备份 ID，且不可指定发布副本")
            if force:
                from engine.adapters.hmi.auto_route import assert_offline_available
                mode = "offline_mcp" if config.hmi_platform == "mcgs_pro" else "offline_mcs"
                binding = replace(config, hmi_mode=mode)
                assert_offline_available(binding)
            else:
                binding = self._rollback_binding(config, record)
            hmi = self._hmi(binding)
            path = hmi.path(binding)
            if Path(record["source_path"]).resolve() != path.resolve():
                raise ValueError("备份与当前绑定不符")
            from .rollback import read_manifest
            manifest = read_manifest(record["manifest_path"])
            keys = ["source_sha256", "backup_id", "backup_path", "bak_path", "bak_sha256"]
            if any(record[key] != manifest.get(key) for key in keys):
                raise ValueError("备份清单与台账不符")
            baseline = [CanonicalTagIR.from_dict(t) for t in json.loads(record["baseline_json"])]
            if binding.hmi_mode == "online_stu":
                record["current_mappings"] = self.db.list_mappings(bid)
            if force:
                safety = create_backup(path, self.root / "backups")
                self.db.add_backup(bid, safety, self.db.list_mappings(bid), execution_mode=mode)
            self.db.save_mappings(bid, baseline, replace_all=True)
            self.db.mark_restored(bid, backup_id)
            if force:
                assert_offline_available(binding)
                restored = restore_backup(record["manifest_path"], expected_source=path, expected_record=record,
                                          expected_project_sha256=safety["source_sha256"],
                                          expected_bak_sha256=safety["bak_sha256"])
                self.db.record_publication(bid, safety["backup_id"], restored["sha256"])
                restored["safety_backup_id"] = safety["backup_id"]
            else:
                restored = self._restore(binding, record, manifest, published_copy)
            proof = restored.get("rollback_verification", {})
            reopened = proof.get("same_process_reopened") is True and proof.get("native_compile_verified") is True
            info = evidence(config, binding, dict(restored_sha256=restored["sha256"],
                                                  native_compile_verified=reopened, errors=0 if reopened else None),
                            committed=reopened)
            return dict(restored, **info)

    def _rollback_binding(self, binding, record):
        from engine.adapters.hmi.auto_route import assert_offline_available
        mode = record["execution_mode"] or binding.hmi_mode
        if mode == "auto":
            raise ValueError("旧备份缺少可核验的原始写入路线")
        if mode == "online_pro":
            mode = "offline_mcp"  # Only after the original publication is exclusively available.
        if mode == "online_stu" and record.get("connection_sha256"):
            connection = Path(record["manifest_path"]).with_name("stu_connection.json")
            if _rollback_sha(connection) != record["connection_sha256"]:
                raise ValueError("原始发布的 Stu 连接回执已变更，禁止回滚")
            binding = replace(binding, hmi_options=dict(binding.hmi_options, connection=str(connection)))
        binding = replace(binding, hmi_mode=mode)
        driver_registry.local_project_path(binding.hmi_project_path)
        if mode != "online_stu":
            assert_offline_available(binding)
        return self._verify(binding)

    def _restore(self, binding, record, manifest, published_copy=None):
        online = binding.hmi_mode == "online_stu"
        if published_copy is not None and not online:
            raise ValueError("发布副本校验仅限 online_stu 绑定")
        hmi = self._hmi(binding)
        path = hmi.path(binding)
        sidecar = path.with_name(path.name + ".bak")
        if online:
            pid, created = _stu_identity(binding)
            if _stu_processes().get(pid) == created and record.get("connection_sha256"):
                if published_copy is not None:
                    raise ValueError("已打开的工程仅允许使用原始发布回执回滚")
                from engine.adapters.hmi.stu_lifecycle import rollback_open
                return rollback_open(self._route(binding), record)
            _require_stu_closed(binding)
            if published_copy is None:
                image = Path(record["manifest_path"]).with_name("published.MCS")
                if image.exists():
                    published_copy = image
        published_sha = record["published_sha256"]
        current_sha = hmi.fingerprint(binding)
        if not published_sha or not current_sha or (current_sha != published_sha and published_copy is None):
            raise ValueError("写入后工程已变化，禁止用旧备份覆盖")
        if online:
            copy = Path(published_copy).expanduser().absolute() if published_copy is not None else None
            if copy is not None and (_rollback_sha(copy) != published_sha or copy.samefile(path)):
                raise ValueError("发布副本必须独立且 SHA-256 与台账一致")
            bak_sha = sidecar_digest(path)
            # Stu may remove the sidecar on exit, or rotate a known image into it.
            compare_bak = bak_sha not in {
                None, record["bak_sha256"], record["source_sha256"], published_sha, current_sha}
            if compare_bak:
                from .rollback import verified_delete_checkpoint
                compare_bak = not verified_delete_checkpoint(path, record, bak_sha)
            if compare_bak:
                if copy is None or not record["bak_sha256"] or copy.samefile(sidecar):
                    raise ValueError("工程备份旁文件已变化")
                bak_tables = _compare_closed_stu(copy, sidecar, published_sha, bak_sha)
            if current_sha != published_sha:
                tables = _compare_closed_stu(copy, path, published_sha, current_sha)
        else:
            bak_sha = sidecar_digest(path)
            allowed = {record["bak_sha256"]}
            if record["execution_mode"] == "online_pro":
                allowed.update((record["source_sha256"], published_sha))
            if bak_sha not in allowed:
                raise ValueError("工程备份旁文件已变化")
        if online:
            if ((copy is not None and _rollback_sha(copy) != published_sha)
                    or _rollback_sha(sidecar) != bak_sha or _rollback_sha(path) != current_sha):
                raise ValueError("回滚校验期间工程、发布副本或旁文件已变化")
            _require_stu_closed(binding)
        if binding.hmi_mode == "offline_mcp":
            from engine.adapters.hmi.mcgs_pro_bridge import rollback_offline
            restored = rollback_offline(binding, record, expected_sha256=published_sha, expected_bak_sha256=bak_sha)
        else:
            restored = restore_backup(record["manifest_path"], expected_source=path, expected_record=record,
                                      expected_project_sha256=current_sha, expected_bak_sha256=bak_sha)
        if online:
            restored["rollback_verification"] = dict(
                stu_closed_verified=True, published_sha256=published_sha,
                published_copy_sha256=published_sha if copy is not None else None,
                before_restore_sha256=current_sha, logical_equivalence_verified=current_sha != published_sha,
                tables_checked=tables if current_sha != published_sha else 0,
                bak_tables_checked=bak_tables if compare_bak else 0,
                bak_sha256_before=bak_sha, restored_bak_sha256=record["bak_sha256"])
        return restored

    @property
    def active_watchers(self):
        with self._guard:
            return sorted(k for k, obj in self._watchers.items() if obj.running)

    def _can_parallel(self, binding):
        return (binding.plc_platform == "tia_portal" and binding.hmi_platform == "mcgs_stu"
                and binding.hmi_mode in ("auto", "online_stu") and writable(binding)
                and not binding.plc_filter.get("allow_unsaved")
                and not binding.plc_filter.get("raw_root") and type(self.hmi) is McgsStuAdapter
                and binding.hmi_driver in ("auto", "siemens_s7plus")
                and Path(binding.plc_project_path).suffix.lower() in TiaPortalAdapter.capabilities.project_extensions
                and not any(binding.hmi_options.get(k) for k in
                            ("tia_tags_manifest", "cache_receipt", "aglink_cache")))

    def start_watch(self, bid):
        with self._lock(bid):
            binding = self._binding(bid)
            self._plc(binding)
            if bid in self.active_watchers:
                return

            def scan_saved():
                with self._lock(bid):
                    if self._watchers.get(bid) is watcher:
                        self.scan(bid, trigger="watch", auto_execute_safe=True)

            def watch_error(error):
                with self._lock(bid):
                    if self._watchers.get(bid) is watcher:
                        self.db.add_event(bid, "", "watch_error", binding.name, report_error(error))

            factory = {"tia_portal": ProjectWatcher, "inovance_ifa": IfaProjectWatcher,
                       "tabular_plc": SingleFileWatcher, "codesys_plcopen": SingleFileWatcher}[binding.plc_platform]
            options = {k: v for k, v in self._timing.items() if v is not None}
            if factory is not ProjectWatcher:
                options.setdefault("debounce_seconds", 2.0)
                options.setdefault("poll_interval", 0.5)
            if factory is IfaProjectWatcher and binding.plc_filter.get("ifa_mode") == "openapi":
                from engine.adapters.plc.inovance_ifa import make_ifa_probe
                options["openapi_probe"] = self.ifa_probe or make_ifa_probe(binding.plc_filter)
            watcher = factory(binding.plc_project_path, scan_saved, on_error=watch_error, **options)
            with self._guard:
                self._watchers[bid] = watcher.start()
                if self._can_parallel(binding) and not self._warmup:
                    from .parallel_scan import warm_clients
                    self._warmup = threading.Thread(target=warm_clients, name="sync-prewarm", daemon=True,
                                                    args=(self.root, watcher.backend))
                    self._warmup.start()
            self.db.set_watch(bid, True)

    def _stop(self, bid):
        with self._guard:
            watcher = self._watchers.pop(bid, None)
        if watcher:
            watcher.stop()

    def stop_watch(self, bid):
        with self._lock(bid):
            self._binding(bid)
            self._stop(bid)
            self.db.set_watch(bid, False)

    def resume_watchers(self):
        for binding in self.db.list_bindings():
            if binding.auto_watch_enabled:
                try:
                    self.start_watch(binding.binding_id)
                except Exception as error:
                    self.db.add_event(binding.binding_id, "", "watch_error", binding.name, report_error(error))

    def close(self):
        with self._guard:
            watchers = list(self._watchers.values())
            self._watchers.clear()
        for watcher in watchers:
            watcher.stop(wait=True)
        self.tia_daemon.close()
        if self._warmup:
            self._warmup.join()
        from engine.adapters.hmi.s7_cache import close_codec, close_g2
        from engine.adapters.hmi.stu_daemon import close_stu
        close_stu()
        close_g2()
        close_codec()
