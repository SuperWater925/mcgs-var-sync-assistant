"""Fan out read-only work for a watched, saved TIA revision.

All three futures finish before publication, including on failure. No editor
mutation is ever retried. Only a moving PLC revision can restart acquisition.
"""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
import logging

from engine.adapters.hmi import s7_cache
from engine.adapters.plc.tia_portal import _is_preview, _catalog_incomplete
from engine.adapters.hmi.mcgs_stu import StuBridge
from engine.adapters.hmi.stu_python import SESSION_KEYS, file_sha
from .rollback import sidecar_digest
from .sync_trace import current_scan, stage
from .watcher import wait_for_saved_project


def warm_clients(root, backend):
    # Import and load only. Do not open a project, connect, or enumerate PIDs.
    from engine.adapters.hmi.stu_daemon import warm_stu
    log = logging.getLogger("engine.core.sync_trace")
    for name, warm in (("stu", warm_stu), ("g2", lambda: s7_cache.warm_g2(root / "cache"))):
        try:
            log.info("watch_backend=%s prewarm=%s ready pid=%s", backend, name, warm())
        except Exception:
            log.exception("后台预热失败，首次请求时重新初始化 %s", name)


def _inventory(engine, config):
    with stage("hmi_branch_ms"):
        with stage("route_ms"):
            route = engine._route(config)
        with stage("verify_ms"):
            binding = engine._verify(route)
        hmi = engine._hmi(binding)
        if binding.hmi_mode != "online_stu":
            return route, binding, hmi.fingerprint(binding), None, None
        conn = binding.hmi_options["connection"]
        connection_sha = file_sha(conn)
        verified = current_scan().ready
        if verified is not None:
            expected, ready = verified
            if expected != connection_sha:
                raise ValueError("Stu 工程就绪核验后连接已变化")
        else:
            with stage("ready_ms"):
                ready = hmi.wait_until_ready(binding)
        with stage("preimage_ms"):
            sha = hmi.fingerprint(binding)
            side = sidecar_digest(Path(binding.hmi_project_path))
            bridge = StuBridge.from_binding(binding)
            catalogs = bridge.catalogs()
            if (not sha or file_sha(conn) != connection_sha or
                    any(tuple(row.get(k) for k in SESSION_KEYS) != bridge._session
                        for row in (ready, *catalogs, *bridge._pages))):
                raise ValueError("读取目录时 Stu 连接或会话已变化，请重新扫描")
            origin = (binding.hmi_project_path, binding.hmi_device,
                      binding.hmi_options["device_row"], connection_sha)
            return route, binding, sha, side, (origin, catalogs, bridge._pages)


def _export(plc, config, force_full):
    with stage("tia_ms"):
        return plc.collect(config, raw_root=None, force_full=force_full)


def acquire(engine, config, plc, force_full):
    project = s7_cache._local(Path(config.plc_project_path)).resolve(strict=True)
    trace = current_scan()
    trace.fast = True
    for attempt in range(2):
        with stage("stable_ms"):
            wait_for_saved_project(project)
        with stage("fingerprints_ms"):
            revision = s7_cache._fingerprints(project)
        trace.driver = trace.ready = None
        with stage("parallel_ms"):
            with ThreadPoolExecutor(max_workers=3, thread_name_prefix="saved-tia") as pool:
                exported = pool.submit(copy_context().run, _export, plc, config, force_full)
                native = pool.submit(copy_context().run, s7_cache.prefetch_s7, config, engine.root / "cache", revision)
                inventory = pool.submit(copy_context().run, _inventory, engine, config)
        with stage("join_ms"):
            # Check the shared source again even when a detached probe failed.
            if revision != s7_cache._fingerprints(project):
                if not attempt:
                    trace.times["revision_retries"] = 1
                    continue
                raise ValueError("并行采集期间博图工程持续变化，请保存后重新扫描")
            tags = exported.result()
            receipt = plc.last_receipt
            if (receipt["capture"].get("saved_revision_stable") is not True
                    or Path(receipt["project"]["path"]).resolve() != project):
                raise ValueError("并行采集未确认博图工程已保存或版本稳定，请重新扫描")
            if (receipt.get("access_mode") not in ("attach", "headless")
                    or _is_preview(receipt) or _catalog_incomplete(receipt)):
                receipt["preview_only"] = True
                prefetched = None
            else:
                prefetched = native.result()
            if prefetched is not None:
                if prefetched.fingerprints != revision:
                    raise ValueError("并行符号缓存与博图工程指纹不一致")
                trace.times.update(prefetched.timings_ms)
            route, binding, sha, side, before = inventory.result()
            target = Path(binding.hmi_project_path)
            if before is not None:
                if (engine._hmi(binding).fingerprint(binding) != sha or sidecar_digest(target) != side
                        or file_sha(binding.hmi_options["connection"]) != before[0][-1]):
                    raise ValueError("并行采集期间 HMI、备份或连接已变化，请重新扫描")
                trace.prefetched_catalogs = before
                trace.pins = [dict(path=str(project.parent / k), sha256=v) for k, v in revision.items()]
                trace.pins.append(dict(path=str(target) + ".bak", sha256=side))
            return route, binding, sha, tags, prefetched
