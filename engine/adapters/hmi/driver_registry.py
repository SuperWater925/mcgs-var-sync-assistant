"""MCGS device catalogue and fail-closed PLC, platform and module checks (§6.3).

Device rows are one-based selectable leaves. A Jet WndDevice record may
contain multiple leaves, including devices under a TCP/IP or serial host.
Only the internal decoder retains the physical record key.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import file_digest
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile


_HMIS = ("mcgs_stu", "mcgs_pro")
_MODES = {"offline_mcs": "mcgs_stu", "online_stu": "mcgs_stu",
          "offline_mcp": "mcgs_pro", "online_pro": "mcgs_pro"}
_PREFERRED = {"tia_portal": "siemens_s7plus", "inovance_ifa": "inovance_freetag",
              "tabular_plc": "siemens_s7_tcp", "codesys_plcopen": "codesys_opcua"}
_NATIVE_MODULES = {"siemens_s7plus": "Siemens_S7plus_1200_1500_Tag.ui",
                   "inovance_freetag": "Inovance_EVOs_Ethernet_FreeTag.ui"}


@dataclass(frozen=True)
class DriverSpec:
    driver_id: str
    display_name: str
    ui_patterns: tuple[str, ...]
    addressing_mode: str
    supported_hmi_platforms: tuple[str, ...]
    compatible_plc_platforms: tuple[str, ...]
    real_write_hmi_platforms: tuple[str, ...] = ()
    supports_s7plus_direction_policy: bool = False
    notes: str = ""

    @property
    def real_write_supported(self):
        return bool(self.real_write_hmi_platforms)

    def to_dict(self, hmi_platform=None):
        row = asdict(self)
        for key, value in row.items():
            if isinstance(value, tuple):
                row[key] = list(value)
        row["real_write_supported"] = (self.real_write_supported if hmi_platform is None
                                       else hmi_platform in self.real_write_hmi_platforms)
        return row


DRIVERS = (
    DriverSpec("siemens_s7plus", "西门子 S7Plus 符号驱动 (1200/1500)",
               (_NATIVE_MODULES["siemens_s7plus"], "Siemens_S7Plus", "S7Plus"),
               "symbolic", _HMIS, ("tia_portal",), _HMIS, True,
               "需要 TIA 符号树，支持原生方向或按 PLC 权限同步。"),
    DriverSpec("inovance_freetag", "汇川 Inovance FreeTag 符号驱动",
               (_NATIVE_MODULES["inovance_freetag"], "Inovance_FreeTag"),
               "symbolic", ("mcgs_stu",), ("inovance_ifa",), ("mcgs_stu",),
               notes="需使用汇川 iFA 符号导出与 McgsStu FreeTag 设备。"),
    DriverSpec("siemens_s7_tcp", "西门子 S7 TCP 绝对地址驱动",
               ("Siemens_1200_Ex.ui", "Siemens_1500.ui", "Siemens_S7_TCP*", "S7-1200*TCP*"),
               "absolute", _HMIS, ("tabular_plc",), notes="使用表格中的 S7 绝对地址。"),
    DriverSpec("siemens_smart200", "西门子 S7-200 / SMART",
               ("Smart200_Ex.ui", "S7_200PPI.ui", "S7200CP243_1_Ex.ui", "*S7*200*SMART*"),
               "absolute", _HMIS, ("tabular_plc",), notes="S7-200 系列绝对地址，不能使用 S7Plus 符号树。"),
    DriverSpec("modbus_tcp", "Modbus TCP", ("ModbusTCP*.ui", "*Modbus_TCP*.ui"),
               "absolute", _HMIS, ("tabular_plc",), notes="请核对寄存器类型、站号及字节序。"),
    DriverSpec("modbus_serial", "Modbus RTU / ASCII", ("*Modbus*RTU*", "*Modbus*ASCII*"),
               "absolute", _HMIS, ("tabular_plc",)),
    DriverSpec("mitsubishi_mc", "三菱 MC / SLMP",
               ("Mitsubishi_MC*.ui", "Mitsubishi_SLMP*.ui", "FX*Ethernet*.ui"),
               "absolute", _HMIS, ("tabular_plc",), notes="使用三菱软元件地址。"),
    DriverSpec("xinje_plc", "信捷 PLC", ("XinJe*.ui", "Thinget*.ui", "信捷*"),
               "absolute", _HMIS, ("tabular_plc",), notes="使用信捷寄存器及位地址。"),
    DriverSpec("codesys_opcua", "CODESYS / OPC UA", ("CodesysTag.ui", "OPCUAClient.ui", "OPC_UA*"),
               "symbolic", _HMIS, ("codesys_plcopen",), notes="使用 CODESYS / PLCopen XML 符号。"),
    DriverSpec("unknown", "未知驱动", (), "hybrid", (), (), notes="未确认驱动，禁止真实写入。"),
)
_BY_ID = {spec.driver_id: spec for spec in DRIVERS}


def classify_ui_driver(ui_module_or_path: str) -> DriverSpec:
    """Classify the leaf only. A vendor directory never identifies a driver."""
    name = PureWindowsPath(str(ui_module_or_path or "").strip().strip('"')).name.casefold()
    stem = name.removesuffix(".ui")
    if stem in _BY_ID:
        return _BY_ID[stem]
    token = re.sub(r"[\s_.()+/-]", "", stem)
    if not token or name.endswith((".exe", ".dll", ".bat", ".cmd", ".bak", ".old")):
        return _BY_ID["unknown"]
    if re.search(r"s7[ _.-]*(?:plus|\+)", stem) or re.match(r"^(?:siemens|西门子)?(?:1200|1500)*s7plus", token):
        key = "siemens_s7plus"
    elif ("freetag" in token and token.startswith(("inovance", "汇川", "h5u", "easy", "am", "ac",
                                                       "evos", "ethernet", "freetag"))):
        key = "inovance_freetag"
    elif re.match(r"^(?:siemens|西门子)?(?:s7)?(?:smart200|200(?!\d))", token):
        key = "siemens_smart200"
    elif re.match(r"^(?:siemens|西门子)?(?:s7(?:tcp|ethernet|1200|1500|300|400)|1200|1500)", token):
        key = "siemens_s7_tcp"
    elif token.startswith(("xinje", "thinget", "信捷")):
        key = "xinje_plc"
    elif token.startswith(("mitsubishi", "三菱", "melsec", "fx", "qseries", "slmp", "iqr", "iqf")):
        key = "mitsubishi_mc"
    elif "modbus" in token and ("rtu" in token or "ascii" in token):
        key = "modbus_serial"
    elif "modbustcp" in token or token.startswith(("tcpmodbus", "modbusethernet")) or token == "modbus":
        key = "modbus_tcp"
    elif token.startswith(("codesys", "opcua")):
        key = "codesys_opcua"
    else:
        key = "unknown"
    return _BY_ID[key]


def _mode(value):
    if value is not None and not isinstance(value, str):
        raise ValueError("未知 HMI 执行模式")
    mode = (value or "").strip().lower()
    return "auto" if mode in ("", "simulation") else mode


def evaluate_driver_compatibility(plc_platform, hmi_platform, hmi_driver="auto", hmi_mode="auto") -> dict:
    hmi_mode = _mode(hmi_mode)
    if hmi_driver is None or isinstance(hmi_driver, str) and not hmi_driver.strip():
        hmi_driver = "auto"
    recommended = _PREFERRED.get(plc_platform, "unknown")
    resolved = recommended if hmi_driver == "auto" else hmi_driver
    spec = _BY_ID.get(resolved, _BY_ID["unknown"])

    def verdict(severity, reason):
        return dict(compatible=severity != "error", severity=severity, recommended_driver=recommended,
                    resolved_driver=spec.driver_id, real_write_supported=(
                        severity != "error" and hmi_platform in spec.real_write_hmi_platforms
                    and plc_platform in spec.compatible_plc_platforms and hmi_mode in ("auto", *_MODES)), reason=reason)

    if plc_platform not in _PREFERRED or hmi_platform not in _HMIS:
        return verdict("error", "未知的 PLC 或 HMI 平台，请重新选择。")
    if hmi_mode != "auto" and hmi_mode in _MODES and _MODES[hmi_mode] != hmi_platform:
        return verdict("error", f"执行模式 {hmi_mode} 与 {hmi_platform} 不兼容。")
    if spec.driver_id == "unknown" or hmi_mode not in ("auto", *_MODES):
        return verdict("warning", "未识别驱动或执行模式，允许只读比对。")
    if plc_platform not in spec.compatible_plc_platforms or hmi_platform not in spec.supported_hmi_platforms:
        return verdict("warning", f"{spec.display_name}可只读比对，当前采集源或工程格式缺少原生写入所需的符号数据。")
    if hmi_platform not in spec.real_write_hmi_platforms:
        hint = "表格可按实际协议选择 S7 TCP 或 Modbus TCP 等驱动。" if plc_platform == "tabular_plc" else ""
        return verdict("warning", hint + f"{spec.display_name}支持只读比对与导出变更表，暂不支持自动写入。")
    return verdict("ok", f"{spec.display_name}与所选 PLC 和 HMI 平台兼容，真实操作前仍需核对工程中的设备。")


def driver_catalog(*, plc_platform=None, hmi_platform=None, hmi_driver="auto", hmi_mode="auto"):
    hmi_mode = _mode(hmi_mode)
    if hmi_platform is not None and hmi_platform not in _HMIS:
        raise ValueError("未知 HMI 平台")
    compatibility = None
    if plc_platform is not None:
        compatibility = evaluate_driver_compatibility(
            plc_platform, hmi_platform or _MODES.get(hmi_mode, "mcgs_stu"), hmi_driver, hmi_mode)
    return dict(drivers=[spec.to_dict(hmi_platform) for spec in DRIVERS], compatibility=compatibility)


def verify_ui_driver(binding, ui_module_or_path) -> DriverSpec:
    """Never grant native access on a fuzzy display-name match."""
    decision = evaluate_driver_compatibility(binding.plc_platform, binding.hmi_platform,
                                             binding.hmi_driver, binding.hmi_mode)
    if not decision["compatible"]:
        raise ValueError(decision["reason"])
    actual = classify_ui_driver(ui_module_or_path)
    module = PureWindowsPath(str(ui_module_or_path or "")).name
    if (actual.driver_id != decision["resolved_driver"] or not decision["real_write_supported"]
            or not module.casefold().endswith(".ui")):
        raise ValueError(f"目标设备驱动不匹配，期望 {decision['resolved_driver']}，实际为 {module or '未知模块'}，禁止操作")
    return actual


def _stu_leaves(raw, *, inventory=False):
    """Decode the common Stu device header; private PLC payloads are length delimited."""
    from mcs_device_freetag import BinaryCursor, DeviceChannel
    from pro_device_archive import ClassMap
    from pro_host_leaf import ProChannel

    cur = BinaryCursor(raw)
    if (not cur.u32() or cur.u8() != 0 or cur.read(8) != struct.pack("<d", 12345.6)
            or cur.read_mfc_string().value != "MCGS-SET DOCUMENT;VERSION 01.00"):
        raise ValueError("无法核实 Stu 设备树头")
    classes = ClassMap()
    leaves = []

    def count16():
        count = cur.u16()
        if count == 0xffff or count > cur.remaining:
            raise ValueError("设备集合数量越界")
        return count

    def node(parents=()):
        kind = classes.read(cur)
        name = cur.read_mfc_string().value
        driver = cur.read_mfc_string().value
        cur.read(12)
        # Common property names, identifiers and types, followed by children.
        for _ in range(count16()):
            cur.read_mfc_string()
        cur.read(4 * count16())
        cur.read(4 * count16())
        children = count16()
        if kind.startswith(b"CDevHal") or children:
            for _ in range(children):
                node((*parents, name))
            if b"tcp" in kind.lower() or b"ether" in kind.lower():
                cur.read(6)
                cur.read_mfc_string()
                cur.read_mfc_string()
                cur.read(16)
            else:
                cur.read(74)
                cur.read_mfc_string()
                cur.read(4)
            return
        if not kind.startswith(b"CDeviceDll"):
            raise ValueError(f"无法核验 Stu 设备类 {kind!r}")
        ui = cur.read_mfc_string().value
        cur.read(13)
        tag = kind == b"CDeviceDllTag"

        def channel():
            start = cur.pos
            ch = DeviceChannel.parse(cur) if tag else ProChannel.parse(cur, classes.read)
            if ch.encode() != raw[start:cur.pos]:
                raise ValueError("设备通道回读与归档不一致")
            return ch

        status = channel()  # Communication status is not a user channel.
        count = cur.u32()
        if count > cur.remaining // (30 if tag else 21):
            raise ValueError("通道数量越界")
        channels = []
        for _ in range(count):
            ch = channel()
            if inventory:
                channels.append(ch)
        cur.read(cur.u32())
        if tag:
            cur.u16()
        leaf = (name, driver, ui, count, (*parents, name))
        leaves.append((*leaf, status, channels) if inventory else leaf)

    for _ in range(count16()):
        node()
    if cur.remaining:
        raise ValueError("设备树存在未核实数据，拒绝按不完整的行号选择设备")
    return leaves


def _channel_fields(ch):
    return dict(path=ch.plc_tag.value, name=ch.hmi_name.value, kind=ch.obj_kind, obj_id=ch.obj_id,
                bound=getattr(ch, "bound_flag", getattr(ch, "lookup_field", None)),
                rw_dir=getattr(ch, "rw_dir", None))


def _decode_copy(project, native, *, inventory=False):
    # Use the same Jet 4 decoder as the offline reference scanner. Read just
    # the local System and WndDevice tables. No ACE, linked tables or GUI.
    from engine.core.hmi_reference_scanner import _Jet
    sys.path.insert(0, str(native))
    from mcgs_family import identify_family
    from mcgs_native_zip import unpack_if_wrapped
    from pro_device_archive import ProWndDeviceArchive

    jet = _Jet(project.read_bytes())
    tables = {}
    for item in jet.records(2):
        name = item.get("Name")
        if name in ("System", "WndDevice"):
            if item.get("Type") != 1 or name in tables:
                raise ValueError("设备或系统表重复或非本机表")
            tables[name] = item["Id"]
    system = list(jet.records(tables["System"]))
    versions = [r["lbContext"] for r in system if r.get("strName") == "MCGSVER"]
    if len(versions) != 1:
        raise ValueError("缺少唯一的 MCGSVER 版本记录")
    family = identify_family(unpack_if_wrapped(versions[0]).decode("utf-16le"))
    if family not in ("Stu", "Pro"):
        raise ValueError("无法识别 MCGS 工程版本")
    windows = {}
    for record in jet.records(tables["WndDevice"]):
        key = record.get("iWndDevID")
        if type(key) is not int or key < 0 or key in windows:
            raise ValueError("设备窗口行号重复或无效")
        windows[key] = record["lbObjects"]

    rows = []
    for key, blob in sorted(windows.items()):
        if family == "Pro":
            tree = ProWndDeviceArchive.parse(blob)
            leaves = [(dev.name.value, dev.driver_name.value, dev.ui_path.value, len(dev.channels),
                       tree._identity(dev)[0], dev.status, dev.channels)
                      for dev in tree.leaves()]
        else:
            leaves = _stu_leaves(unpack_if_wrapped(blob), inventory=inventory)
        for name, driver, ui, count, full_path, *details in leaves:
            if not name or not name.strip() or "\0" in name + ui:
                raise ValueError("设备名或驱动路径无效")
            row = dict(window=str(key), full_path=list(full_path), name=name, driver=driver, ui_path=ui, count=count)
            if inventory:
                status, channels = details
                row.update(status=_channel_fields(status), channels=[_channel_fields(ch) for ch in channels])
            rows.append(row)
    result = dict(family=family, rows=rows)
    if inventory:
        from mcs_device_s7plus import checked_objdata

        objdata, = (unpack_if_wrapped(r["lbContext"]) for r in system if r.get("strName") == "ObjData")
        _, objects = checked_objdata(objdata, project_family=family)
        if family == "Pro":
            from pro_s7plus_objdata import _format
            notes = {r["id"]: r["note"] for r in _format.variables(objdata)}
        else:
            notes = {o.id: o.comment.value for o in objects}
        result["objects"] = [dict(name=o.name.value, obj_id=o.id, kind=o.kind, comment=notes[o.id])
                             for o in objects]
    return result


def _worker(project, native, *, inventory=False):
    from engine.core.errors import process_json

    if not (native / "mcgs_native_zip.py").is_file():
        raise FileNotFoundError("未找到 mcgs-engineering 离线解码模块")
    from engine.core.sync_trace import current_scan
    trace = current_scan()
    if trace and trace.fast:
        from .s7_cache import decode_driver_copy
        result = decode_driver_copy(project, native, inventory=inventory)
        if result is not None:
            return result
    # Never add codecs, the current directory or a user project to the
    # long-lived server's imports. The child sees only a private copy.
    command = [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(Path(__file__).resolve()),
               str(project), str(native)]
    if inventory:
        command.append("--inventory")
    proc = subprocess.run(command, cwd=project.parent, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=120,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        return process_json(proc, stage="工程设备归档解码")
    except RuntimeError as exc:
        raise ValueError(str(exc)) from exc


def _sha(path):
    with path.open("rb") as src:
        return file_digest(src, "sha256").hexdigest()


def local_project_path(value, *, require_file=True):
    """Resolve normal files on local, mapped, extended and shared paths."""
    import ntpath

    raw = os.fspath(value) if isinstance(value, (str, os.PathLike)) else None
    if (not isinstance(raw, str) or not raw.strip() or "\0" in raw
            or raw.replace("/", "\\").startswith("\\\\.\\") or ":" in ntpath.splitdrive(raw)[1]):
        raise ValueError("请选择常规工程文件，禁止设备路径及备用数据流")
    path = Path(raw).expanduser().resolve()
    if path.suffix.casefold() not in (".mcs", ".mcp"):
        raise ValueError("设备探测仅支持 .MCS 或 .MCP 工程")
    if require_file and not path.is_file():
        raise FileNotFoundError(f"工程文件不存在：{path}")
    return path


def _read_copy(path, hmi_platform, plc_platform, skill_root, *, inventory=False):
    path = local_project_path(path)
    expected = "mcgs_stu" if path.suffix.casefold() == ".mcs" else "mcgs_pro"
    if hmi_platform is not None and hmi_platform != expected:
        raise ValueError("HMI 平台与工程扩展名不匹配")
    if plc_platform is not None and plc_platform not in _PREFERRED:
        raise ValueError("未知 PLC 平台")
    from engine.bridge_paths import bridge_root
    root = bridge_root(skill_root)
    native = Path(root).resolve() / "scripts" / "native"
    identity = path.stat()
    before = _sha(path)
    try:
        with tempfile.TemporaryDirectory(prefix="PlcMcgsSync-inspect-") as directory:
            copy = Path(directory) / ("copy" + path.suffix)
            shutil.copyfile(path, copy)
            if _sha(copy) != before:
                raise ValueError("拷贝期间 HMI 工程发生变化，请重新探测")
            if inventory:
                from engine.core.hmi_reference_scanner import scan_hmi_references
                raw = _worker(copy, native, inventory=True)
                refs = scan_hmi_references(copy, skill_root=root)
                if refs.project_sha256 != before or refs.project_family != raw["family"]:
                    raise ValueError("引用扫描与设备归档的工程前像不一致")
                raw["references"] = refs.variables
            else:
                raw = _worker(copy, native)
            if _sha(copy) != before:
                raise ValueError("探测副本摘要已变化，拒绝使用结果")
    finally:
        if (local_project_path(path) != path or not os.path.samestat(identity, path.stat())
                or _sha(path) != before):
            raise ValueError("探测期间源工程发生变化，请重新探测")
    if raw["family"] != ("Stu" if expected == "mcgs_stu" else "Pro"):
        raise ValueError("MCGSVER 工程家族与扩展名不匹配")
    return path, expected, before, raw


def _inspect(path, hmi_platform, plc_platform, skill_root):
    path, expected, before, raw = _read_copy(path, hmi_platform, plc_platform, skill_root)
    return _device_report(path, expected, before, raw, plc_platform)


def _device_report(path, expected, before, raw, plc_platform):
    from datetime import datetime, timezone
    online = raw.get("online") is True
    devices, windows = [], {}
    for number, dev in enumerate(raw["rows"], 1):
        ui = dev["ui_path"]
        spec = classify_ui_driver(ui)
        selected = plc_platform or next(iter(spec.compatible_plc_platforms), "tia_portal")
        result = evaluate_driver_compatibility(selected, expected, spec.driver_id)
        display = str(number)
        windows[display] = display if raw.get("online") else dev["window"]
        devices.append(dict(device_row=display, device_name=dev["name"], window=windows[display],
                            full_path=dev.get("full_path", [dev["name"]]), driver_id=spec.driver_id,
                            driver_display_name=spec.display_name, ui_module=PureWindowsPath(ui).name,
                            ui_path=ui, addressing_mode=spec.addressing_mode, channel_count=dev["count"],
                            real_write_supported=result["real_write_supported"],
                            compatible=result["compatible"], compatibility_severity=result["severity"],
                            compatibility_reason=result["reason"]))
    return dict(hmi_project_path=str(path), project_family=raw["family"], hmi_platform=expected,
                project_sha256=before, device_count=len(devices), devices=devices,
                catalog_source="online_read_only" if online else "saved_snapshot",
                snapshot_at=datetime.now(timezone.utc).isoformat(),
                fingerprint_verified=bool(before), catalog_only=True), windows


def _pro_device_report(binding, path, plc_platform, work_root, *, catalog_only=True):
    from .auto_route import _online_pro
    if work_root is None:
        with tempfile.TemporaryDirectory(prefix="PlcMcgsSync-Pro-") as temp:
            result = _online_pro(binding, path, Path(temp) / "connections", devices=True, catalog_only=catalog_only)
    else:
        result = _online_pro(binding, path, Path(work_root).resolve() / "connections", devices=True, catalog_only=catalog_only)
    if result is not None:
        digest, rows = result
        return _device_report(path, "mcgs_pro", digest, dict(family="Pro", online=True, rows=rows), plc_platform)


def inspect_hmi_devices(hmi_project_path, *, hmi_platform=None, plc_platform=None, skill_root=None,
                        work_root=None) -> dict:
    from engine.ir.models import BindingConfig

    path = local_project_path(hmi_project_path)
    try:
        # A Jet lock file is compatible with a stable read-only snapshot.
        return _inspect(path, hmi_platform, plc_platform, skill_root)[0]
    except OSError as exc:
        # A sharing/byte-range lock on the source is the only reason to
        # fall back. Never hide a damaged archive or an unrelated I/O error.
        if (path.suffix.casefold() != ".mcp" or hmi_platform not in (None, "mcgs_pro")
                or (exc.filename and Path(exc.filename) != path)
                or (plc_platform is not None and plc_platform not in _PREFERRED)):
            raise
        code = getattr(exc, "winerror", None)
        if code is None and isinstance(exc, PermissionError) and exc.filename:
            # CRT open() maps sharing violations and ACL failures to EACCES.
            # Recheck the source with native GENERIC_READ and all share flags.
            from engine.core.watcher import _check_read_sharing
            try:
                _check_read_sharing(path)
            except OSError as probe:
                code = getattr(probe, "winerror", None)
        if code not in (32, 33):
            raise
        binding = BindingConfig(hmi_project_path=str(path), hmi_platform="mcgs_pro")
        live = _pro_device_report(binding, path, plc_platform, work_root)
        if live is None:
            raise ValueError("工程被占用，无法复制读取。请确认 McgsPro 已打开该工程且访问权限一致。") from exc
        return live[0]


def select_device(binding, devices):
    """Explicit logical row wins. Without one, require a single matching leaf."""
    options = binding.hmi_options
    row = str(options.get("logical_device_row", options.get("device_row", ""))).strip()
    name = binding.hmi_device.casefold()
    path = options.get("full_path")
    matches = [d for d in devices if not row or row == str(d["device_row"])]
    if not matches and row == "0":
        matches = [d for d in devices if str(d.get("window", "")) == row]
    if not matches:
        raise ValueError(f"未找到指定的设备行 {row}，请重新探测工程设备")
    if name:
        matches = [d for d in matches if d["device_name"].casefold() == name
                   or "/".join(d.get("full_path") or ()).casefold() == name]
        if not matches:
            raise ValueError("设备名称已变化，请重新探测工程设备")
    if path:
        def key(value):
            return tuple(str(part).casefold() for part in value)
        matches = [d for d in matches if key(d.get("full_path", ())) == key(path)]
    if len(matches) > 1 and not name and not row:
        wanted = evaluate_driver_compatibility(binding.plc_platform, binding.hmi_platform,
                                               binding.hmi_driver, binding.hmi_mode)["resolved_driver"]
        matches = [d for d in matches if classify_ui_driver(d["ui_path"]).driver_id == wanted]
    if len(matches) != 1:
        raise ValueError("目标设备不存在或不唯一，请按设备行或完整路径选择")
    return matches[0]


def stu_disk_binding(binding):
    """Switch a verified live selector to its Jet window without losing the leaf."""
    from dataclasses import replace

    options = binding.hmi_options
    if options.get("logical_device_row") is not None and options.get("window_key") is None:
        raise ValueError("缺少已核实的 Stu 物理窗口，请重新探测设备")
    if "window_key" in options:
        options = dict(options, device_row=str(options["window_key"]))
    return replace(binding, hmi_mode="offline_mcs", hmi_options=options)


def verify_project_driver(binding, *, expected_sha256=None):
    """Pin the selected logical leaf and pass the physical window key to the bridge."""
    from dataclasses import replace

    from engine.core.sync_trace import current_scan
    trace = current_scan()
    if trace and binding.hmi_mode != "online_stu" and (
            binding.hmi_mode != "offline_mcs" or trace.snapshot_complete):
        trace = None  # Offline commits and post-publication reads always decode anew.
    key = (binding.binding_id, binding.hmi_project_path, binding.hmi_platform, binding.plc_platform)
    if trace and trace.driver and trace.driver[0] == key:
        _, report, windows = trace.driver
        # Only the decoder result is reusable. Re-open the pinned local file,
        # compare all bytes and re-evaluate the requested driver and device.
        if _sha(local_project_path(binding.hmi_project_path)) != report["project_sha256"]:
            raise ValueError("驱动核验期间工程已变化，请重新扫描")
    elif binding.hmi_mode == "online_pro" and binding.hmi_options.get("scope_config"):
        # A resolved online binding must address the same live leaf that
        # the picker returned. Only offline writes use Jet window keys.
        path = local_project_path(binding.hmi_project_path)
        report, windows = _pro_device_report(binding, path, binding.plc_platform, None, catalog_only=False)
    else:
        report, windows = _inspect(binding.hmi_project_path, binding.hmi_platform, binding.plc_platform, None)
        if trace:
            trace.driver = key, report, windows
    if not report.get("project_sha256"):
        raise ValueError("只读目录缺少工程指纹，不得据此写入")
    if expected_sha256 is not None and report["project_sha256"] != expected_sha256:
        raise ValueError("驱动核验期间工程已变化，请重新扫描")
    device = select_device(binding, report["devices"])
    requested = str(device["device_row"])
    verify_ui_driver(binding, device["ui_path"])
    options = dict(binding.hmi_options)
    physical = str(windows[requested])
    if (options.get("logical_device_row") is not None and
            (str(options["logical_device_row"]) != requested or str(options.get("window_key")) != physical)):
        raise ValueError("设备逻辑行或物理窗口已变化，请重新探测")
    options.update(logical_device_row=requested, window_key=physical)
    path = device.get("full_path")
    if path:
        options["full_path"] = path
        if binding.hmi_platform == "mcgs_pro":
            options.setdefault("device_identity", {"path": list(path), "uid": device["ui_path"]})
    binding = replace(binding, hmi_device=device["device_name"], hmi_options=options)
    if trace and trace.fast and binding.hmi_mode == "online_stu":
        # This path addresses the live device by verified name. Never feed
        # the archive's physical window key back as a logical leaf index.
        return replace(binding, hmi_options=dict(binding.hmi_options, device_row=requested))
    return replace(binding, hmi_options=dict(binding.hmi_options, device_row=physical))


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    print(json.dumps(_decode_copy(Path(sys.argv[1]), Path(sys.argv[2]), inventory="--inventory" in sys.argv[3:]),
                     ensure_ascii=False))
