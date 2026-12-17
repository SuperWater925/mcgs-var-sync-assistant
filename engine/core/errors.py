"""Keep subprocess diagnostics in the engine log, out of IPC and ledger messages."""
from __future__ import annotations

import json
import logging
import re
import subprocess
import sys


_LOG = logging.getLogger(__name__)
# Standalone CLI callers expect one JSON result. The managed service configures
# logging to its redirected stderr. Tests/embedders may supply their own handler.
# The isolated Python workers have no service logger. Preserve their original
# diagnostics on stderr for the parent, which records them in the engine log.
_LOG.addHandler(logging.StreamHandler() if sys.flags.isolated else logging.NullHandler())
_GENERIC = "工程工具执行失败，请查看引擎日志了解详情。"
_AGLINK_TIMEOUT = ("AGLink 生成 S7Plus 符号缓存超时，运行库可能正在等待激活。"
                   "请检查 S7Plus 驱动的授权和激活状态。")
_DRIVER = "未找到可用的 S7Plus 驱动或 AGLink 组件，请检查 MCGS 驱动是否安装完整。"
_COMPILE = "博图工程中的块或数据类型尚未编译，请在博图按 Ctrl+B 编译并按 Ctrl+S 保存后重新扫描。"
_TIA_HINTS = {
    "PROJECT_UNSAVED": "博图工程存在未保存更改，请先在博图按 Ctrl+S 保存后再扫描同步。",
    "PROJECT_CHANGED": "采集期间博图工程已变化，请等待工程保存完成后重新扫描。",
    "TIA_ACCESS_DENIED": ("无法访问博图进程（权限不足）。请右键「以管理员身份运行」启动同步助手，"
                          "或以普通权限打开博图后重试。"),
    "PROJECT_NOT_OPEN": ("未检测到博图已打开该工程。请先在博图中打开该工程，"
                         "或勾选「未打开工程时，允许在后台只读打开」。"),
    "PROJECT_NOT_FOUND": "找不到博图工程文件，请核对绑定中的 PLC 工程路径。",
    "PROJECT_INCOMPLETE": "博图工程缺少 System/PEData.plf，请检查工程目录是否完整。",
    "PROJECT_MISMATCH": "博图打开的工程与绑定不一致，请核对工程路径后重新扫描。",
    "CPU_NOT_FOUND": "未找到匹配的博图 CPU，请探测 CPU 并核对绑定名称。",
    "CPU_AMBIGUOUS": "博图工程中有多台匹配的 CPU，请在绑定中明确选择一台。",
    "OPENNESS_NOT_FOUND": "未找到与工程版本匹配的 TIA Openness，请核对博图版本和安装组件。",
    "OPENNESS_UNAVAILABLE": "TIA Openness 无法枚举博图会话，请检查安装和访问权限。",
    "API_VERSION_MISMATCH": "TIA Openness 接口版本不匹配，请核对本机安装的博图版本。",
    "ACCESS_DENIED": "博图采集被拒绝，请检查 TIA Openness 授权和工程访问权限。",
    "UNSAFE_PATH": "博图工程或采集目录存在链接或路径重叠，请使用独立的本地目录。",
    "INVALID_CACHE_INDEX": "博图采集缓存索引无效，请重新执行全量采集。",
    "UNMANAGED_CACHE": "博图采集缓存中存在未受管理的文件或目录，请核对缓存内容。",
    "NAME_COLLISION": "博图导出文件重名，请检查块、变量表及数据类型名称。",
}
_TIA_DETAIL = {"IO_ERROR": "博图采集读写失败", "OPENNESS_ERROR": "TIA Openness 采集失败",
               "EXPORT_FAILED": "博图块导出失败", "INVALID_ARGUMENT": "博图采集参数无效"}
_TIA_LEGACY = re.compile(r"^TIA (?:export|inspect|list-sessions) ([A-Z][A-Z0-9_]*)(?:[:：]\s*(.*))?$")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_STACK = re.compile(
    r"traceback\b|file\s+['\"][^'\"]+['\"],\s*line\s+\d+|"
    r"most recent call last|during handling of the above exception|"
    r"fullyqualifiederrorid|categoryinfo\s*:|scriptstacktrace|"
    r"^\s*at\s+\S+\.\S+\(|\bcommand\s+['\"\[].+returned non-zero", re.I | re.M)
_EXCEPTION = re.compile(
    r"^\s*(?:\w+\.)*(?:\w*(?:Error|Exception)|TimeoutExpired|SystemExit):\s*(.*)$")
_PATH = re.compile(r"[a-z]:[\\/]|\\\\|(?:^|\s|['\"])/(?:[^/\s]+/)+|\.(?:py|ps1)\b", re.I)


def _text(value):
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8-sig")
        except UnicodeDecodeError:
            # Diagnostics only. A hidden Windows PowerShell may write CP936.
            return value.decode("gb18030", errors="replace")
    return str(value or "")


def _summary(line, exception):
    """Expose a short reason, never the command, stack frames or private paths."""
    kind = exception[0].split(":", 1)[0].rsplit(".", 1)[-1] if exception else ""
    cut = re.search(r"""(?i)(?:^|\s)--?\w|(?:password|passwd|token|secret|authorization|api_key)\b\s*[:=]""", line)
    path = _PATH.search(line)
    if path or cut:
        line = line[:min(m.start() for m in (path, cut) if m)].rstrip(" '\"(：:,，")
    if _STACK.search(line) or line.startswith(("{", "[{", "raise ", "+ ")):
        line = ""
    if not line:
        return f"工程工具异常（{kind}），请查看引擎日志。" if kind else _GENERIC
    if len(line) > 240:
        line = line[:237] + "…"
    if kind and not re.search(r"[\u3400-\u9fff]", line):
        line = f"工程工具异常（{kind}），{line}"
    return line + ("，详情见引擎日志。" if path or cut else "")


def _not_open(open_projects):
    # Only display paths explicitly reported by the collector. Its error text
    # may also name the requested (closed) project or include stack frames.
    from pathlib import PureWindowsPath, PurePosixPath
    paths = {}
    if isinstance(open_projects, list):
        for path in open_projects:
            if (isinstance(path, str) and not re.search(r"[\x00-\x1f\x7f\x85\u2028\u2029]", path)
                    and (PureWindowsPath(path).is_absolute() or PurePosixPath(path).is_absolute())
                    and re.search(r"\.(?:ap|als|ams|zap)\d+(?:_\d+)?$", path, re.I)):
                paths.setdefault(path.casefold(), path)
    if not paths:
        return _TIA_HINTS["PROJECT_NOT_OPEN"]
    actual = "、".join(paths[key] for key in sorted(paths))
    return (f"未检测到博图已打开该工程。当前博图实际打开的是：{actual}；"
            "请核对是否选错了同名副本，或勾选「未打开工程时，允许在后台只读打开」。")


def _message(source, *, diagnostic=False, tia_code=None, open_projects=None):
    if isinstance(source, dict):
        source = json.dumps(source, ensure_ascii=False, default=str)
    text = _ANSI.sub("", _text(source)).strip("\ufeff \t\r\n")
    if not text and not tia_code:
        return _GENERIC
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict):
            code = data.get("error_code")
            if not tia_code and isinstance(code, str) and (code in _TIA_HINTS or code in _TIA_DETAIL):
                tia_code = code
                open_projects = data.get("open_projects")
            text = next((data[k] for k in ("error", "message", "stderr", "detail")
                         if isinstance(data.get(k), str) and data[k].strip()), "")
            diagnostic = True
    stack = bool(_STACK.search(text))
    # Only use the final exception. Earlier frames and even Python source
    # excerpts can mention completely unrelated driver and compilation errors.
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    tail = lines[-1] if lines else ""
    exception = _EXCEPTION.fullmatch(tail)
    if exception or stack:
        text = exception[1] if exception else tail
        diagnostic = True
    line = re.sub(r"[\x00-\x1f\x7f\x85\u2028\u2029]+", " ", text).strip()
    legacy = _TIA_LEGACY.fullmatch(line)
    if legacy and not tia_code:
        tia_code, line = legacy[1], legacy[2] or ""
    if tia_code == "PROJECT_NOT_OPEN":
        return _not_open(open_projects)
    if tia_code in _TIA_HINTS:
        return _TIA_HINTS[tia_code]
    if tia_code in _TIA_DETAIL:
        detail = _summary(line, exception) if line else "请查看引擎日志。"
        return f"{_TIA_DETAIL[tia_code]}（{tia_code}: {detail}）"
    if tia_code:
        return f"博图采集失败（{tia_code}），{_summary(line, exception)}"
    if "Expected exactly one Pro CDevDll S7Plus device" in line or "Select exactly one matching Pro device" in line:
        return "无法唯一确定 McgsPro 设备。请重新查找设备，核对设备名和所在窗口，选择要同步的 S7Plus 设备。"
    if "Uninitialized Pro S7Plus device" in line or "Expected the framed Pro G2" in line:
        return "该 McgsPro 设备尚无有效的 S7Plus 配置。请先在组态软件中导入博图符号并保存工程。"
    if any(key in line for key in ("Expected exactly one Pro PLC", "Invalid empty Pro PLC", "Invalid Pro G2 PLC",
                                   "Pro G2 project list", "Pro G2 target", "Cached tree and Pro CPU",
                                   "PLC identity changed", "STORE cache identity", "native cache tree PLC")):
        return "无法核实 McgsPro 设备的唯一 CPU。请核对所选设备、博图 CPU 和已导入的符号缓存是否一致。"
    if any(key in line for key in ("Ambiguous Pro DB or table", "Missing or changed Pro scalar",
                                   "Pro G2 replacement", "Channel absent from replacement tree")):
        return "新符号树中有通道缺失、重名或类型变化。请核对数据块、变量表和数组下标后重新扫描。"
    if any(key in line for key in ("Pro G2 framing", "Pro G2 private", "Pro G2 selection", "Pro G2 scalar",
                                   "Pro S7Plus channel binding", "Pro AGLink cache", "Pro G2 AGLINK")):
        return "McgsPro 的 S7Plus 配置、缓存或通道绑定不一致。请核对设备配置，重新导入符号并保存。"
    # Older ledger messages listed every old channel, including selected
    # retirements. They cannot tell which one is still blocking the new tree.
    if "new_tree_would_orphan_channel" in line:
        return ("PLC 的新变量表缺少触摸屏现有通道。请重新对比，核对未选中或被拦截的旧通道后再同步。"
                + ("执行结果待核实，请核对原请求，禁止重放。" if "禁止重放" in line else ""))
    # Existing sync_runs and watch events contain the old collector text.
    # Translate on read too, without rewriting historical records.
    if line == "审批前像会话、保存状态或实时库目录不完整":
        return "未能核实 McgsStu 的保存状态或当前快照，请先保存工程，再点击“仅对比查看”刷新后同步。"
    mismatch = re.search(r"existing S7Plus channel binding '([^'\\/]{1,256})' has a different object ID", line)
    if mismatch:
        return (f"McgsStu 通道绑定与实时库的变量编号不一致（{mismatch[1]}）。"
                "已停止同步，请勿重复写入，请先核对上一次同步前的独立备份。")
    if (re.match(r"^PROJECT_UNSAVED(?:[:：]|$)", line) or
            line == "An unsaved project cannot supply a stable export."):
        return _TIA_HINTS["PROJECT_UNSAVED"]
    if re.search(r"export[\\/]+index\.json", line, re.I) and re.search(
            r"\[errno 2\]|no such file|找不到指定的文件", line, re.I):
        cause = "导出路径编码异常" if "\ufffd" in line or r"\ufffd" in line else "未找到导出索引"
        return f"MCGS 离线基线读取失败，{cause}，无法读取 export/index.json（Errno 2）。"
    if re.search(r"(?:aglink|vendor helper).{0,80}(?:timed out|(?<!-)timeout)|activation dialog", line, re.I):
        return _AGLINK_TIMEOUT
    if re.search(r"native cache generation failed|invalid aglink signature", line, re.I):
        return "AGLink 符号缓存生成失败，请核对 S7Plus 驱动及博图工程的编译、保存状态。"
    if re.search(r"aglink|s7plus|driver", line, re.I) and re.search(
            r"not found|no such file|cannot find|missing|not installed|dllnotfound|winerror (?:2|126)\b|"
            r"could not (?:find|load)|找不到指定的模块|系统找不到指定的文件", line, re.I):
        return _DRIVER
    if re.search(r"winerror (?:32|33)\b|sharing violation|used by another process|"
                 r"file (?:is )?(?:locked|in use)|另一个程序正在使用此文件|正由另一进程使用", line, re.I):
        return "工程文件正被占用，请先关闭占用该文件的程序。若已在 MCGS 中打开，请选择「自动选择」或「在线热写」。"
    if re.search(r"inconsistent blocks and PLC data types|"
                 r"(?:TIA|PLC|block|UDT|project).{0,80}(?:not (?:been )?compiled|must be compiled)", line, re.I):
        return _COMPILE
    if diagnostic:
        return _summary(line, exception)
    return line or _GENERIC


class TiaCollectorError(RuntimeError):
    """Carry the trusted collector code through scan, ledger and IPC boundaries."""

    def __init__(self, code, message):
        super().__init__(message)
        self.error_code = code if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code) else None


def user_message(exc_or_str) -> str:
    """Return an idempotent one-line message, preserving local validation wording."""
    if isinstance(exc_or_str, TiaCollectorError):
        return str(exc_or_str)
    if isinstance(exc_or_str, (str, RuntimeError, ValueError)):
        rendered = str(exc_or_str)
        # SQLite stores the rendered line. Do not reinterpret paths or diagnostic
        # details inside a message already produced from a structured response.
        if ((rendered.startswith("博图块") and "尚未编译（不一致状态）" in rendered)
                or rendered.startswith("未检测到博图已打开该工程。当前博图实际打开的是：")
                or rendered.startswith("博图采集失败（")
                or any(rendered.startswith(f"{title}（{code}: ") for code, title in _TIA_DETAIL.items())):
            return rendered
    if isinstance(exc_or_str, subprocess.TimeoutExpired):
        if "aglink" in str(exc_or_str.cmd).lower():
            return _AGLINK_TIMEOUT
        return "工程工具执行超时，请先核对原请求结果和引擎日志，禁止直接重放。"
    if isinstance(exc_or_str, subprocess.CalledProcessError):
        return _message(exc_or_str.stderr or exc_or_str.stdout, diagnostic=True)
    return _message(exc_or_str)


def report_error(error):
    """Log original diagnostic detail at a failure boundary, never when reading history."""
    message = user_message(error)
    if message != str(error):
        detail = (error.stderr or error.stdout) if isinstance(error, subprocess.CalledProcessError) else None
        _LOG.warning("Engine operation failed: %s", _text(detail) or error,
                     exc_info=error if isinstance(error, BaseException) else None)
    return message


def report_tia_error(command, code, detail, exit_code, *, open_projects=None):
    """Keep the collector's structured code authoritative, even with empty stderr."""
    _LOG.warning("TIA %s %s (exit=%s): %s", command, code, exit_code, _text(detail))
    if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code):
        code = f"退出码 {exit_code}"
    return _message(detail, diagnostic=True, tia_code=code, open_projects=open_projects)


def subprocess_error(proc, *, stage="MCGS 工程工具"):
    detail = _text(proc.stderr)
    if not detail.strip():
        detail = _text(proc.stdout)
    _LOG.error("%s subprocess failed (exit=%s): %s", stage, proc.returncode, detail)
    status = f"退出码 {proc.returncode}" if proc.returncode else "无效 JSON 回执"
    if not detail.strip():
        reason = "未返回错误详情，请查看引擎日志。"
    elif not proc.returncode and not _text(proc.stderr).strip() and not _STACK.search(detail):
        reason = "工具输出不是完整的 UTF-8 JSON，请查看引擎日志。"
    else:
        reason = _message(detail, diagnostic=True)
    return f"{stage}失败（{status}），{reason}"


def process_json(proc, *, stage):
    """Strict UTF-8 for machine output. Diagnostic decoding is never data."""
    if not proc.returncode:
        try:
            output = proc.stdout
            if isinstance(output, bytes):
                output = output.decode("utf-8-sig")
            return json.loads(output.lstrip("\ufeff"))
        except (UnicodeError, json.JSONDecodeError):
            pass
    raise RuntimeError(subprocess_error(proc, stage=stage))


def launch_error(error):
    _LOG.error("MCGS subprocess launch failed", exc_info=error)
    message = _message(error, diagnostic=True)
    if message == _GENERIC or isinstance(error, FileNotFoundError):
        return "无法启动 MCGS 工程工具，请核对本机运行环境和执行权限。"
    return message
