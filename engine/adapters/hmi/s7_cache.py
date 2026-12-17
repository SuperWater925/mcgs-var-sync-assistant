"""Detached S7Plus cache for a verified, saved TIA export.

Only the project marker and present storage components are staged. The
vendor helper never sees the live project directory. Generated options
are runtime evidence, not changes to the user's persistent binding.
"""
from __future__ import annotations

import atexit
from collections import OrderedDict
from dataclasses import dataclass, replace
from time import perf_counter
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import re
import subprocess
import logging
import tempfile
import zipfile
from threading import Lock

try:
    from concurrent import interpreters
except ImportError:  # Python 3.11-3.13 keep the isolated subprocess path.
    interpreters = None

from engine.bridge_paths import driver_directory
from engine.adapters.plc.simaticml import _skill
from engine.adapters.plc.tia_portal import TIA_VERSIONS, check_tia_version, tia_version_key
from engine.ir.models import BindingConfig
from .g2_daemon import G2Daemon, g2_timeout
from .mcgs_stu_bridge import _check, _manifest, _sha, _skill_root


_COMPONENTS = ("System/PEData.plf", "System/PEData.idx")
_AGLINK = b"AGLINK\0\0"
_ROLE_SOURCES = ("StuS7PlusRoleBinding.cs", "StuS7PlusCompanion.cs")
_LOCK = Lock()
_MEMORY_LOCK = Lock()
_PROJECT_DIGESTS = OrderedDict()
_MANIFESTS = OrderedDict()
_AP20_ALIASES = OrderedDict()
_SNAPSHOTS = OrderedDict()


def _local(path: Path, *, folder=False) -> Path:
    """Follow filesystem aliases, then validate the resolved object type."""
    path = Path(path).expanduser().resolve(strict=not folder)
    _check(":" not in str(path)[len(path.drive):], "S7Plus 不支持备用数据流")
    _check((not path.exists() or path.is_dir()) if folder else path.is_file(), f"S7Plus 路径类型不符 {path}")
    return path


def _private(root, name, *, folder=False):
    path = _local(root / name, folder=folder)
    _check(path.is_relative_to(root) and path != root, "S7Plus 缓存路径超出工作目录")
    return path


def _registry_roots(product, editor):
    if os.name != "nt":
        return
    import winreg
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            base = r"SOFTWARE\Microsoft\Windows\CurrentVersion"
            try:
                with winreg.OpenKey(hive, base + "\\App Paths\\" + editor, 0, winreg.KEY_READ | view) as key:
                    path = winreg.QueryValueEx(key, "")[0]
                    yield Path(os.path.expandvars(path.strip('"'))).parent
            except OSError:
                pass
            try:
                with winreg.OpenKey(hive, base + r"\Uninstall", 0, winreg.KEY_READ | view) as root:
                    for i in range(winreg.QueryInfoKey(root)[0]):
                        try:
                            with winreg.OpenKey(root, winreg.EnumKey(root, i)) as key:
                                name = str(winreg.QueryValueEx(key, "DisplayName")[0]).replace(" ", "").casefold()
                                if product.casefold() not in name:
                                    continue
                                value = winreg.QueryValueEx(key, "InstallLocation")[0]
                                if value:
                                    yield Path(os.path.expandvars(value.strip('"')))
                        except OSError:
                            continue
            except OSError:
                pass


def _editor_roots(editor):
    """Use process image paths only. No editor attachment or project reads."""
    if os.name != "nt":
        return
    from engine.core.orchestrator import _editor_processes
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    api.OpenProcess.restype = wintypes.HANDLE
    api.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                              ctypes.POINTER(wintypes.DWORD))
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    try:
        processes = _editor_processes(editor)
    except (OSError, RuntimeError, ValueError):
        return
    for pid in processes:
        handle = api.OpenProcess(0x1000, False, pid)
        if not handle:
            continue
        try:
            path = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(path))
            if api.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
                exe = Path(path.value)
                if exe.name.casefold() == editor.casefold():
                    yield exe.parent
        finally:
            api.CloseHandle(handle)


def _install_roots(product, editor):
    yield from _registry_roots(product, editor)
    yield from _editor_roots(editor)
    if os.name != "nt":
        return
    import ctypes
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
    drives = api.GetLogicalDrives()
    for i in range(26):
        drive = f"{chr(65+i)}:\\"
        if drives & (1 << i) and api.GetDriveTypeW(drive) == 3:
            for base in ("", "Program Files", "Program Files (x86)"):
                yield Path(drive) / base / product


def _driver_roots(platform):
    if path := os.environ.get("MCGS_S7PLUS_DRIVER_DIR"):
        yield Path(path)
        return
    for family in dict.fromkeys((platform, "mcgs_stu", "mcgs_pro")):
        default = driver_directory(family)
        yield default
        product, editor = ("McgsPro", "McgsSetPro.exe") if family == "mcgs_pro" else ("McgsStu", "McgsSetStu.exe")
        for base in _install_roots(product, editor):
            if not base.is_absolute():
                continue
            yield base / "Drivers"
            yield base / "Program" / "Drivers"


def _driver_files(directory):
    files = [p for p in directory.iterdir() if p.is_file() and p.suffix.casefold() in (".dll", ".ui")]
    uis = [p for p in files if p.suffix.casefold() == ".ui"]
    matches = [p for p in uis if "s7plus" in re.sub(r"[\W_]", "", p.stem.casefold().replace("+", "plus"))]
    choices = matches or uis
    if len(choices) != 1 or not any(p.name.casefold() == "aglink40.dll" for p in files):
        raise ValueError(f"S7Plus 驱动组件缺失或不唯一 {directory}")
    return [choices[0], *sorted(p for p in files if p.suffix.casefold() == ".dll")]


def _driver_hashes(vendor):
    return {p.name: _sha(_local(p)) for p in _driver_files(vendor)}


def _driver_identity(platform):
    folder = _vendor(platform)
    return folder, _driver_hashes(folder)


def _vendor(platform):
    """Discover by driver layout, leaving ABI confirmation to the x86 worker."""
    seen = set()
    for location in _driver_roots(platform):
        pending = [location]
        while pending:
            try:
                root = pending.pop().resolve(strict=True)
                if root in seen or not root.is_dir():
                    continue
                seen.add(root)
                if (root / "AGLink40.dll").is_file():
                    try:
                        _driver_files(root)
                        return root
                    except ValueError:
                        continue
                pending.extend(sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: [
                    (0, int(token)) if token.isdigit() else (1, token)
                    for token in re.split(r"(\d+)", p.name.casefold())]))
            except (OSError, RuntimeError):
                continue
    raise ValueError("未找到可用的 S7Plus 驱动，可通过 MCGS_S7PLUS_DRIVER_DIR 指定驱动目录。")


def _snapshot_names(project):
    if project.suffix.casefold().startswith(".zap"):
        return (project.name,)
    system = project.parent / "System"
    components = sorted("System/" + p.name for p in system.glob("PEData*")
                        if p.is_file() and p.suffix.casefold() in (".idx", ".plf"))
    return (project.name, *components)


def _archive_members(package):
    files = [(PurePosixPath(item.filename.replace("\\", "/")), item)
             for item in package.infolist() if not item.is_dir()]
    projects = [(path, item) for path, item in files if path.suffix in TIA_VERSIONS
                and not path.suffix.casefold().startswith(".zap")]
    _check(len(projects) == 1, "归档内未找到唯一的博图工程，请选择已还原的工程。")
    marker, metadata = projects[0]
    selected = [(marker.name, metadata)]
    for path, item in files:
        if (path.parent.parent == marker.parent and path.parent.name.casefold() == "system"
                and re.fullmatch(r"PEData[^/:]*\.(?:idx|plf)", path.name, re.I)):
            selected.append(("System/" + path.name, item))
    _check(len({name.casefold() for name, _ in selected}) == len(selected), "归档内的博图快照文件重名")
    return selected


def _archive_fingerprints(archive):
    hashes = {}
    with zipfile.ZipFile(archive) as package:
        for name, item in _archive_members(package):
            with package.open(item) as stream:
                hashes[name] = file_digest(stream, "sha256").hexdigest()
    return hashes


def _archive_project(archive, tracked):
    """Stage only the one project marker and sibling storage files from a ZIP-based ZAP."""
    with zipfile.ZipFile(archive) as package:
        selected = _archive_members(package)
        marker = selected[0][0]
        staged = archive.with_suffix(Path(marker).suffix.casefold())
        # No member's path or link target controls the extraction directory.
        for name, item in selected:
            target = staged if name == marker else archive.parent / name
            with package.open(item) as source, target.open("xb") as out:
                shutil.copyfileobj(source, out)
            tracked[target] = _sha(target)
    return staged


def _fingerprints(project):
    return {key: _sha(_local(project.parent / key)) for key in _snapshot_names(project)}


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
    """Only a read-only scan may reuse digests. Apply rehashes every input."""
    names = _snapshot_names(project)
    files = [_local(project.parent / key) for key in names]
    before = tuple(map(_change_stamp, files))
    if None in before:
        return _fingerprints(project)
    key = (project, revision, names, before)
    with _MEMORY_LOCK:
        found = _PROJECT_DIGESTS.get(key)
    if found is not None:
        return dict(found)
    result = _fingerprints(project)
    _check(names == _snapshot_names(project) and before == tuple(map(_change_stamp, files)), "计算指纹期间博图工程已变化，请重新扫描")
    _remember(_PROJECT_DIGESTS, key, dict(result), 16)
    return result


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _manifest_key(raw, capture, collections):
    # Follow the skill's input set, including its distinction between missing
    # and empty folders. Only walk the private SimaticML export, never TIA.
    files = {}
    for collection in collections:
        folder = raw / collection
        files[collection + "/"] = folder.is_dir()
    for relative, path in _skill()[0].xml_inputs(raw):
        files[relative] = _sha(_local(path))
    for name in ("tag_attributes.json", "technology/typed_inventory.json"):
        if os.path.lexists(raw / name):
            files[name] = _sha(_local(raw / name))
    for rel, entry in capture["cache_index"].items():
        rel = rel.replace("\\", "/")
        if rel.casefold().endswith(".xml"):
            _check(files.get(rel) == entry["sha256"].lower(), "采集回执与 XML 指纹不一致，请重新扫描")
    semantic = {k: capture.get(k) for k in ("cpu_name", "device_name", "plc_name", "qualified_name",
                                            "access_mode", "project", "capture", "cache_index")}
    return str(raw), sha256(_encoded([semantic, files])).digest()


def scan_manifest(raw, capture, *, allow_unsaved=False):
    """Memoize the normalized skill manifest without trusting stale receipts."""
    from engine.adapters.plc.tia_portal import _check_cpu, _validate

    _validate(capture, "export", allow_unsaved=allow_unsaved)
    _check_cpu(capture, None)
    model, rules = _skill()
    preview = rules.collector_preview(capture)
    _check(not preview or allow_unsaved, "TIA 采集仅供预览或目录不完整，禁止生成正式清单")
    raw = _local(Path(raw), folder=True)
    key = _manifest_key(raw, capture, model.COLLECTIONS)
    with _MEMORY_LOCK:
        encoded = None if preview else _MANIFESTS.get(key)
    if encoded is not None:
        return json.loads(encoded)
    cpu = capture["cpu_name"]
    identity = {k: capture[k] for k in ("device_name", "plc_name", "qualified_name") if capture.get(k)}
    project = dict(capture["project"], app_name=cpu, cpu_name=cpu, **identity)
    if "device_name" not in capture:
        project.setdefault("device_name", cpu)
    status = dict(capture["capture"], access_mode=capture.get("access_mode"), preview_only=preview)
    if rules.catalog_incomplete(capture, collector=True):
        status["complete"] = False
    data = model.build_manifest(raw, project=project, capture=status, index=capture["cache_index"])
    data["plc"] = dict(name=cpu, **identity)
    result = rules.normalize_manifest(data, tia_plc=cpu)
    _check(key == _manifest_key(raw, capture, model.COLLECTIONS), "解析期间 TIA 导出已变化，请重新扫描")
    encoded = _encoded(result)
    if not preview:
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
                                timeout=g2_timeout(),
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
        if "noninteractive_desktop_unavailable" in result.stderr:
            raise RuntimeError("无法创建独立的 Windows 桌面，已停止符号生成。请检查当前会话权限。")
        if "companion_" in result.stderr:
            raise RuntimeError("AGLink 原厂驱动初始化未通过，请检查 G2 驱动版本与授权。")
        if "project_load_" in result.stderr or "empty_symbols" in result.stderr:
            raise RuntimeError("AGLink 无法读取博图符号，请先按 Ctrl+B 编译、Ctrl+S 保存后重新扫描。")
        from engine.core.errors import subprocess_error
        raise RuntimeError(subprocess_error(result, stage="S7Plus 符号缓存生成"))
    return result.stdout


def _build_probe(work, sources, pins, name):
    csc = _local(Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework/v4.0.30319/csc.exe")
    for file, content in sources.items():
        (work / file).write_bytes(content)
    (work / "G2Pins.cs").write_bytes(pins)
    _process([csc, "/nologo", "/noconfig", "/reference:System.dll", "/reference:System.Core.dll",
              "/reference:System.Web.Extensions.dll", "/utf8output", "/codepage:65001", "/platform:x86",
              "/optimize+", "/target:exe", f"/out:{name}.exe", *sources, "G2Pins.cs"], work, compile_only=True)


def _probe(root, *, tree=False, components=None):
    bridge = _skill_root()
    path = bridge / "scripts/native/s7plus_probes/NativeTreeProbe.cs" if tree else _PROBE_SOURCE
    files = [path, *(bridge / "assets/stu-native/src" / name for name in _ROLE_SOURCES)]
    sources = {p.name: _local(p).read_bytes() for p in files}
    pins = ("using System.Collections.Generic;\ninternal static class G2Pins {\n"
            "internal static readonly Dictionary<string,string> Files = new Dictionary<string,string>(System.StringComparer.OrdinalIgnoreCase) {\n"
            + "".join("{%s,%s},\n" % (json.dumps(file), json.dumps(digest))
                      for file, digest in sorted((components or {}).items())) + "};}\n").encode()
    key = sha256(_encoded({n: sha256(src).hexdigest() for n, src in sources.items()}) + b"\0x86\0" + pins).hexdigest()
    root = _local(Path(root), folder=True)
    root.mkdir(parents=True, exist_ok=True)
    directory = _private(root, key, folder=True)
    exe = directory / (path.stem + ".exe")
    with _BUILD_LOCK:
        if not directory.exists():
            with tempfile.TemporaryDirectory(dir=root, prefix="build-") as temp:
                work = Path(temp)
                _build_probe(work, sources, pins, path.stem)
                digest = _sha(_local(work / exe.name))
                (work / "build.json").write_text(json.dumps(dict(key=key, sha256=digest)), encoding="utf-8")
                try:
                    work.rename(directory)
                except FileExistsError:
                    pass  # Another engine process published the identical build key.
        receipt = json.loads(_private(directory, "build.json").read_bytes())
        _check(receipt.get("key") == key and receipt.get("sha256") == _sha(_private(directory, exe.name)),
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
    for warning in report.get("warnings", ()):
        logging.warning("G2: %s", warning)
    return report


_G2_WORKER = G2Daemon()


@atexit.register
def close_g2():
    _G2_WORKER.close()
    with _MEMORY_LOCK:
        _SNAPSHOTS.clear()


def warm_g2(work_root):
    """Start the detached worker with the preferred or alternate installed family."""
    vendor = _vendor("mcgs_stu")
    exe, digest = _probe(Path(work_root) / "s7plus/probes", components=_driver_hashes(vendor))
    _G2_WORKER.request(exe, digest, vendor)
    _skill()
    if interpreters is not None:
        with _CODEC_LOCK:
            _get_codec().exec("import engine.adapters.hmi.s7_cache, engine.adapters.hmi.driver_registry")
    return _G2_WORKER.pid


def _outside_source(project, folder):
    # A ZAP is a single file. Its containing folder can be a shared download
    # or temporary directory which also holds independent cache subfolders.
    return project.suffix.casefold().startswith(".zap") or not folder.is_relative_to(project.parent)


def _generate(project, fingerprints, platform, output, *, probe_root=None, job=None, driver=None):
    """Use only the approved companion. Never call the uninitialized AGL loader."""
    project = _local(Path(project))
    output = Path(output)
    _check(not os.path.lexists(output), "S7Plus 缓存输出文件已存在。")
    output = output.resolve()
    parent = _local(output.parent, folder=True)
    probe_root = _local(Path(probe_root or parent / "probes"), folder=True)
    suffix = project.suffix.lower()
    _check(suffix in TIA_VERSIONS and output.suffix == ".aglink" and not os.path.lexists(output)
           and _outside_source(project, parent) and _outside_source(project, probe_root),
           "S7Plus 需要独立的符号缓存目录和有效的博图工程。")
    _check(fingerprints == _fingerprints(project), "生成符号缓存前博图工程已变化，请重新扫描。")
    vendor, components = driver or _driver_identity(platform)
    exe, digest = _probe(probe_root, components=components)

    def invoke(source):
        if job is None:
            report = _invoke(exe, digest, vendor, source, cache, work)
        else:
            report = _G2_WORKER.request(exe, digest, vendor, staged=source, output=cache)
        code = report.get("returncode", 0)
        _check("error" not in report and type(code) is int and code == 0, "AGLink 符号生成失败。")
        return report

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
        if suffix.startswith(".zap") and zipfile.is_zipfile(staged):
            staged = _archive_project(staged, tracked)
            suffix = staged.suffix
        cache = work / "symbols.aglink"
        mode = "direct_" + suffix[1:]
        # Bind the preference to all input bytes, including ZAP and extracted components.
        supports_alias = int(re.search(r"[0-9]+", suffix).group()) >= 21
        snapshot = tuple(sorted((p.relative_to(folder).as_posix(), h) for p, h in tracked.items()))
        alias_key = project, snapshot, vendor, digest, tuple(sorted(components.items()))

        def staged_unchanged():
            return (all(folder / key in tracked for key in _snapshot_names(staged))
                    and all(_sha(_local(path)) == expected for path, expected in tracked.items()))

        with _MEMORY_LOCK:
            use_alias = supports_alias and alias_key in _AP20_ALIASES
        try:
            if not use_alias:
                report = invoke(staged)
                use_alias = (supports_alias and report.get("load") == "0xFFFA0075"
                             and report.get("root_nonnull") is False
                             and report.get("output_exists", False) is False
                             and not any(key in report for key in ("children", "save", "free",
                                                                   "cache_sha256", "tree_sha256"))
                             and not os.path.lexists(cache) and not os.path.lexists(str(cache) + ".tree"))
            if use_alias:
                alias = staged.with_suffix(".ap20")
                _check(not os.path.lexists(alias), "隔离 AP20 别名已存在，拒绝覆盖")
                with _local(staged).open("rb") as source, alias.open("xb") as destination:
                    shutil.copyfileobj(source, destination)
                tracked[alias] = tracked[staged]
                _check(staged_unchanged(), "隔离 AP20 别名与工程快照不符")
                report = invoke(alias)
                mode = "alias_ap20"
            _check(report.get("load") == "0x00000000" and report.get("root_nonnull") is True
                   and type(report.get("children")) is int and 0 < report["children"] <= 0xFFFFFFFF
                   and all(type(report.get(k)) is int and report[k] == 0 for k in ("save", "free")),
                   "AGLink 加载、保存或释放符号的原厂回执校验失败。")
        finally:
            _check(staged_unchanged() and _fingerprints(project) == fingerprints,
                   "生成 AGLink 期间工程或隔离副本摘要已变化，请重新扫描。")
        with _local(cache).open("rb") as stream:
            _check(stream.read(len(_AGLINK)) == _AGLINK and stream.read(1), "AGLink 缓存格式无效")
        cache_hash = _sha(cache)
        if job is not None:
            tree = _local(Path(str(cache) + ".tree")).read_bytes()
            _check(sha256(tree).hexdigest() == report.get("tree_sha256") and cache_hash == report.get("cache_sha256"),
                   "原生树与 AGLink 输出指纹不符")
        with cache.open("rb") as source, output.open("xb") as destination:
            shutil.copyfileobj(source, destination)
        _check(_sha(output) == cache_hash, "AGLink 暂存摘要不一致")
        if job is not None:
            job.update(report=report, tree=tree)
        if use_alias:
            _remember(_AP20_ALIASES, alias_key, True, 16)
        return mode


def _tree_payload(cache, digest, vendor, work, probe_root):
    work.mkdir()
    for name, expected in _driver_hashes(vendor).items():
        shutil.copyfile(_local(vendor / name), work / name)
        _check(_sha(work / name) == expected == _sha(vendor / name), f"S7Plus 驱动组件复制期间发生变化 {name}")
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
    # Unknown entries are owned by the driver. Only the tree TLV is required.
    _check(sum(entry.entry_id == 3 for entry in inner.entries) == 1, "AGLink 符号树条目缺失或重复")
    original = inner.get(3).payload
    tree = s7.SymbolTree.parse(original)
    _check(tree.encode() == original, "AGLink 符号树导入回环不符")
    # Keep the complete round-trippable tree. The mapper filters to this
    # root later, whereas a first import also needs every sibling project.
    s7.select_root(tree, cpu)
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
        cpu = codec.manifest_cpu_selector(manifest["plc"])
        tree = _decode_tree(codec, payload, cpu)
        result = {symbol: path for path, symbol in _native_paths(codec, tree, manifest, cpu).items()}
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
    # Legacy AP snapshot evidence requires the PEData pair. A marker-only
    # input keeps its own fingerprints without inventing missing components.
    if project.suffix.casefold().startswith(".ap") and not all(
            (project.parent / name).is_file() for name in _COMPONENTS):
        return "tia_snapshot_files_sha256"
    return "snapshot_files_sha256"


def _attest(current, fingerprints, cache, mode, components=None):
    if components is None:
        _, components = _driver_identity("mcgs_stu")
    _, rules = _skill()
    with _local(cache).open("rb") as stream:
        _check(stream.read(len(_AGLINK)) == _AGLINK and stream.read(1), "AGLink 缓存格式无效")
    project = Path(current["project"]["path"]).resolve(strict=True)
    _check(fingerprints.keys() == set(_snapshot_names(project)), "S7Plus 工程快照文件不完整")
    provenance = dict(current["provenance"], scan_manifest_sha256=current["manifest_sha256"],
                      aglink_cache_sha256=_sha(cache), aglink_dll_sha256=next(
                          digest for name, digest in components.items() if name.casefold() == "aglink40.dll"),
                      driver_files_sha256=components, aglink_mode=mode)
    provenance[snapshot_key(project)] = fingerprints
    if project.suffix.casefold().startswith(".zap") and zipfile.is_zipfile(project):
        provenance["zap_project_files_sha256"] = _archive_fingerprints(project)
        _check(_sha(project) == fingerprints[project.name], "核对归档内容期间工程已变化，请重新扫描")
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
               hmi_platform=platform, cpu_key_version=2)
    folder = _private(cache.parent.resolve(), sha256(_encoded(key)).hexdigest(), folder=True)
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
        receipt = json.loads(_private(folder, target.name).read_text(encoding="utf-8"))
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
    components: dict


def prefetch_s7(binding, work_root, fingerprints):
    """Build from the actual saved project components, never the XML export."""
    if (binding.plc_platform != "tia_portal" or binding.hmi_driver not in ("auto", "siemens_s7plus")
            or any(binding.hmi_options.get(k) for k in ("tia_tags_manifest", "cache_receipt", "aglink_cache"))):
        return None
    start = perf_counter()
    project = _local(Path(binding.plc_project_path)).resolve(strict=True)
    root = _private(_local(Path(work_root), folder=True), "s7plus", folder=True)
    _check(_outside_source(project, root), "S7Plus 私有缓存不能位于工程目录")
    driver = _driver_identity(binding.hmi_platform)
    key = (root, project, binding.hmi_platform, tuple(sorted(fingerprints.items())), tuple(sorted(driver[1].items())))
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
        mode = _generate(project, fingerprints, binding.hmi_platform, output, probe_root=root / "probes", job=job, driver=driver)
        report = job["report"]
        data = _local(output).read_bytes()
        _check(sha256(data).hexdigest() == report["cache_sha256"], "预取 AGLink 缓存指纹已变化")
    timings = dict(g2_symbols_ms=round(report["symbols_ms"], 2), g2_tree_ms=round(report["tree_ms"], 2),
                   g2_total_ms=round((perf_counter() - start)*1000, 2))
    result = _Prefetch(project, binding.hmi_platform, dict(fingerprints), data, job["tree"], mode, timings, dict(driver[1]))
    if len(data) + len(job["tree"]) <= 16 * 1024 * 1024:
        _remember(_SNAPSHOTS, key, replace(result, fingerprints=dict(fingerprints)), 2)
    return result


def pin_capture_cpu(binding, raw_root):
    """Pin the controller even when explicit evidence bypasses cache generation."""
    from engine.adapters.plc.tia_portal import _check_cpu
    cpu = binding.plc_cpu
    if raw_root and (receipt := Path(raw_root) / "collector_receipt.json").is_file():
        cpu = _check_cpu(json.loads(receipt.read_bytes()), cpu)
    return binding if cpu == binding.plc_cpu else replace(binding, plc_cpu=cpu)


def prepare_s7(binding: BindingConfig, raw_root, work_root, *, reuse_only=False, prefetched=None) -> BindingConfig:
    """Pin one exact saved TIA scan for either Stu or Pro. Preserve detached evidence."""
    if binding.plc_platform != "tia_portal" or binding.hmi_driver not in ("auto", "siemens_s7plus"):
        return binding
    opts = dict(binding.hmi_options)
    if opts.get("tia_tags_manifest") and (opts.get("cache_receipt") or opts.get("aglink_cache")):
        if not raw_root:
            return binding
        from .stu_bindings import scoped_cpu
        binding = pin_capture_cpu(binding, raw_root)
        declared = _skill()[1].load_manifest(opts["tia_tags_manifest"], tia_plc=binding.plc_cpu)
        return replace(binding, plc_cpu=scoped_cpu(binding.plc_cpu, declared["plc"]))
    _check(not any(opts.get(k) for k in ("tia_tags_manifest", "cache_receipt", "aglink_cache")),
           "S7Plus 手工证据不完整，请清空后自动生成或提供同源清单与缓存")
    project = _local(Path(binding.plc_project_path)).resolve(strict=True)
    _check(tia_version_key(project.suffix), "S7Plus 自动缓存需要有效的博图工程或会话文件")
    raw = _local(Path(raw_root), folder=True)
    _local(raw / "collector_receipt.json")
    current = _manifest(binding, raw)
    from engine.adapters.plc.tia_portal import _check_cpu
    _skill()[1].require_writable_manifest(current)
    selector = _check_cpu(dict(current["plc"], cpu_name=current["plc"]["name"]), binding.plc_cpu)
    origin = current["project"]
    check_tia_version(project, origin, require_major=True)
    _check(_local(Path(origin["path"])) == project, "TIA 清单与绑定工程不符，请重新扫描")
    fingerprints = (_fingerprints(project) if reuse_only else
                    _scan_fingerprints(project, current["manifest_sha256"]))
    driver = _driver_identity(binding.hmi_platform)
    if prefetched is not None:
        _check(prefetched.components == driver[1], "预取后 S7Plus 驱动已变化，请重新扫描")
        _check(not reuse_only and prefetched.project == project and prefetched.platform == binding.hmi_platform
               and prefetched.fingerprints == fingerprints, "预取与导出期间博图工程已变化，请重新扫描")
    key = sha256(json.dumps([str(project), current["manifest_sha256"], fingerprints, driver[1]],
                            sort_keys=True).encode()).hexdigest()
    root = _private(_local(Path(work_root), folder=True), "s7plus", folder=True)
    _check(_outside_source(project, root) and not root.is_relative_to(raw),
           "S7Plus 私有缓存必须位于工程和导出目录之外")
    directory = _private(root, key, folder=True)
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
                    mode = _generate(project, fingerprints, binding.hmi_platform, output, probe_root=root / "probes", driver=driver)
                else:
                    mode, tree = prefetched.mode, prefetched.tree
                    with output.open("xb") as dst:
                        dst.write(prefetched.cache)
                    _check(_sha(output) == sha256(prefetched.cache).hexdigest(), "预取 AGLink 暂存摘要不一致")
                data = _attest(current, fingerprints, output, mode, driver[1])
                rules.write_manifest(staging / manifest.name, data)
                _check(_fingerprints(project) == fingerprints, "生成 AGLink 期间博图工程已变化，请重新扫描")
                staging.rename(directory)
        else:
            manifest = _private(directory, manifest.name)
            cache = _private(directory, cache.name)
            data = rules.load_manifest(manifest, tia_plc=current["plc"]["name"])
            expected = _attest(current, fingerprints, cache, data["provenance"].get("aglink_mode"), driver[1])
            _check(data["manifest_sha256"] == expected["manifest_sha256"],
                   "本地 AGLink 缓存或清单与采集指纹不符，禁止写入")
        paths, path_file = _cached_paths(binding.hmi_platform, data, cache, reuse_only=reuse_only, tree=tree)
    opts.update(tia_tags_manifest=str(manifest), aglink_cache=str(cache),
                native_paths=paths, native_paths_file=str(path_file))
    if "/" in (binding.plc_cpu or ""):
        selector = binding.plc_cpu
    return replace(binding, plc_cpu=selector, hmi_options=opts)
