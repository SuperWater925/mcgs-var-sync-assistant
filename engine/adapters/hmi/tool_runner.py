"""JSON transport for isolated MCGS workers and the offline ACE tool."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from engine.bridge_paths import portable_bundle, powershell_executable
from engine.core.errors import launch_error, process_json, report_error, subprocess_error


_ACE = {"baseline": "MCGS 离线基线导出", "apply": "MCGS 离线写入", "compare": "MCGS 工程表比对"}
_WORKERS = {"mcgs_stu_cleanup.py": "Stu 离线设备与实时库核验",
            "mcgs_stu_bridge.py": "Stu S7Plus 离线处理",
            "mcgs_stu_freetag.py": "Stu FreeTag 离线处理",
            "mcgs_pro_bridge.py": "Pro 离线处理"}


def bridge_command(skill):
    """Keep the dispatcher's public argv for legacy installations and CLI review."""
    return [powershell_executable(), "-NoLogo", "-NonInteractive", "-NoProfile",
            "-File", str(skill / "run.ps1")]


def bridge_transport(argv, env):
    """Resolve the child interpreter once, before any potentially mutating call.

    A portable ZIP ships neither a nested Python/PowerShell runtime nor a vendor
    installer. Do not let run.ps1 resolve another bundle through the working
    directory, the receiver's PATH or a machine-wide installation.
    """
    if "-File" not in argv:
        return argv, None
    i = argv.index("-File") + 1
    if i + 1 >= len(argv) or Path(argv[i]).name.lower() != "run.ps1":
        return argv, None
    skill = Path(argv[i]).parent.resolve()
    args = argv[i + 1:]
    action = args[0] if args[0] in _ACE else None
    bundle = portable_bundle(skill)
    if bundle is None:
        return argv, action
    env.update(MCGS_BUNDLE_ROOT=str(bundle), MCGS_PYTHON=sys.executable, MCGS_PWSH=argv[0])
    if action:
        entry = "stu_project.ps1"
    elif (len(args) >= 4 and args[:3] == ["turnkey", "prepare-online", "--family"]
          and args[3] in ("stu", "pro")
          and "--no-download" in args):
        entry = "turnkey.py"
    elif args[:4] == ["sync-plc-online", "sync", "--family", "pro"]:
        entry = "sync_plc_to_hmi_online.py"
    else:
        raise ValueError("未支持的便携版桥接命令")
    script = skill / "scripts" / entry
    if not script.is_file() or not script.resolve().is_relative_to(skill.resolve()):
        raise ValueError(f"便携版缺少独立桥接脚本或路径超出桥接目录：{entry}")
    if action:
        # Stock Windows PowerShell 5.1 otherwise defaults to Restricted. Keep
        # signature checks for downloaded files and leave machine policy intact.
        return [*argv[:i - 1], "-ExecutionPolicy", "RemoteSigned", "-File", str(script), *args], action
    # Both -I and the embedded Python ._pth file exclude script siblings.
    return [sys.executable, "-I", "-B", "-X", "utf8", "-c",
            "import runpy,sys,pathlib;sys.argv=sys.argv[1:];"
            "sys.path.insert(0,str(pathlib.Path(sys.argv[0]).parent));"
            "runpy.run_path(sys.argv[0],run_name='__main__')", str(script), *args[1:]], None


def _read_report(path, action, argv):
    """Do not follow a returned path outside this invocation's expected outputs."""
    if not path.is_file() or path.is_symlink():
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
        if not isinstance(data.get(key), str) or Path(data[key]).resolve() != expected.resolve():
            raise ValueError(f"回执路径与本次请求不一致（{key}）")

    project, out = arg("-Project"), arg("-Out")
    check("input", project)
    if action == "baseline":
        snapshot = out / ("project" + project.suffix)
        check("snapshot", snapshot)
        if not snapshot.is_file() or not snapshot.resolve().is_relative_to(out.resolve()):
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
        if not artifact.is_file() or not artifact.resolve().is_relative_to(export.resolve()):
            raise ValueError(f"缺少独立导出文件 {name}")
    return data


def run_json(command, *, cwd, payload=None):
    argv = list(map(str, command))
    work = Path(cwd).resolve()
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", TEMP=str(work), TMP=str(work))
    argv, action = bridge_transport(argv, env)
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
                              env=env)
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
