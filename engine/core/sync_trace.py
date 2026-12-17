"""A synchronous scan and its immediate automatic commit share one private scope.

Only numeric diagnostics survive the scope. No catalog or connection can be
recovered by a later HTTP request, a worker thread or a retried plan.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
import math
from time import perf_counter_ns


_active = ContextVar("sync_scan", default=None)
_log = logging.getLogger(__name__)
current_scan = _active.get


class ScanTrace:
    def __init__(self):
        self.start = perf_counter_ns()
        self.run_id = None
        self.times = dict.fromkeys(("route_ms", "verify_ms", "tia_ms", "ready_ms", "s7_cache_ms",
                                    "snapshot_ms", "diff_ms", "apply_ms"), 0)
        self.collection = {}
        self.driver = None
        self.snapshot_complete = False
        self.preimage = None
        self.hmi_preview = False
        self.auto_route = None
        self.fast = False
        self.prefetched_catalogs = self.ready = None
        self.pins = []

    def collected(self, receipt):
        self.collection = {key: receipt[key] for key in (
            "elapsed_ms", "connect_ms", "collection_ms", "reused_connection", "exported_count",
            "reused_count", "removed_count", "xml_cache_hits", "ir_cache_hit")
            if type(receipt.get(key)) in (int, bool)}

    def native_dispatch(self, operation, receipt):
        # Queue wall time is contained in the enclosing command's time.
        # Older engines may not report this field. Never infer it from a file.
        ms = receipt.get("queue_dispatch_elapsed_ms")
        if type(ms) not in (float, int) or not 0 <= ms <= 86_400_000 or not math.isfinite(ms):
            return
        self.times["sync_queue_ms"] = round(self.times.get("sync_queue_ms", 0) + ms, 3)
        field = {"device-s7plus-plan": "native_plan_ms",
                 "device-s7plus-import": "native_import_ms", "compile": "native_compile_ms",
                 "project-save": "native_save_ms"}.get(operation)
        if field:
            self.times[field] = round(ms, 3)

    def finish(self):
        self.times.setdefault("total_ms", round((perf_counter_ns() - self.start) / 1e6, 2))
        return dict(timings_ms=self.times, collection=self.collection)


@contextmanager
def stage(name):
    trace = current_scan()
    if trace is None:
        yield
        return
    start = perf_counter_ns()
    try:
        yield
    finally:
        trace.times[name] = round(trace.times.get(name, 0) + (perf_counter_ns() - start) / 1e6, 2)


@contextmanager
def scan_trace(db):
    trace = ScanTrace()
    token = _active.set(trace)
    try:
        yield trace
    finally:
        _active.reset(token)
        trace.driver = trace.preimage = trace.auto_route = trace.prefetched_catalogs = trace.ready = None
        trace.pins.clear()
        if trace.run_id:
            diagnostics = trace.finish()
            _log.info("run_id=%s timings_ms=%s collection=%s", trace.run_id,
                      json.dumps(trace.times), json.dumps(trace.collection))
            try:
                db.record_diagnostics(trace.run_id, diagnostics)
            except Exception:
                # An observability failure cannot invalidate a committed write.
                _log.exception("无法保存同步耗时 run_id=%s", trace.run_id)
