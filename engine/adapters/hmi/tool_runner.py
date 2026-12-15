"""JSON transport for isolated MCGS workers and the offline ACE tool."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from engine.core.errors import launch_error, process_json, report_error, subprocess_error


_ACE = {"baseline": "MCGS 离线基线导出", "apply": "MCGS 离线写入", "compare": "MCGS 12 表比对"}
_WORKERS = {"mcgs_stu_cleanup.py": "Stu 离线设备与实时库核验",
            "mcgs_stu_bridge.py": "Stu S7Plus 离线处理",
            "mcgs_stu_freetag.py": "Stu FreeTag 离线处理",
            "mcgs_pro_bridge.py": "Pro 离线处理"}


def _ace_action(argv):
    if "-File" in argv:
        i = argv.index("-File") + 1
        if i + 1 < len(argv) and Path(argv[i]).name.lower() == "run.ps1" and argv[i + 1] in _ACE:
            return argv[i + 1]
    return None


def _read_report(path, action, argv):
    """Do not follow a returned path outside this invocation's expected outputs."""
    if not path.is_file() or path.resolve() != path or path.stat().st_nlink != 1:
        raise ValueError("未生成独立的 UTF-8 回执")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("UTF-8 回执解码失败或 JSON 不完整") from exc
    if not isinstance(data, dict):
        raise ValueError("回执格式异常")
    if action == "compare":
        if type(data.get("equal")) is not bool:
            raise ValueError("缺少比对结论")
        return data

    def arg(flag):
        return Path(argv[argv.index(flag) + 1])

    def check(key, expected):
        if not isinstance(data.get(key), str) or Path(data[key]) != expected:
            raise ValueError(f"回执路径与本次请求不一致（{key}）")

    project, out = arg("-Project"), arg("-Out")
    check("input", project)
    if action == "baseline":
        snapshot = out / ("project" + project.suffix)
        check("snapshot", snapshot)
        if not snapshot.is_file() or snapshot.resolve() != snapshot:
            raise ValueError("缺少独立工程快照")
        export = out / "export"
        check("fingerprints", export / "fingerprints.json")
    else:
        check("target", out)
        if "-ExportAfter" not in argv:
            return data
        export = arg("-ExportAfter")
    check("export_directory", export)
    for name in ("index.json", "fingerprints.json"):
        artifact = export / name
        if not artifact.is_file() or artifact.resolve() != artifact:
            raise ValueError(f"缺少独立导出文件 {name}")
    return data


def run_json(command, *, cwd, payload=None):
    argv = list(map(str, command))
    work = Path(cwd).resolve()
    action = _ace_action(argv)
    stage = _WORKERS.get(Path(argv[-1]).name, "MCGS 工程工具")
    if action:
        stage = f"{_ACE[action]}（{action}）"
        # The hidden nested pwsh can transcode stdout through the Windows ANSI
        # code page. Even a successful JSON parse can then contain wrong paths.
        # Use the tool's own UTF-8 file, never retry an ambiguous commit.
        receipt = work / f"ace-{uuid4().hex}.json"
        argv.extend(["-Report", str(receipt)])
    try:
        proc = subprocess.run(argv, cwd=work, capture_output=True,
                              input=payload.encode("utf-8") if isinstance(payload, str) else payload,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
                                   "TEMP": str(work), "TMP": str(work)})
    except subprocess.SubprocessError as exc:
        raise RuntimeError(f"{stage}失败，{report_error(exc)}") from None
    except OSError as exc:
        raise type(exc)(f"{stage}失败，{launch_error(exc)}") from None
    if action:
        if proc.returncode:
            raise RuntimeError(subprocess_error(proc, stage=stage))
        try:
            return _read_report(receipt, action, argv)
        except (ValueError, OSError) as exc:
            raise RuntimeError(f"{stage}核验失败，{exc if isinstance(exc, ValueError) else '无法读取回执'}") from exc
    return process_json(proc, stage=stage)
