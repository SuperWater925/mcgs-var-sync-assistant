#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PLC -> McgsStu / McgsPro HMI 一键离线同步。

严格复用技能内组件：
  1. run.ps1 baseline / compare / apply（受限 ACE 排他事务 + 全表回读，源工程只读）
  2. 汇川支持 iFA、.inoapp 和标准 XML；Siemens 支持隔离 TIA 工程和独立符号清单
  3. scripts/native_tool.py sync-tags-offline + audit（四重字节证明 + 原生归档审计）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SKILL_ROOT = Path(__file__).resolve().parents[1]
RUN_PS1 = SKILL_ROOT / "run.ps1"
PLC_EXPORT_PY = SKILL_ROOT / "scripts" / "plc_export_tags.py"
NATIVE_TOOL_PY = SKILL_ROOT / "scripts" / "native_tool.py"
SIEMENS = "siemens-s7plus"
INOVANCE = "inovance-freetag"
SIEMENS_EXTENSIONS = {"Stu": ".MCS", "Pro": ".MCP"}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_pwsh() -> str:
    env_pwsh = os.environ.get("MCGS_PWSH")
    if env_pwsh and Path(env_pwsh).is_file():
        return env_pwsh
    found = shutil.which("pwsh") or shutil.which("powershell")
    if found:
        return found
    raise FileNotFoundError("PowerShell 5.1 or pwsh was not found.")


def run_json(cmd: list[str], step: str) -> tuple[dict[str, Any], float]:
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    dt = round(time.perf_counter() - t0, 3)
    if proc.returncode != 0:
        raise RuntimeError(
            f"{step} failed (exit={proc.returncode}):\nSTDERR:\n{proc.stderr.strip()}\nSTDOUT:\n{proc.stdout.strip()}"
        )
    text = proc.stdout.strip()
    try:
        return json.loads(text), dt
    except json.JSONDecodeError as exc:
        fb, lb = text.find("{"), text.rfind("}")
        if fb >= 0 and lb > fb:
            return json.loads(text[fb : lb + 1]), dt
        raise RuntimeError(f"{step} returned non-JSON output: {text[:1200]}") from exc


def write_receipt(path: Path, report: dict[str, Any]) -> None:
    with path.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2)
        output.write("\n")


def validate_source(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    tia_source = bool(args.tia_project or args.tia_tags_manifest)
    tia_options = (
        args.tia_plc or args.aglink_cache or args.cache_receipt or args.import_all
        or args.include_udts or args.s7plus_driver_dir or args.native_timeout is not None
        or args.s7plus_direction_policy is not None
    )
    if args.driver == INOVANCE:
        if tia_source or tia_options:
            parser.error("TIA sources and S7Plus options require --driver siemens-s7plus")
        if not args.out:
            parser.error("the following arguments are required: --out")
        args.xml_mode = args.xml_mode or "auto"
        args.bind_mode = args.bind_mode or "native-import"
        args.rw_mode = args.rw_mode or "native-rw"
        if args.ifa_tool is None:
            args.ifa_tool = os.environ.get("MCGS_IFA_TOOL", "")
        return
    if not tia_source:
        parser.error("--driver siemens-s7plus requires --tia-project or --tia-tags-manifest")
    if not args.out and not args.dry_run:
        parser.error("--out is required for a Siemens commit")
    if (
        args.gvl or args.no_inoapp or args.device_id is not None
        or args.ifa_tool is not None or args.xml_mode is not None or args.bind_mode is not None
        or args.rw_mode is not None
    ):
        parser.error("iFA, GVL and FreeTag mode options are invalid with --driver siemens-s7plus")
    if args.import_all and (args.tags_file or args.tag_prefix or args.filter or args.regex):
        parser.error("--import-all cannot be combined with a tag selection or filter")
    if args.native_timeout is not None and args.native_timeout <= 0:
        parser.error("--native-timeout must be positive")
    if not args.device_row.isascii() or not args.device_row.isdecimal():
        parser.error("--device-row must identify a nonnegative WndDevice row")
    args.device_row = str(int(args.device_row))
    from native.s7plus_aglink import TIA_PROJECT
    if args.tia_project and not TIA_PROJECT.fullmatch(Path(args.tia_project).suffix):
        parser.error("--tia-project requires a TIA project, archive or local session")


def siemens_baseline(base: dict[str, Any], source: Path, output: Path | None) -> tuple[str, str]:
    """Use the captured MCGSVER to select the family. Extensions only constrain paths."""
    from native.mcgs_family import identify_family

    family = base.get("project_family")
    if family not in SIEMENS_EXTENSIONS or identify_family(base.get("project_version")) != family:
        raise RuntimeError("Siemens baseline lacks a consistent MCGSVER family and version")
    extension = SIEMENS_EXTENSIONS[family]
    if any(p.suffix.casefold() != extension.lower() for p in (source, Path(base["snapshot"]))):
        raise RuntimeError("Siemens project family and file extension disagree")
    if output is not None and output.suffix.casefold() != extension.lower():
        raise ValueError(f"Siemens offline output must use the {extension} extension")
    return family, extension


def siemens_source(args: argparse.Namespace, work_dir: Path) -> tuple[list[str], dict[str, Any]]:
    command = []
    if args.tia_tags_manifest:
        from plc_export_tia_tags import load_manifest, require_writable_manifest, write_manifest

        source = Path(args.tia_tags_manifest).resolve(strict=True)
        target = work_dir / "02_tia_tags_manifest.json"
        source_hash = sha256_file(source)
        manifest = load_manifest(source, tia_plc=args.tia_plc)
        require_writable_manifest(manifest)
        write_manifest(target, manifest)
        if sha256_file(source) != source_hash:
            raise RuntimeError("TIA manifest changed during staging")
        command += ["--tags-manifest", str(target)]
        receipt = {
            "mode": "detached_tia_manifest",
            "source_path": str(source),
            "source_sha256": source_hash,
            "manifest_path": str(target),
            "manifest_sha256": sha256_file(target),
        }
    else:
        source = Path(args.tia_project).resolve(strict=True)
        command += ["--tia-project", str(source)]
        receipt = {"mode": "isolated_tia_project", "source_path": str(source)}
    if args.tags_file:
        from plc_export_tia_tags import read_explicit_selection
        path = Path(args.tags_file).resolve(strict=True)
        selection, digest = read_explicit_selection(path, tia_plc=args.tia_plc)
        if isinstance(selection, dict):
            from native_tool import check_s7plus_manifest_source
            if args.tia_tags_manifest and selection != manifest:
                raise ValueError("Conflicting Siemens manifests: use a plain path list with --tia-tags-manifest")
            receipt["selection_attestation"] = check_s7plus_manifest_source(
                selection, args.cache_receipt, args.tia_project, args.aglink_cache)
        receipt.update(selection_path=str(path), selection_sha256=digest)
        command += ["--tags-file", str(path)]
    if args.tia_plc:
        command += (["--tia-plc=" + args.tia_plc] if args.tia_plc.startswith("-") else ["--tia-plc", args.tia_plc])
    for option, value in (
        ("--aglink-cache", args.aglink_cache),
        ("--cache-receipt", args.cache_receipt),
        ("--s7plus-driver-dir", args.s7plus_driver_dir),
    ):
        if value:
            command += [option, str(Path(value).resolve(strict=True))]
    if args.native_timeout is not None:
        command += ["--native-timeout", str(args.native_timeout)]
    if args.import_all:
        command.append("--import-all")
    if args.include_udts:
        command.append("--include-udts")
    if args.s7plus_direction_policy is not None:
        command += ["--s7plus-direction-policy", args.s7plus_direction_policy]
    return command, receipt


def siemens_expected_delta(
    manifest_path: Path, device_row: str, input_sha256: str
) -> dict[tuple[str, str, str], tuple[str, str]]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    if manifest["input_sha256"] != input_sha256:
        raise RuntimeError("Siemens patch was prepared from a different HMI snapshot")
    allowed = {("System", "ObjData", "lbContext"), ("WndDevice", device_row, "lbObjects")}
    expected = {}
    patch_directory = manifest_path.parent.resolve()
    for operation in manifest["operations"]:
        for field, value in operation["values"].items():
            key = (operation["table"], str(operation["key"]), field)
            if operation["action"] != "update" or key not in allowed or key in expected:
                raise RuntimeError(f"Unexpected or duplicate Siemens patch field {key!r}")
            blob = (patch_directory / value["blob"]).resolve(strict=True)
            if not blob.is_relative_to(patch_directory) or sha256_file(blob) != value["sha256"]:
                raise RuntimeError(f"Siemens patch BLOB fingerprint does not match {key!r}")
            expected[key] = (operation["before"][field], f"binary:{blob.stat().st_size}:{value['sha256']}")
    return expected


def verify_stu_plan(plan: dict[str, Any]) -> None:
    """Bind an append-only plan to one physical leaf before applying its patch."""
    required = ("before_roundtrip_exact", "after_roundtrip_exact", "inverse_exact",
                "tail_preserved", "protected_device_fields_exact", "existing_channel_and_objdata_records_exact")
    if plan.get("retired_channels") != []:
        raise RuntimeError(f"Stu ADD requires zero retired_channels: {plan.get('retired_channels')!r}")
    path, indices = plan.get("device_path"), plan.get("device_indices")
    if (not isinstance(path, list) or not path or not all(isinstance(p, str) and p for p in path)
            or path[-1] != plan.get("device_name") or not plan.get("ui_path") or not plan.get("driver_name")
            or not isinstance(indices, list) or len(indices) != 1 or type(indices[0]) is not int or indices[0] < 0
            or not isinstance(plan.get("proofs"), dict)
            or any(plan["proofs"].get(key) is not True for key in required)):
        raise RuntimeError("Stu Siemens target identity or preservation proof is incomplete")
    before, after = plan.get("before_stats"), plan.get("after_stats")
    added, allocated, reused = (plan.get(k) for k in (
        "added_channel_count", "allocated_object_count", "reused_object_count"))
    if (not isinstance(before, dict) or not isinstance(after, dict)
            or any(type(n) is not int or n < 0 for n in (added, allocated, reused, before.get("channels"),
                   after.get("channels"), plan.get("before_obj_count"), plan.get("after_obj_count")))
            or allocated + reused != added
            or before["channels"] + added != after["channels"]
            or plan["before_obj_count"] + allocated != plan["after_obj_count"]):
        raise RuntimeError("Stu Siemens additive channel or ObjData counts disagree")


def verify_stu_patch(plan, delta, row, device_name):
    verify_stu_plan(plan)
    if device_name and device_name.casefold() not in (
            plan["device_name"].casefold(), "/".join(plan["device_path"]).casefold()):
        raise RuntimeError("Stu Siemens patch differs from the requested device")
    wd = ("WndDevice", row, "lbObjects")
    od = ("System", "ObjData", "lbContext")
    # A refresh may change just the symbol cache. Shared bindings need no
    # ObjData write unless at least one new variable was allocated.
    if ((plan["added_channel_count"] and wd not in delta)
            or (od in delta) != bool(plan["allocated_object_count"])
            or any(delta[key][1].rsplit(":", 1)[-1] != plan.get(digest)
                   for key, digest in ((wd, "wnddevice_sha256"), (od, "objdata_sha256")) if key in delta)):
        raise RuntimeError("Stu Siemens patch BLOBs disagree with the additive plan")


def verify_staged_tia_manifest(source: dict[str, Any]) -> None:
    from plc_export_tia_tags import read_json, require_writable_manifest

    if "selection_path" in source and sha256_file(Path(source["selection_path"])) != source["selection_sha256"]:
        raise RuntimeError("Siemens selection changed after staging")
    if "manifest_path" not in source:
        return
    staged = Path(source["manifest_path"])
    if (sha256_file(Path(source["source_path"])) != source["source_sha256"]
            or sha256_file(staged) != source["manifest_sha256"]):
        raise RuntimeError("TIA manifest changed after staging")
    require_writable_manifest(read_json(staged))


def verify_pro_plan(plan: dict[str, Any]) -> None:
    """Require reversible typed evidence before issuing any ACE request."""
    required = ("before_roundtrip_exact", "after_roundtrip_exact", "inverse_exact",
                "tail_preserved", "protected_device_fields_exact", "existing_channel_and_objdata_records_exact")
    if any(plan.get("proofs", {}).get(name) is not True for name in required):
        raise RuntimeError("Pro Siemens patch lacks complete round-trip and preservation proofs")
    before, after = plan["before_stats"], plan["after_stats"]
    identity = ("device_name", "driver_name", "ui_path", "device_path", "device_indices", "status_object_id")
    if (any(key not in before or before[key] != after.get(key) for key in identity)
            or not after.get("device_path") or not after.get("device_indices")
            or before.get("device_uid") != after.get("device_uid")
            or any(item.get("project_family") != "Pro" or item.get("native_class") != "CDevDll"
                   or item.get("roundtrip_equal") is not True or not item.get("bindings_sha256")
                   or item.get("scalar_indices_checked") != item.get("channel_count")
                   for item in (before, after))):
        raise RuntimeError("Pro Siemens target identity or typed candidate proof is inconsistent")
    added = plan["added_channel_count"]
    if plan.get("retired_channels") or plan.get("retired_bound_count"):
        raise RuntimeError(f"Pro ADD cannot remove unapproved channels: {plan.get('retired_channels')!r}")
    if (plan["allocated_object_count"] + plan.get("reused_object_count", 0) != added
            or before["channel_count"] + added != after["channel_count"]
            or before["bound_objects_checked"] + added != after["bound_objects_checked"]
            or before["status_binding_checked"] != after["status_binding_checked"]
            or plan["before_obj_count"] + plan["allocated_object_count"] != plan["after_obj_count"]):
        raise RuntimeError("Pro Siemens channel, binding or object totals differ from the plan")
    from native_tool import check_pro_patch_directions
    try:
        check_pro_patch_directions(plan)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc


def publish_siemens_candidate(candidate: Path, output: Path, expected_sha: str) -> None:
    """Publish a verified sibling copy without overwriting a racing destination."""
    if sha256_file(candidate) != expected_sha:
        raise RuntimeError("Siemens candidate changed before publication")
    if os.name == "nt":
        candidate.rename(output)  # Windows rename refuses an existing destination.
    else:
        os.link(candidate, output)
        candidate.unlink()
    if sha256_file(output) != expected_sha:
        raise RuntimeError("Published Siemens copy differs from its verified candidate")


def verify_siemens_commit(
    *,
    expected: dict[tuple[str, str, str], tuple[str, str]],
    device_row: str,
    apply: dict[str, Any],
    audit: dict[str, Any],
    compare: dict[str, Any],
    input_sha256: str,
    output_sha256: str,
    plan: dict[str, Any] | None = None,
) -> None:
    hits = [item for item in audit.get("s7plus_devices_checked") or []
            if str(item.get("row_key")) == device_row]
    if plan is not None and plan.get("project_family") == "Stu":
        verify_stu_plan(plan)
        hits = [item for item in hits if item.get("device_indices") == plan["device_indices"]]
        if len(hits) != 1:
            raise RuntimeError(f"S7Plus WndDevice row {device_row} did not independently round-trip")
        if (type(hits[0]["device_indices"][0]) is not int
                or str(plan.get("device_row")) != device_row
                or any(hits[0].get(k) != plan[k] for k in ("device_path", "device_name", "ui_path", "driver_name"))
                or hits[0].get("channel_count") != plan["after_stats"]["channels"]
                or any(hits[0].get(k) != v for k, v in plan["after_stats"].items())
                or audit.get("object_count") != plan["after_obj_count"]):
            raise RuntimeError("Stu S7Plus device identity or counts differ from the typed plan")
    if hits and plan is not None and plan.get("project_family") == "Pro":
        hits = [item for item in hits if all(item.get(k) == plan["after_stats"].get(k)
                for k in ("device_path", "device_indices", "device_uid"))]
        if not hits:
            raise RuntimeError("Pro S7Plus device identity differs from the typed plan")
    if len(hits) != 1 or hits[0].get("roundtrip_equal") is not True:
        raise RuntimeError(f"S7Plus WndDevice row {device_row} did not independently round-trip")
    if plan is not None:
        hit = hits[0]
        if (audit.get("project_family") != plan["project_family"]
                or audit.get("project_version") != plan["project_version"]
                or hit.get("project_family") != plan["project_family"]
                or hit.get("wnddevice_sha256") != plan["wnddevice_sha256"]
                or hit.get("objdata_sha256") != plan["objdata_sha256"]):
            raise RuntimeError("Siemens target family, version or read-back BLOB differs from the patch")
        if plan["project_family"] == "Pro":
            # Preserve existing unbound rows. Only the added bindings must be new.
            if (audit.get("objects_roundtrip_equal") is not True
                    or audit.get("object_count") != plan["after_obj_count"]
                    or any(key not in hit or hit[key] != value for key, value in plan["after_stats"].items())):
                raise RuntimeError("Pro Siemens target identity, indices or bindings differ from the typed plan")
    checks = ("preflight_passed", "committed", "all_unlisted_fields_unchanged",
              "all_original_rows_preserved", "all_written_values_reread_equal")
    if any(apply.get(key) is not True for key in checks):
        raise RuntimeError("Siemens ACE commit did not confirm all preservation checks")
    if (
        apply.get("input_sha256") != input_sha256 or compare.get("left_sha256") != input_sha256
        or apply.get("output_sha256") != output_sha256 or audit.get("input_sha256") != output_sha256
        or compare.get("right_sha256") != output_sha256
    ):
        raise RuntimeError("Siemens commit, audit and compare receipts disagree with the file hashes")
    changes = compare.get("changes", [])
    actual = {
        (change["table"], str(change["key"]), change["field"]): (change["before"], change["after"])
        for change in changes if change["action"] == "field_changed"
    }
    if actual != expected or len(changes) != len(expected) or compare.get("count") != len(expected):
        raise RuntimeError("Siemens independent database comparison does not match the bounded patch")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PLC -> McgsStu / McgsPro 一键离线同步（只读源工程，事务副本输出）")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--plc-project", help="汇川 iFA 工程目录或 .fasln（纯离线解析最新 .inoapp，免开 iFA）")
    src.add_argument("--inoapp", help="直接指定 .inoapp 文件（纯离线）")
    src.add_argument("--ifa-addr", help="运行中的 iFA OpenApi gRPC 地址（例如 http://localhost:9000）")
    src.add_argument("--xml", help="直接使用已有的标准 <Symbolconfiguration> XML 文件")
    src.add_argument("--tia-project", help="隔离的 TIA 工程、归档或本地会话")
    src.add_argument("--tia-tags-manifest", help="独立导出的 Siemens mcgs-plc-tags/v1 JSON 清单")

    parser.add_argument("--driver", choices=[INOVANCE, SIEMENS], default=INOVANCE)
    parser.add_argument("--ifa-tool", help="iFA接口工具.exe 路径（仅 --ifa-addr 需要）")
    parser.add_argument("--device-id", help="指定 PLC 设备 GUID（仅 --ifa-addr）")
    parser.add_argument("--no-inoapp", action="store_true", help="实时 --ifa-addr 模式禁用本地 .inoapp 补全")
    parser.add_argument("--tia-plc", help="核对所选 Siemens PLC")
    cache = parser.add_mutually_exclusive_group()
    cache.add_argument("--aglink-cache", help="已验证的 Siemens AGLINK 文件")
    cache.add_argument("--cache-receipt", help="同源 AGLINK 缓存的生成回执")
    parser.add_argument("--s7plus-driver-dir", help="Siemens 符号驱动目录，默认沿用设备 UI 路径")
    parser.add_argument("--native-timeout", type=int, help="Siemens 独立符号进程的超时秒数")
    parser.add_argument("--import-all", action="store_true", help="导入 Siemens 已核对的全部数据路径")
    parser.add_argument("--include-udts", action="store_true", help="显式包含 Siemens UDT 定义路径")
    parser.add_argument("--hmi", required=True, help="只读输入 McgsStu .MCS 或 Siemens McgsPro .MCP")
    parser.add_argument("--out", help="同家族新副本路径（Siemens 预检时可省略）")
    parser.add_argument("--work-dir", help="可选中间工作目录（默认在系统临时目录创建并在成功后保留或指定输出）")
    parser.add_argument("--device-name", help="目标设备名称或完整父子路径")
    parser.add_argument("--device-row", default="1", help="WndDevice 主键 iWndDevID（默认 1）")
    parser.add_argument("--gvl", action="append", default=[], help="按 GVL 名筛选（可重复）")
    parser.add_argument("--tag-prefix", action="append", default=[], help="按 PLC/HMI 前缀筛选（可重复）")
    parser.add_argument("--filter", action="append", default=[], help="按通配符筛选（可重复）")
    parser.add_argument("--regex", action="append", default=[], help="按正则筛选（可重复）")
    parser.add_argument("--tags-file", help="指定要导入的标签列表 JSON")
    parser.add_argument("--xml-mode", choices=["auto", "replace-tree", "incremental"])
    parser.add_argument("--bind-mode", choices=["native-import", "prebound"])
    parser.add_argument("--rw-mode", choices=["native-rw", "from-xml"])
    parser.add_argument("--s7plus-direction-policy", choices=["tia", "native"],
                        help="按 TIA 权限规划（默认）或沿用原生驱动方向，Pro 通道无独立方向字段")
    parser.add_argument("--reuse-existing-obj", action="store_true")
    parser.add_argument("--var-prefix", default="")
    parser.add_argument("--overwrite", "--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="仅预检并生成 manifest，不写入输出工程")
    args = parser.parse_args(argv)
    validate_source(parser, args)
    siemens = args.driver == SIEMENS

    t_total = time.perf_counter()
    hmi_src = Path(args.hmi).resolve(strict=True)
    # Publish to the requested directory entry, never follow an existing output link.
    hmi_out = Path(args.out).parent.resolve() / Path(args.out).name if args.out else None
    if hmi_out is not None and hmi_out.exists() and not args.overwrite:
        raise FileExistsError(f"输出工程已存在，拒绝覆盖: {hmi_out}")
    if hmi_out == hmi_src or (hmi_out and hmi_out.exists() and hmi_out.samefile(hmi_src)):
        raise ValueError("输出路径不可与输入源工程相同")

    replacing = bool(args.overwrite and hmi_out and hmi_out.exists())
    dispatcher = [resolve_pwsh(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(RUN_PS1)]
    py = sys.executable
    src_sha_before = sha256_file(hmi_src)

    temp_ctx = None
    if args.work_dir:
        work_dir = Path(args.work_dir).resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
    elif siemens:
        work_dir = Path(tempfile.mkdtemp(prefix="mcgs-s7plus-offline-"))
    else:
        temp_ctx = tempfile.TemporaryDirectory(prefix="mcgs-sync-offline-")
        work_dir = Path(temp_ctx.name)

    try:
        if siemens:
            stage_paths = (
                "01_baseline", "02_tia_tags_manifest.json", "03_patch", "04_after_export",
                "05_audit.json", "06_compare.json", "report.json", "preflight_not_written.MCS",
                "preflight_not_written.MCP", "04_candidate.json",
            )
            occupied = [name for name in stage_paths if (work_dir / name).exists()]
            if occupied and args.overwrite:
                work_dir = Path(tempfile.mkdtemp(prefix="run-", dir=work_dir))
            elif occupied:
                raise FileExistsError(f"Siemens work directory already has stage data: {', '.join(occupied)}")
        report: dict[str, Any] = {
            "ok": False,
            "mode": "offline_plc_to_hmi_sync",
            "hmi_source": str(hmi_src),
            "hmi_source_sha256": src_sha_before,
            "hmi_output": str(hmi_out) if hmi_out is not None else None,
            "stages": {},
            "source_written": False,
            "mcs_written": False,
            "native_compile_verified": False,
            "native_runtime_verified": False,
            "physically_tested": False,
        }
        if siemens:
            report["driver_family"] = SIEMENS
            report["work_directory"] = str(work_dir)

        # Stage 1: Baseline read-only snapshot & export
        base_dir = work_dir / "01_baseline"
        base_res, base_dt = run_json(
            [*dispatcher, "baseline", "-Project", str(hmi_src), "-Out", str(base_dir)],
            "baseline",
        )
        export_dir = Path(base_res["export_directory"])
        snapshot_mcs = Path(base_res["snapshot"])
        if siemens and base_res["sha256"] != src_sha_before:
            raise RuntimeError("Source HMI snapshot hash changed during baseline")
        report["stages"]["baseline"] = {
            "elapsed_s": base_dt,
            "sha256": base_res["sha256"],
            "table_count": base_res["table_count"],
        }
        if siemens:
            family, extension = siemens_baseline(base_res, hmi_src, hmi_out)
            report.update(project_family=family, project_version=base_res["project_version"])
            report["stages"]["baseline"].update(project_family=family, project_version=base_res["project_version"])

        # Stage 2: PLC symbol export (or direct XML)
        if siemens:
            siemens_args, plc_source = siemens_source(args, work_dir)
            report["stages"]["plc_export"] = plc_source
        elif args.xml:
            xml_path = Path(args.xml).resolve(strict=True)
            report["stages"]["plc_export"] = {"mode": "direct_xml", "xml_path": str(xml_path), "elapsed_s": 0.0}
        else:
            plc_dir = work_dir / "02_plc_export"
            plc_dir.mkdir(parents=True, exist_ok=True)
            xml_path = plc_dir / "plc_symbols.xml"
            manifest_path = plc_dir / "plc_tags_manifest.json"
            plc_cmd = [py, "-B", "-X", "utf8", str(PLC_EXPORT_PY), "--xml-out", str(xml_path), "--manifest-out", str(manifest_path)]
            if args.plc_project:
                plc_cmd += ["--project", str(Path(args.plc_project).resolve(strict=True))]
            elif args.inoapp:
                plc_cmd += ["--inoapp", str(Path(args.inoapp).resolve(strict=True))]
            elif args.ifa_addr:
                plc_cmd += ["--addr", args.ifa_addr]
                if args.ifa_tool:
                    plc_cmd += ["--ifa-tool", args.ifa_tool]
                if args.device_id:
                    plc_cmd += ["--device-id", args.device_id]
                if args.no_inoapp:
                    plc_cmd += ["--no-inoapp"]
            t_plc = time.perf_counter()
            proc = subprocess.run(plc_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            dt_plc = round(time.perf_counter() - t_plc, 3)
            if proc.returncode != 0 or not xml_path.is_file():
                raise RuntimeError(f"plc-export-tags failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
            report["stages"]["plc_export"] = {
                "mode": "plc_export_tags",
                "xml_path": str(xml_path),
                "manifest_path": str(manifest_path),
                "elapsed_s": dt_plc,
            }

        # Stage 3: Pure-file bounded patch generation + 4-step proof
        patch_dir = work_dir / "03_patch"
        patch_cmd = [
            py, "-B", "-X", "utf8", str(NATIVE_TOOL_PY), "sync-tags-offline",
            "--export", str(export_dir),
        ]
        if not siemens:
            patch_cmd += ["--xml", str(xml_path)]
        patch_cmd += ["--out", str(patch_dir), "--device-row", str(args.device_row)]
        if args.device_name:
            patch_cmd += (["--device-name=" + args.device_name] if args.device_name.startswith("-") else ["--device-name", args.device_name])
        if siemens:
            patch_cmd += ["--driver", SIEMENS, *siemens_args]
            if args.var_prefix:
                patch_cmd.append("--var-prefix=" + args.var_prefix)
        else:
            patch_cmd += ["--xml-mode", args.xml_mode, "--bind-mode", args.bind_mode, "--rw-mode", args.rw_mode]
        for g in args.gvl:
            patch_cmd += ["--gvl", g]
        for p in args.tag_prefix:
            patch_cmd += ["--tag-prefix", p]
        for f in args.filter:
            patch_cmd += ["--filter", f]
        for r in args.regex:
            patch_cmd += ["--regex", r]
        if args.tags_file and not siemens:
            patch_cmd += ["--tags-file", str(Path(args.tags_file).resolve(strict=True))]
        if args.reuse_existing_obj:
            patch_cmd.append("--reuse-existing-obj")

        patch_res, patch_dt = run_json(patch_cmd, "sync-tags-offline")
        report["stages"]["patch"] = {"elapsed_s": patch_dt, **patch_res}
        if siemens:
            patch_manifest = Path(patch_res["manifest"]).resolve(strict=True)
            if not patch_manifest.is_relative_to(patch_dir.resolve()):
                raise RuntimeError("Siemens patch manifest is outside its work directory")
            expected_delta = siemens_expected_delta(patch_manifest, args.device_row, src_sha_before)
            if patch_res.get("project_family") != family or patch_res.get("project_version") != report["project_version"]:
                raise RuntimeError("Siemens patch disagrees with the baseline family or version")
            if family == "Pro":
                verify_pro_plan(patch_res)
            else:
                verify_stu_patch(patch_res, expected_delta, args.device_row, args.device_name)
            verify_staged_tia_manifest(plc_source)
            if ("selection_sha256" in plc_source and
                    patch_res.get("source_file_hashes", {}).get("tags_file") != plc_source["selection_sha256"]):
                raise RuntimeError("Siemens patch does not attest the selection file")
            if (
                patch_res.get("driver_family") != SIEMENS or str(patch_res.get("device_row")) != args.device_row
                or patch_res.get("operation_count") != len(expected_delta)
                or patch_res.get("changed") != bool(expected_delta)
            ):
                raise RuntimeError("Siemens patch receipt disagrees with the source, target or manifest")

        if not patch_res.get("changed"):
            if siemens and sha256_file(hmi_src) != src_sha_before:
                raise RuntimeError("Source HMI file SHA-256 changed unexpectedly")
            report["ok"] = True
            report["status"] = "no_changes"
            report["elapsed_s"] = round(time.perf_counter() - t_total, 3)
            if siemens:
                write_receipt(work_dir / "report.json", report)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0

        # Stage 4: Bounded ACE transaction commit (or preflight)
        after_export_dir = work_dir / "04_after_export"
        target = hmi_out if hmi_out is not None else work_dir / f"preflight_not_written{extension}"
        if (replacing or siemens) and not args.dry_run:
            # Keep an unverified or failed ACE result away from the requested
            # output name. Retain its location for independent diagnosis.
            hmi_out.parent.mkdir(parents=True, exist_ok=True)
            pending = Path(tempfile.mkdtemp(prefix=".mcgs-check-", dir=hmi_out.parent))
            target = pending / ("candidate" + hmi_out.suffix)
            write_receipt(work_dir / "04_candidate.json", {"candidate": str(target), "requested": str(hmi_out)})
        apply_cmd = [
            *dispatcher, "apply",
            "-Project", str(snapshot_mcs),
            "-Manifest", str(patch_res["manifest"]),
            "-Out", str(target),
        ]
        if not args.dry_run:
            if siemens:
                verify_staged_tia_manifest(plc_source)
            apply_cmd += ["-Commit", "-ExportAfter", str(after_export_dir)]
        apply_res, apply_dt = run_json(apply_cmd, "apply")
        report["stages"]["apply"] = {"elapsed_s": apply_dt, **apply_res}
        if siemens and (
            apply_res.get("preflight_passed") is not True
            or apply_res.get("committed") is not (not args.dry_run)
        ):
            raise RuntimeError("Siemens ACE apply did not confirm the requested operation")

        # Stage 5: Independent 12-table audit + compare + source SHA invariance check
        if not args.dry_run:
            audit_res, audit_dt = run_json(
                [py, "-B", "-X", "utf8", str(NATIVE_TOOL_PY), "audit", "--export", str(after_export_dir)],
                "audit",
            )
            cmp_res, cmp_dt = run_json(
                [
                    *dispatcher, "compare",
                    "-Left", str(export_dir / "fingerprints.json"),
                    "-Right", str(after_export_dir / "fingerprints.json"),
                ],
                "compare",
            )
            report["stages"]["audit"] = {
                "elapsed_s": audit_dt,
                "supported_archives_roundtrip": audit_res.get("supported_archives_roundtrip"),
                "freetag_devices_checked": audit_res.get("freetag_devices_checked"),
            }
            report["stages"]["compare"] = {"elapsed_s": cmp_dt, "count": cmp_res.get("count"), "changes": cmp_res.get("changes")}
            if siemens:
                report["stages"]["audit"]["s7plus_devices_checked"] = audit_res.get("s7plus_devices_checked")
                write_receipt(work_dir / "05_audit.json", audit_res)
                write_receipt(work_dir / "06_compare.json", cmp_res)
            if audit_res.get("supported_archives_roundtrip") is not True:
                raise RuntimeError("Post-commit native_tool audit failed")
            if sha256_file(hmi_src) != src_sha_before:
                raise RuntimeError("Source HMI file SHA-256 changed unexpectedly")
            report["output_sha256"] = sha256_file(target)
            if siemens:
                verify_siemens_commit(
                    expected=expected_delta, device_row=args.device_row, apply=apply_res, audit=audit_res,
                    compare=cmp_res, input_sha256=src_sha_before, output_sha256=report["output_sha256"],
                    plan=patch_res,
                )
                verify_staged_tia_manifest(plc_source)
            if replacing or siemens:
                if replacing:
                    if sha256_file(target) != report["output_sha256"]:
                        raise RuntimeError("Candidate changed before publication")
                    target.replace(hmi_out)
                    if sha256_file(hmi_out) != report["output_sha256"]:
                        raise RuntimeError("Published file differs from candidate")
                else:
                    publish_siemens_candidate(target, hmi_out, report["output_sha256"])
                if not any(pending.iterdir()):
                    pending.rmdir()
        elif siemens and sha256_file(hmi_src) != src_sha_before:
            raise RuntimeError("Source HMI file SHA-256 changed unexpectedly")

        report["ok"] = True
        report["status"] = "preflight_only" if args.dry_run else "committed_and_verified"
        report["mcs_written"] = not args.dry_run and apply_res.get("committed") is True
        report["elapsed_s"] = round(time.perf_counter() - t_total, 3)
        if siemens:
            write_receipt(work_dir / "report.json", report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc), "source_written": False}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
