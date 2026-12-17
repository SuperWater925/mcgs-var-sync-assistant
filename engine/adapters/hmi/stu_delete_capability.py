"""Negotiate Stu write capabilities for one editor and verified delivery.

Only the private connection cache may be extended. Never overwrite a configured
receipt, touch a backup, or treat a deployment as permission to edit a project.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from engine.core.errors import process_json
from engine.bridge_paths import portable_bundle
from . import auto_route
from .mcgs_stu_bridge import _skill_root

# Historical digest exported for older callers. It does not authorize any operation.
ENGINE_SHA256 = "29a367732df11cf2ec843023c289e7d8ee16247f019e5cc69b79b2bf71584f8c"
_OPS = ("data-delete-batch", "device-channel-delete")
# Accessed under auto_route._ATTACH, the same lock as editor discovery.
_CAPS = OrderedDict()
_HANDOFFS = OrderedDict()


def _remember(cache, key, value):
    cache[key] = value
    cache.move_to_end(key)
    if len(cache) > 128:
        cache.popitem(last=False)


def _check(condition, reason):
    if not condition:
        raise ValueError(reason)


def _identity(doc):
    pid, created = auto_route._identity(doc, "stu")
    target = doc["target"]
    active = doc.get("active_engine")
    thread = target.get("ui_thread")
    _check(type(thread) is int and 0 < thread <= 0xffffffff and isinstance(active, dict),
           "未核实 Stu 主线程或已加载的业务引擎")
    engine, scope, bootstrap = (active.get(k) for k in
                               ("sha256", "engine_scope_sha256", "bootstrap_scope_sha256"))
    _check(all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in (engine, scope, bootstrap))
           and scope == doc.get("scope_sha256"), "Stu 业务引擎、交付范围或连接摘要不完整")
    return (pid, thread, created, engine, scope), bootstrap, Path(target["editor"])


def _same_editor(old, new):
    prior, initial_boot, editor = _identity(old)
    current, boot, path = _identity(new)
    queue = new.get("queue_liveness")
    _check(prior[:3] == current[:3] and initial_boot == boot and editor == path
           and current[3:] != prior[3:]
           and new.get("reused_connection") is True
           and new.get("phase") == "ready" and isinstance(queue, dict) and queue.get("verified") is True
           and all(new.get(k, False) is False for k in ("software_started", "project_closed", "project_reopened")),
           "Stu 热切后进程、线程、桥接范围或已加载的删除引擎未通过核验")


def _release():
    """Check the selected publisher's records without consulting other installations."""
    from .s7_cache import _local

    def file(root, name):
        selected = (root / name).resolve(strict=True)
        if not selected.is_relative_to(root.resolve(strict=True)):
            raise ValueError("release path outside component")
        return _local(selected)

    skill = _skill_root()
    try:
        pointer = json.loads(file(skill, "turnkey-location.json").read_bytes())
        bundle = portable_bundle(skill) or Path(pointer["bundle_root"])
        if not bundle.is_absolute():
            raise ValueError("unresolved bundle")
        metadata = json.loads(file(bundle, "bundle.json").read_bytes())
        relative = metadata.get("business_engines", {}).get("stu", "engine/business/stu/McgsStuBusinessEngine.dll")
        dll = file(bundle, relative)
        manifest = json.loads(file(dll.parent, "stu-engine-manifest.json").read_bytes())
        sources = sorted((row["file"], row["sha256"]) for row in manifest["sources"])
        source_sha = sha256(json.dumps(sources, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        actual = sha256(dll.read_bytes()).hexdigest()
        if (not pointer["release"] or metadata["release"] != pointer["release"] or manifest["family"] != "stu"
                or manifest["file"].casefold() != dll.name.casefold() or manifest["sha256"].lower() != actual
                or pointer["stu_engine_sha256"].lower() != actual
                or source_sha != pointer["stu_engine_source_sha256"].lower() or not sources
                or len({name.casefold() for name, _ in sources}) != len(sources)):
            raise ValueError("release manifest mismatch")
        for name, digest in sources:
            if sha256(file(skill, name).read_bytes()).hexdigest() != digest.lower():
                raise ValueError("source file mismatch")
        return file(skill, "scripts/turnkey.py"), bundle
    except (OSError, TypeError, KeyError, AttributeError, ValueError, RecursionError) as exc:
        raise ValueError("Stu 在线删除包未通过核验，请检查桥接指针、源码清单及 DLL 摘要。") from exc


def _prepare_args(script, bundle, old):
    # -I omits the trusted CLI's own siblings. Add only that directory.
    return [sys.executable, "-I", "-B", "-X", "utf8", "-c",
            "import runpy,sys,pathlib;sys.argv=sys.argv[1:];"
            "sys.path.insert(0,str(pathlib.Path(sys.argv[0]).parent));"
            "runpy.run_path(sys.argv[0],run_name='__main__')", str(script),
            "prepare-online", "--family", "stu", "--pid", str(old["target"]["pid"]),
            "--editor", old["target"]["editor"], "--bundle-root", str(bundle), "--no-download"]


def _prepare(command, work):
    proc = subprocess.run(command, cwd=work, capture_output=True, stdin=subprocess.DEVNULL,
                          env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1"),
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=420)
    return process_json(proc, stage="Stu 同进程热切删除引擎")


def _path(work, digest):
    return Path(work) / f"stu-delete-{digest}.json"


def switched_connection(original, work):
    """Reuse a previously verified private receipt, never an editor identity hint alone."""
    raw = original.read_bytes()
    path = original
    visited = set()
    while True:
        if path in visited:
            raise ValueError("Stu 连接缓存循环引用")
        visited.add(path)
        next_path = _path(work, sha256(raw).hexdigest())
        if not os.path.lexists(next_path):
            break
        path = auto_route._connection_file(str(next_path))
        previous, raw = json.loads(raw), path.read_bytes()
        current = json.loads(raw)
        _same_editor(previous, current)
    return path


def reconcile_pin(binding, row, work):
    """Permit only the in-process verified old → new SHA handoff for this project."""
    pins = row.get("context", {}).get("source_pin", {})
    old = pins.get("connection")
    if not old:
        return
    path = auto_route._connection_file(binding.hmi_options["connection"])
    if path == _path(work, old):
        with auto_route._ATTACH:
            new = _HANDOFFS.get((path, Path(binding.hmi_project_path)))
            if new and sha256(path.read_bytes()).hexdigest() == new:
                pins["connection"] = new


def _capabilities(bridge, doc, raw):
    session, boot, _ = _identity(doc)
    _check(bridge._session in (None, session) and bridge._connection_sha == sha256(raw).digest(),
           "删除预检期间 Stu 会话已变化，请重新扫描")
    key = session, boot, bridge._connection_sha
    if key in _CAPS:
        # The next native read/write is still pinned by the native queue, PID,
        # engine scope, process creation, project path and receipt SHA.
        bridge._session = session
        bridge.rename_available = _CAPS[key]
        return True
    report = bridge._call("capabilities")
    _check(bridge._session == session and report.get("bridge_bootstrap_scope_sha256") == boot
           and report.get("read_only") is True and report.get("write_attempted", False) is False,
           "Stu 能力核验未确认原进程和引擎身份")
    bridge.pin(bridge.expected)
    features, writes = report.get("features"), report.get("native_write")
    if (isinstance(features, dict) and isinstance(writes, list)
            and not any(op in features or op in writes for op in _OPS)):
        return False
    _check(isinstance(features, dict) and isinstance(writes, list)
           and all(isinstance(features.get(op), dict) and features[op].get("state") == "located"
                   and features[op].get("registered", True) is True and op in writes
                   and features[op].get("native_action_executed", False) is False for op in _OPS),
           "当前 Stu 在线桥未定位删除通道和实时库变量的原生能力，无法在线删除，未关闭工程")
    op = "data-rename-referenced"
    feature = features.get(op)
    bridge.rename_available = (isinstance(feature, dict) and feature.get("state") == "located"
                               and feature.get("registered", True) is True and op in writes
                               and feature.get("native_action_executed", False) is False)
    _remember(_CAPS, key, bridge.rename_available)
    return True


def _with_connection(bridge, path):
    binding = replace(bridge.binding, hmi_options=dict(bridge.binding.hmi_options, connection=str(path)))
    updated = type(bridge).from_binding(binding, work_dir=bridge.work_dir)
    updated.pin(bridge.expected)
    return updated


def is_verified_v2(bridge):
    """Recheck the exact v2 session returned by this run's capability gate."""
    proof = getattr(bridge, "_verified_delete_v2", None)
    if not proof or bridge._uncertain:
        return False
    try:
        raw = auto_route._connection_file(bridge.connection).read_bytes()
        session, _, _ = _identity(json.loads(raw))
        return (session == bridge._session
                and sha256(raw).digest() == bridge._connection_sha
                and proof == (session, bridge._connection_sha, _release()))
    except (ValueError, OSError, KeyError, TypeError, RecursionError):
        return False


def ensure_delete_capability(bridge, work):
    """The caller has pinned the original project SHA and connection before entry."""
    with auto_route._ATTACH:
        bridge._verified_delete_v2 = None
        release = _release()
        original = auto_route._connection_file(bridge.connection)
        raw = original.read_bytes()
        old = json.loads(raw.decode("utf-8-sig"))
        _check(bridge._connection_sha == sha256(raw).digest(), "删除预检期间 Stu 连接已变化，请重新扫描")
        work = Path(work).resolve()
        current = switched_connection(original, work)
        if current != original:
            bridge = _with_connection(bridge, current)
            raw = current.read_bytes()
            old = json.loads(raw)
        if _capabilities(bridge, old, raw):
            bridge._verified_delete_v2 = (bridge._session, bridge._connection_sha, release)
            return bridge
        work.mkdir(parents=True, exist_ok=True)
        command = _prepare_args(*release, old)
        final = _path(work, sha256(raw).hexdigest())
        pending = final.with_suffix(".pending")
        try:
            with pending.open("xb") as stream:
                stream.write(sha256(raw).hexdigest().encode("ascii"))
        except FileExistsError:
            raise RuntimeError("Stu 引擎热切结果待核实，禁止重放。请先核对连接状态") from None
        candidate = final.with_suffix(".candidate.json")
        try:
            upgraded = _prepare(command, work)
            _same_editor(old, upgraded)
            bridge.pin(bridge.expected)
            data = json.dumps(upgraded, ensure_ascii=False, allow_nan=False).encode()
            with candidate.open("xb") as stream:
                stream.write(data)
            probe = _with_connection(bridge, candidate)
            _check(_capabilities(probe, upgraded, data), "新连接没有原生删除能力")
            _check(not os.path.lexists(final), "Stu 热切连接缓存被替换")
            os.replace(candidate, final)
            _remember(_HANDOFFS, (final, Path(bridge.project)), sha256(data).hexdigest())
            result = _with_connection(bridge, final)
            _check(_capabilities(result, upgraded, data), "最终连接没有原生删除能力")
            result._verified_delete_v2 = (result._session, result._connection_sha, release)
            pending.unlink()
            return result
        except Exception as exc:
            raise RuntimeError(f"Stu 同会话热切未通过核验，禁止重放。未提交删除，请核实原连接。{exc}") from exc
