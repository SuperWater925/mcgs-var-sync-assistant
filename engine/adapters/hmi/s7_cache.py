"""Detached S7Plus cache for a verified, saved TIA export.

Only the AP metadata and its two storage components are staged. The vendor
helper never sees the live project directory. Generated options are runtime
evidence, not a change to the user's persistent binding.
"""
from __future__ import annotations

import atexit
from collections import OrderedDict
from dataclasses import dataclass, replace
from time import perf_counter
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import logging
import tempfile
from threading import Lock

try:
    from concurrent import interpreters
except ImportError:  # Python 3.11-3.13 keep the isolated subprocess path.
    interpreters = None

from engine.bridge_paths import driver_directory
from engine.adapters.plc.simaticml import _skill
from engine.adapters.plc.tia_portal import TIA_VERSIONS, check_tia_version
from engine.ir.models import BindingConfig
from .g2_daemon import G2Daemon
from .mcgs_stu_bridge import _check, _manifest, _sha, _skill_root


_COMPONENTS = ("System/PEData.plf", "System/PEData.idx")
_AGLINK = b"AGLINK\0\0"
_G2 = {
    "AGLink40.dll": "9cb1baeea8f19410e0349969634ee8e0c710257ccc047249312f30fa6463c569",
    "libcrypto-3.dll": "70225afe81bca783451d97fa2067aa2bffcf61555be68b6bba5c0c60237b4e95",
    "libssl-3.dll": "007cd7714068529e3b890dba7950460bb8d985a4a427ee72ddb0d77f9b3403eb",
    "Siemens_S7plus_1200_1500_Tag.ui": "3dd2a66a7c3fac73ad6789fd5b2486574adc78d23c21050ce179240b7489bea0",
    "siemens_s7plus_1200_1500_tag.dll": "b24db2961fd034d0c1f871e7aa3a2f05d58ac02b3724eb606f48afa66399a394",
}
_LOCK = Lock()
_MEMORY_LOCK = Lock()
_PROJECT_DIGESTS = OrderedDict()
_MANIFESTS = OrderedDict()
_AP20_ALIASES = OrderedDict()
_SNAPSHOTS = OrderedDict()


def _local(path: Path, *, folder=False) -> Path:
    """Reject links at each existing component, including Windows junctions."""
    _check(not str(path).startswith(("\\\\", "//")) and ".." not in path.parts
           and ":" not in str(path)[len(path.drive):], "S7Plus 仅允许本机普通文件路径")
    path = path.absolute()
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            if folder:
                break
            raise
        _check(not stat.S_ISLNK(info.st_mode) and not (getattr(info, "st_file_attributes", 0)
               & stat.FILE_ATTRIBUTE_REPARSE_POINT), f"S7Plus 禁止链接或重解析点 {part}")
        if part == path:
            _check(stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode),
                   f"S7Plus 路径类型不符 {path}")
    return path


def _vendor(platform):
    """Resolve an approved installation, never a DLL path from an API request."""
    root = _local(driver_directory(platform), folder=True)
    for subdir in ("用户定制设备", "PLC/西门子"):
        folder = _local(root / subdir, folder=True)
        if not folder.is_dir():
            continue
        for child in sorted(folder.iterdir()):
            if "s7plus" not in child.name.casefold() or "8.1.0.27" not in child.name:
                continue
            _local(child, folder=True)
            if all((child / name).is_file() and _sha(_local(child / name)) == digest
                   for name, digest in _G2.items()):
                return child
    raise ValueError("未找到可验证的西门子 S7Plus G2 驱动 (8.1.0.27)，无法自动生成符号缓存")


def _fingerprints(project):
    return {key: _sha(_local(project.parent / key)) for key in (project.name, *_COMPONENTS)}


def _remember(cache, key, value, capacity):
    with _MEMORY_LOCK:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > capacity:
            cache.popitem(last=False)


def _change_stamp(path):
    """Include NTFS change time. Python st_ctime on Windows is creation time."""
    info = path.stat()
    changed = info.st_ctime_ns
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        class BasicInfo(ctypes.Structure):
            _fields_ = [(name, ctypes.c_longlong) for name in ("created", "read", "write", "change")] + [
                ("attributes", wintypes.DWORD)]

        read_info = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
        read_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        read_info.restype = wintypes.BOOL
        basic = BasicInfo()
        with path.open("rb") as src:
            if not read_info(msvcrt.get_osfhandle(src.fileno()), 0, ctypes.byref(basic), ctypes.sizeof(basic)):
                return None
        changed = basic.change
    if not info.st_ino or not changed:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed


def _scan_fingerprints(project, revision):
    """Only a read-only scan may reuse digests. Apply rehashes all three files."""
    names = (project.name, *_COMPONENTS)
    files = [_local(project.parent / key) for key in names]
    before = tuple(map(_change_stamp, files))
    if None in before:
        return _fingerprints(project)
    key = (project, revision, before)
    with _MEMORY_LOCK:
        found = _PROJECT_DIGESTS.get(key)
    if found is not None:
        return dict(found)
    result = _fingerprints(project)
    _check(before == tuple(map(_change_stamp, files)), "计算指纹期间博图工程已变化，请重新扫描")
    _remember(_PROJECT_DIGESTS, key, dict(result), 16)
    return result


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _manifest_key(raw, capture, collections):
    # Follow the skill's input set, including its distinction between missing
    # and empty folders. Only walk the private SimaticML export, never TIA.
    files = {}
    for collection in collections:
        folder = _local(raw / collection, folder=True)
        files[collection + "/"] = folder.is_dir()
        if not folder.is_dir():
            continue
        for path in folder.rglob("*"):
            if path.suffix.lower() == ".xml" and path.is_file():
                files[path.relative_to(raw).as_posix()] = _sha(_local(path))
    for name in ("tag_attributes.json", "technology/typed_inventory.json"):
        if os.path.lexists(raw / name):
            files[name] = _sha(_local(raw / name))
    for rel, entry in capture["cache_index"].items():
        rel = rel.replace("\\", "/")
        if rel.partition("/")[0] in collections:
            _check(files.get(rel) == entry["sha256"].lower(), "采集回执与 XML 指纹不一致，请重新扫描")
    semantic = {k: capture[k] for k in ("cpu_name", "project", "capture", "cache_index")}
    return str(raw), sha256(_encoded([semantic, files])).digest()


def scan_manifest(raw, capture):
    """Memoize the normalized skill manifest without trusting stale receipts."""
    from engine.adapters.plc.tia_portal import _validate

    _validate(capture, "export")
    model, rules = _skill()
    raw = _local(Path(raw), folder=True)
    key = _manifest_key(raw, capture, model.COLLECTIONS)
    with _MEMORY_LOCK:
        encoded = _MANIFESTS.get(key)
    if encoded is not None:
        return json.loads(encoded)
    cpu = capture["cpu_name"]
    project = dict(capture["project"], device_name=cpu, app_name=cpu)
    data = model.build_manifest(raw, project=project, capture=capture["capture"])
    result = rules.normalize_manifest(data, tia_plc=cpu)
    _check(key == _manifest_key(raw, capture, model.COLLECTIONS), "解析期间 TIA 导出已变化，请重新扫描")
    encoded = _encoded(result)
    _remember(_MANIFESTS, key, encoded, 2)
    # Use the same JSON data model on the first call and on cache hits.
    return json.loads(encoded)


_PROBE_SOURCE = Path(__file__).with_name("G2SymbolProbe.cs")
_BUILD_LOCK = Lock()


def _process(command, work, *, compile_only=False):
    """Run only the compiler or our one-shot native worker. No shell, editor or inherited console."""
    args = [str(part) for part in command]
    try:
        result = subprocess.run(args, cwd=work, capture_output=True, encoding="utf-8", errors="replace",
                                timeout=25 if compile_only else 15,
                                env={**os.environ, "TEMP": str(work), "TMP": str(work)},
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        logging.exception("S7Plus G2 subprocess timeout")
        raise RuntimeError("S7Plus 探针编译超时，请检查 .NET Framework。" if compile_only else
                           "AGLink 符号生成超时，请检查 S7Plus G2 驱动和原厂授权后重试。") from exc
    if result.returncode:
        logging.error("S7Plus G2 process exit=%d stdout=%s stderr=%s", result.returncode,
                      result.stdout, result.stderr)
        if compile_only:
            raise RuntimeError("S7Plus x86 探针编译失败，请检查 .NET Framework 或引擎日志。")
        if "companion_" in result.stderr:
            raise RuntimeError("AGLink 原厂驱动初始化未通过，请检查 G2 驱动版本与授权。")
        if "project_load_" in result.stderr or "empty_symbols" in result.stderr:
            raise RuntimeError("AGLink 无法读取博图符号，请先按 Ctrl+B 编译、Ctrl+S 保存后重新扫描。")
        from engine.core.errors import subprocess_error
        raise RuntimeError(subprocess_error(result, stage="S7Plus 符号缓存生成"))
    return result.stdout


def _build_probe(work, source, pins, name):
    csc = _local(Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework/v4.0.30319/csc.exe")
    code, constants = work / (name + ".cs"), work / "G2Pins.cs"
    code.write_bytes(source)
    constants.write_bytes(pins)
    _process([csc, "/nologo", "/noconfig", "/reference:System.dll", "/reference:System.Web.Extensions.dll", "/utf8output",
              "/platform:x86", "/optimize+", "/target:exe",
              f"/out:{name}.exe", code, constants], work, compile_only=True)


def _probe(root, *, tree=False):
    if tree:
        path = _skill_root() / "scripts/native/s7plus_probes/NativeTreeProbe.cs"
    else:
        path = _PROBE_SOURCE
    source = _local(path).read_bytes()
    pins = ("using System.Collections.Generic;\ninternal static class G2Pins {\n"
            "internal static readonly Dictionary<string,string> Files = new Dictionary<string,string> {\n"
            + "".join('{"%s","%s"},\n' % pair for pair in sorted(_G2.items())) + "};}\n").encode()
    key = sha256(source + b"\0x86\0" + pins).hexdigest()
    root = _local(Path(root), folder=True)
    root.mkdir(parents=True, exist_ok=True)
    directory = _local(root / key, folder=True)
    exe = directory / (path.stem + ".exe")
    with _BUILD_LOCK:
        if not directory.exists():
            with tempfile.TemporaryDirectory(dir=root, prefix="build-") as temp:
                work = Path(temp)
                _build_probe(work, source, pins, path.stem)
                digest = _sha(_local(work / exe.name))
                (work / "build.json").write_text(json.dumps(dict(key=key, sha256=digest)), encoding="utf-8")
                try:
                    work.rename(directory)
                except FileExistsError:
                    pass  # Another engine process published the identical build key.
        receipt = json.loads(_local(directory / "build.json").read_bytes())
        _check(receipt.get("key") == key and receipt.get("sha256") == _sha(_local(exe)),
               "S7Plus 探针缓存摘要不一致，拒绝执行，请核对引擎缓存。")
    return exe, receipt["sha256"]


def _invoke(exe, digest, vendor, staged, target, work):
    _check(_sha(_local(exe)) == digest, "S7Plus 探针文件已变化，请重新核验。")
    stdout = _process([exe, vendor, staged, target], work)
    try:
        report = json.loads(stdout.lstrip("\ufeff"))
    except ValueError as exc:
        logging.exception("G2 worker response: %r", stdout)
        raise RuntimeError("AGLink 未返回有效的原厂符号生成回执。") from exc
    _check(isinstance(report, dict) and report.get("module_verified") is True
           and type(report.get("activation")) is int and report["activation"] >= 0,
           "AGLink 原厂初始化或模块身份未通过，请检查 G2 驱动和授权。")
    return report


_G2_WORKER = G2Daemon()


@atexit.register
def close_g2():
    _G2_WORKER.close()
    with _MEMORY_LOCK:
        _SNAPSHOTS.clear()


def warm_g2(work_root):
    """Start only the pinned detached worker. Never inspect TIA or a live editor."""
    exe, digest = _probe(Path(work_root) / "s7plus/probes")
    _G2_WORKER.request(exe, digest, _vendor("mcgs_stu"))
    _skill()
    if interpreters is not None:
        with _CODEC_LOCK:
            _get_codec().exec("import engine.adapters.hmi.s7_cache, engine.adapters.hmi.driver_registry")
    return _G2_WORKER.pid


def _generate(project, fingerprints, platform, output, *, probe_root=None, job=None):
    """Use only the approved companion. Never call the uninitialized AGL loader."""
    project = _local(Path(project))
    output = Path(output).absolute()
    parent = _local(output.parent, folder=True)
    probe_root = _local(Path(probe_root or parent / "probes"), folder=True)
    suffix = project.suffix.lower()
    _check(suffix in TIA_VERSIONS and output.suffix == ".aglink" and not os.path.lexists(output)
           and not parent.is_relative_to(project.parent) and not probe_root.is_relative_to(project.parent),
           "S7Plus 需要独立的符号缓存目录和有效的博图工程。")
    _check(fingerprints == _fingerprints(project), "生成符号缓存前博图工程已变化，请重新扫描。")
    vendor = _vendor(platform)
    exe, digest = _probe(probe_root)

    def invoke(source):
        if job is None:
            return _invoke(exe, digest, vendor, source, cache, work)
        return _G2_WORKER.request(exe, digest, vendor, staged=source, output=cache)

    with tempfile.TemporaryDirectory(prefix="s7-") as temp:
        work = _local(Path(temp), folder=True)
        folder = work / "input"
        (folder / "System").mkdir(parents=True)
        staged = folder / ("S7PlusInput" + suffix)
        tracked = {}
        for key, expected in fingerprints.items():
            copied = staged if key == project.name else folder / key
            shutil.copyfile(_local(project.parent / key), copied)
            _check(_sha(copied) == expected, f"博图工程复制期间文件发生变化 {key}")
            tracked[copied] = expected
        cache = work / "symbols.aglink"
        mode = "direct_" + suffix[1:]
        # A successful isolated fallback proves that this exact G2 build
        # rejects this unchanged AP21 envelope. A new PEData still requires
        # a new conversion and all three pre/post snapshot comparisons.
        alias_key = project, fingerprints[project.name], vendor, digest
        with _MEMORY_LOCK:
            use_alias = suffix == ".ap21" and alias_key in _AP20_ALIASES
        try:
            if not use_alias:
                report = invoke(staged)
                use_alias = (suffix == ".ap21" and report.get("load") == "0xFFFA0075"
                             and not os.path.lexists(cache))
            if use_alias:
                alias = staged.with_suffix(".ap20")
                shutil.copyfile(_local(staged), alias)
                tracked[alias] = fingerprints[project.name]
                _check(all(_sha(_local(p)) == v for p, v in tracked.items()), "隔离 AP20 别名与工程快照不符")
                report = invoke(alias)
                mode = "alias_ap20"
            _check(report.get("load") == "0x00000000" and type(report.get("children")) is int
                   and report["children"] > 0 and all(type(report.get(k)) is int and report[k] == 0
                                                      for k in ("save", "free")),
                   "AGLink 加载、保存或释放符号的原厂回执校验失败。")
        finally:
            _check(all(_sha(_local(p)) == v for p, v in tracked.items()) and _fingerprints(project) == fingerprints,
                   "生成 AGLink 期间工程或隔离副本摘要已变化，请重新扫描。")
        with _local(cache).open("rb") as stream:
            _check(stream.read(len(_AGLINK)) == _AGLINK and stream.read(1), "AGLink 缓存格式无效")
        with cache.open("rb") as source, output.open("xb") as destination:
            shutil.copyfileobj(source, destination)
        _check(_sha(output) == _sha(cache), "AGLink 暂存摘要不一致")
        if job is not None:
            tree = _local(Path(str(cache) + ".tree")).read_bytes()
            _check(sha256(tree).hexdigest() == report["tree_sha256"] and _sha(output) == report["cache_sha256"],
                   "原生树与 AGLink 输出指纹不符")
            job.update(report=report, tree=tree)
        if use_alias:
            _remember(_AP20_ALIASES, alias_key, True, 16)
        return mode


def _tree_payload(cache, digest, vendor, work, probe_root):
    work.mkdir()
    for name, expected in _G2.items():
        shutil.copyfile(_local(vendor / name), work / name)
        _check(_sha(work / name) == expected, f"不受支持的 S7Plus G2 组件 {name}")
    data = _local(cache).read_bytes()
    _check(data.startswith(_AGLINK) and sha256(data).hexdigest() == digest, "首次导入的 AGLink 缓存已改变")
    source, result = work / "source.aglink", work / "inner.bin"
    source.write_bytes(data)
    probe, pin = _probe(probe_root or work / "probes", tree=True)
    _check(_sha(_local(probe)) == pin, "S7Plus 符号树探针文件已变化")
    log = _process([probe, work, source, result, "0"], work)
    (work / "tree.log").write_text(log, encoding="utf-8")
    _check(_sha(_local(source)) == digest == _sha(_local(cache)), "解析期间 AGLink 符号缓存已变化")
    return data, _local(result).read_bytes()


def _decode_tree(s7, payload, cpu):
    inner = s7.TlvContainer.parse(payload)
    s7.check_tlv_ids(inner, (1, 2, 3, 4, 5, 6, 7))
    tree = s7.SymbolTree.parse(inner.get(3).payload)
    _check(cpu and [m.type_name for m in tree.by_name()[tree.root].members] == [cpu]
           and tree.encode() == inner.get(3).payload,
           "AGLink 符号树为空、CPU 不匹配或导入回环不符")
    return tree


def native_tree(cache, digest, vendor, work, cpu, *, probe_root=None):
    """Decode a new device's first project with the same isolated G2 probe as the planner."""
    import mcs_device_s7plus as s7

    data, payload = _tree_payload(cache, digest, vendor, work, probe_root)
    return data, _decode_tree(s7, payload, cpu)


_CODEC_LOCK = Lock()
_codec_interpreter = None
_codec_root = None


@atexit.register
def close_codec():
    """Close after pending requests finish. A later request can start a new codec."""
    global _codec_interpreter, _codec_root
    with _CODEC_LOCK:
        if _codec_interpreter is not None:
            _codec_interpreter.close()
            _codec_interpreter = None
            _codec_root = None


def _decode_mapping(manifest_bytes, payload, paths):
    """Runs inside the codec interpreter. No handles or module state cross the boundary."""
    import json
    import mcs_device_s7plus as codec
    from engine.adapters.hmi.mcgs_stu_bridge import _match_catalog, _native_paths
    from engine.adapters.hmi.s7_cache import _decode_tree

    manifest = json.loads(manifest_bytes)
    if payload is None:
        result = _match_catalog(codec, json.loads(paths), manifest)
    else:
        tree = _decode_tree(codec, payload, manifest["plc"]["name"])
        result = {symbol: path for path, symbol in _native_paths(codec, tree, manifest).items()}
    return json.dumps(result, ensure_ascii=False).encode("utf-8")


def _get_codec():
    """Caller holds _CODEC_LOCK for the entire lifetime of the call."""
    global _codec_interpreter, _codec_root
    root = _skill_root() / "scripts/native"
    if _codec_interpreter is None or _codec_root != root:
        interpreter = interpreters.create()
        try:
            interpreter.prepare_main(engine_dir=str(Path(__file__).resolve().parents[3]), native_dir=str(root))
            interpreter.exec(
                "import sys\n"
                "sys.dont_write_bytecode = True\n"
                "sys.path[:0] = [engine_dir, native_dir]\n"
                "import mcs_device_s7plus\n"
            )
        except BaseException:
            interpreter.close()
            raise
        if _codec_interpreter is not None:
            _codec_interpreter.close()
        _codec_interpreter, _codec_root = interpreter, root
    return _codec_interpreter


def _read_detached_driver(project, native, inventory):
    import sys
    import json
    from pathlib import Path
    from engine.adapters.hmi.driver_registry import _decode_copy

    previous = sys.path[:]
    try:
        return json.dumps(_decode_copy(Path(project), Path(native), inventory=inventory),
                          ensure_ascii=False).encode("utf-8")
    finally:
        sys.path[:] = previous


def decode_driver_copy(project, native, *, inventory=False):
    if interpreters is None or Path(native) != _skill_root() / "scripts/native":
        return None
    with _CODEC_LOCK:
        try:
            return json.loads(_get_codec().call(_read_detached_driver, str(project), str(native), inventory))
        except interpreters.ExecutionFailed as exc:
            raise ValueError("工程设备归档解码失败，" + str(exc).splitlines()[0]) from exc


def _mapping(manifest, *, payload=None, paths=None):
    """Reuse the stock pure Python codec in a private module namespace.

    The vendor probe remains a separate x86 process. Only the immutable
    payload and JSON bytes are passed into the codec, never executable text
    from a project or an IPC caller.
    """
    with _CODEC_LOCK:
        _get_codec()
        try:
            return json.loads(_codec_interpreter.call(_decode_mapping, _encoded(manifest), payload,
                                                       None if paths is None else _encoded(paths)))
        except interpreters.ExecutionFailed as exc:
            raise ValueError("S7Plus 原生通道映射失败，" + str(exc).splitlines()[0]) from exc


def match_catalog(binding, paths, manifest):
    """Resolve every path anew, including renamed, missing and ambiguous PLC symbols."""
    if interpreters is None or binding.hmi_platform != "mcgs_stu":
        return None
    return _mapping(manifest, paths=paths)


def snapshot_key(project):
    # The bridge reserves snapshot_files_sha256 for its AP20/21 receipt
    # format. Older projects use a standalone AGLink cache pinned by SHA;
    # the engine keeps and rechecks all three real filenames and digests.
    return ("snapshot_files_sha256" if project.suffix.casefold() in (".ap20", ".ap21")
            else "tia_snapshot_files_sha256")


def _attest(current, fingerprints, cache, mode):
    _, rules = _skill()
    with _local(cache).open("rb") as stream:
        _check(stream.read(len(_AGLINK)) == _AGLINK and stream.read(1), "AGLink 缓存格式无效")
    project = Path(current["project"]["path"]).resolve(strict=True)
    _check(fingerprints.keys() == {project.name, *_COMPONENTS}, "S7Plus 工程快照文件不完整")
    provenance = dict(current["provenance"], scan_manifest_sha256=current["manifest_sha256"],
                      aglink_cache_sha256=_sha(cache), aglink_dll_sha256=_G2["AGLink40.dll"], aglink_mode=mode)
    provenance[snapshot_key(project)] = fingerprints
    result = dict(current, provenance=provenance)
    result.pop("manifest_sha256")
    return rules.normalize_manifest(result, tia_plc=current["plc"]["name"])


def _online_paths(platform, manifest, cache):
    """Use an isolated G2 decoder, without attaching to a running editor."""
    if interpreters is not None:
        digest = manifest["provenance"]["aglink_cache_sha256"]
        with tempfile.TemporaryDirectory(prefix="s7-map-") as temp:
            _, payload = _tree_payload(cache, digest, _vendor(platform), Path(temp) / "tree",
                                       cache.parent.parent / "probes")
            return _mapping(manifest, payload=payload)
    from .mcgs_stu_bridge import _worker
    with tempfile.TemporaryDirectory(prefix="s7-map-") as temp:
        work = Path(temp)
        _skill()[1].write_manifest(work / "source.json", manifest)
        return _worker(work, dict(cache_paths=str(cache), platform=platform,
                                  probe_root=str(cache.parent.parent / "probes")))


def _check_paths(paths, manifest):
    symbols = {tag["plc_tag"] for tag in manifest["tags"]}
    _check(isinstance(paths, dict) and (paths or not symbols) and paths.keys() <= symbols
           and all(isinstance(v, str) and v.strip() and "\0" not in v for v in paths.values())
           and len(set(paths.values())) == len(paths),
           "AGLink 原生路径缺失、重复或与扫描清单不符")


def _cached_paths(platform, manifest, cache, *, reuse_only=False, tree=None):
    """Bind a detached mapping to one exact manifest, AGLink image and family."""
    digest = manifest["provenance"]["aglink_cache_sha256"]
    _check(_sha(_local(cache)) == digest, "原生路径所用 AGLink 缓存指纹已变化")
    key = dict(manifest_sha256=manifest["manifest_sha256"], aglink_cache_sha256=digest,
               hmi_platform=platform)
    folder = _local(cache.parent / sha256(_encoded(key)).hexdigest(), folder=True)
    target = folder / "native_paths.json"
    if not folder.exists():
        _check(not reuse_only, "S7Plus 原生路径缓存已缺失，请重新扫描")
        paths = (_mapping(manifest, payload=tree) if tree is not None and interpreters is not None
                 else _online_paths(platform, manifest, cache))
        _check(_sha(_local(cache)) == digest, "生成原生路径时 AGLink 指纹已变化，请重新扫描")
        _check_paths(paths, manifest)
        payload = dict(key, paths=paths)
        receipt = dict(payload, sha256=sha256(_encoded(payload)).hexdigest())
        with tempfile.TemporaryDirectory(dir=cache.parent, prefix="paths-") as temp:
            staging = Path(temp)
            (staging / target.name).write_bytes(_encoded(receipt))
            try:
                staging.rename(folder)
            except FileExistsError:
                pass  # Another engine finished the same key. Verify its bytes.
    try:
        receipt = json.loads(_local(target).read_text(encoding="utf-8"))
    except (ValueError, FileNotFoundError) as exc:
        raise ValueError("S7Plus 原生路径缓存损坏，拒绝使用，请核对引擎缓存") from exc
    stored_hash = receipt.pop("sha256", None) if isinstance(receipt, dict) else None
    _check(stored_hash == sha256(_encoded(receipt)).hexdigest()
           and all(receipt.get(k) == v for k, v in key.items()),
           "S7Plus 原生路径缓存摘要不符，拒绝使用")
    paths = receipt.get("paths")
    _check_paths(paths, manifest)
    return paths, target


@dataclass(frozen=True)
class _Prefetch:
    project: Path
    platform: str
    fingerprints: dict
    cache: bytes
    tree: bytes
    mode: str
    timings_ms: dict


def prefetch_s7(binding, work_root, fingerprints):
    """Branch B builds only from the saved three-file revision, never the XML export."""
    if (binding.plc_platform != "tia_portal" or binding.hmi_driver not in ("auto", "siemens_s7plus")
            or any(binding.hmi_options.get(k) for k in ("tia_tags_manifest", "cache_receipt", "aglink_cache"))):
        return None
    start = perf_counter()
    project = _local(Path(binding.plc_project_path)).resolve(strict=True)
    root = _local(Path(work_root) / "s7plus", folder=True)
    _check(not root.is_relative_to(project.parent), "S7Plus 私有缓存不能位于工程目录")
    key = (root, project, binding.hmi_platform, tuple(sorted(fingerprints.items())), tuple(_G2.items()))
    with _MEMORY_LOCK:
        previous = _SNAPSHOTS.get(key)
    if previous is not None:
        _check(_fingerprints(project) == fingerprints, "复用原生符号树前博图工程已变化，请重新扫描")
        return replace(previous, fingerprints=dict(fingerprints), timings_ms=dict(
            g2_symbols_ms=0, g2_tree_ms=0, g2_total_ms=round((perf_counter() - start)*1000, 2)))
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix="prefetch-") as temp:
        output = Path(temp) / "symbols.aglink"
        job = {}
        mode = _generate(project, fingerprints, binding.hmi_platform, output, probe_root=root / "probes", job=job)
        report = job["report"]
        data = _local(output).read_bytes()
        _check(sha256(data).hexdigest() == report["cache_sha256"], "预取 AGLink 缓存指纹已变化")
    timings = dict(g2_symbols_ms=round(report["symbols_ms"], 2), g2_tree_ms=round(report["tree_ms"], 2),
                   g2_total_ms=round((perf_counter() - start)*1000, 2))
    result = _Prefetch(project, binding.hmi_platform, dict(fingerprints), data, job["tree"], mode, timings)
    if len(data) + len(job["tree"]) <= 16 * 1024 * 1024:
        _remember(_SNAPSHOTS, key, replace(result, fingerprints=dict(fingerprints)), 2)
    return result


def prepare_s7(binding: BindingConfig, raw_root, work_root, *, reuse_only=False, prefetched=None) -> BindingConfig:
    """Pin one exact saved TIA scan for either Stu or Pro. Preserve detached evidence."""
    if binding.plc_platform != "tia_portal" or binding.hmi_driver not in ("auto", "siemens_s7plus"):
        return binding
    opts = dict(binding.hmi_options)
    if opts.get("tia_tags_manifest") and (opts.get("cache_receipt") or opts.get("aglink_cache")):
        return binding
    _check(not any(opts.get(k) for k in ("tia_tags_manifest", "cache_receipt", "aglink_cache")),
           "S7Plus 手工证据不完整，请清空后自动生成或提供同源清单与缓存")
    project = _local(Path(binding.plc_project_path)).resolve(strict=True)
    _check(project.suffix.lower() in TIA_VERSIONS, "S7Plus 自动缓存需要 V14 SP1 至 V21 博图工程")
    raw = _local(Path(raw_root), folder=True)
    _local(raw / "collector_receipt.json")
    current = _manifest(binding, raw)
    origin = current["project"]
    check_tia_version(project, origin, require_major=True)
    _check(Path(origin["path"]).absolute() == project and origin.get("saved_last_modified_utc"),
           "TIA 清单与绑定工程、版本或保存时间不符，请重新扫描")
    fingerprints = (_fingerprints(project) if reuse_only else
                    _scan_fingerprints(project, current["manifest_sha256"]))
    if prefetched is not None:
        _check(not reuse_only and prefetched.project == project and prefetched.platform == binding.hmi_platform
               and prefetched.fingerprints == fingerprints, "预取与导出期间博图工程已变化，请重新扫描")
    key = sha256(json.dumps([str(project), current["manifest_sha256"], fingerprints, _G2],
                            sort_keys=True).encode()).hexdigest()
    root = _local(Path(work_root) / "s7plus", folder=True)
    _check(not root.is_relative_to(project.parent) and not root.is_relative_to(raw),
           "S7Plus 私有缓存必须位于工程和导出目录之外")
    directory = _local(root / key, folder=True)
    manifest, cache = directory / "tia_tags_manifest.json", directory / "symbols.aglink"
    _, rules = _skill()
    tree = None
    with _LOCK:
        if not directory.exists():
            _check(not reuse_only, "S7Plus 缓存缺失或工程与采集指纹已变化，请重新扫描")
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=root, prefix="building-") as folder:
                staging = Path(folder)
                output = staging / cache.name
                if prefetched is None:
                    mode = _generate(project, fingerprints, binding.hmi_platform, output, probe_root=root / "probes")
                else:
                    mode, tree = prefetched.mode, prefetched.tree
                    with output.open("xb") as dst:
                        dst.write(prefetched.cache)
                    _check(_sha(output) == sha256(prefetched.cache).hexdigest(), "预取 AGLink 暂存摘要不一致")
                data = _attest(current, fingerprints, output, mode)
                rules.write_manifest(staging / manifest.name, data)
                _check(_fingerprints(project) == fingerprints, "生成 AGLink 期间博图工程已变化，请重新扫描")
                staging.rename(directory)
        else:
            data = rules.load_manifest(_local(manifest), tia_plc=current["plc"]["name"])
            expected = _attest(current, fingerprints, cache, data["provenance"].get("aglink_mode"))
            _check(data["manifest_sha256"] == expected["manifest_sha256"],
                   "本地 AGLink 缓存或清单与采集指纹不符，禁止写入")
        paths, path_file = _cached_paths(binding.hmi_platform, data, cache, reuse_only=reuse_only, tree=tree)
    opts.update(tia_tags_manifest=str(manifest), aglink_cache=str(cache),
                native_paths=paths, native_paths_file=str(path_file))
    return replace(binding, plc_cpu=current["plc"]["name"], hmi_options=opts)
