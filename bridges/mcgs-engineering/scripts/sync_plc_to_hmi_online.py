#!/usr/bin/env python3
"""McgsStu / McgsPro 在线原生同步。Pro 通过独立 scope 和 Root85 分支执行 S7Plus。

串联能力：
1. plc_export_tags.py（支持纯离线 --plc-project / --inoapp / --plcopen、实时 --ifa-addr 或直接 --xml）
2. 既有热挂载连接（run.ps1 turnkey prepare-online --family stu 生成的 connection.json）
3. 原生在线命令链：capabilities -> device-catalog -> device-freetag-import -> compile(F4) -> project-save -> 全量回读核验
4. 可选 activate-engine 子命令，支持在隔离桥接会话中通过 select_engine.py 原子切换自定义候选引擎。
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path, PureWindowsPath
import re
import shutil
import tempfile
import subprocess
import sys
import uuid

from native.s7plus_aglink import TIA_PROJECT, tia_major
from stu_native_client import (
    DEVICE_S7PLUS_IMPORT_COMMAND,
    DEVICE_S7PLUS_PLAN_COMMAND,
    s7plus_plan_counts_match,
    validate_device_s7plus_options,
)


SKILL_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PLC_EXPORT_SCRIPT = SKILL_ROOT / "scripts" / "plc_export_tags.py"
DEFAULT_LOCATE_PY = SKILL_ROOT / "assets" / "stu-native" / "profile" / "locate.py"

ENGINE_FAMILY = "McgsStu"
PORTABLE_CONTRACT = "mcgs-portable-engine/v1"
BINDING_SCHEMA = "mcgs-portable-engine-binding/v1"

READ_OPS = {"inspect", "capabilities", "page-catalog", "data-catalog", "device-catalog", DEVICE_S7PLUS_PLAN_COMMAND}
WRITE_OPS = {"data-create-batch", "device-freetag-import", "project-save", DEVICE_S7PLUS_IMPORT_COMMAND}
S7PLUS_DRIVER = "siemens-s7plus"

S7PLUS_OPS = {DEVICE_S7PLUS_PLAN_COMMAND, DEVICE_S7PLUS_IMPORT_COMMAND}
SUPPORTED_OPS = READ_OPS | WRITE_OPS | {"compile"}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def encode_json(data: object) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def read_json(path: Path) -> dict:
    obj = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(obj, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return obj


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encode_json(data))


def run_subprocess_json(cmd: list[str], cwd: Path | None = None) -> dict:
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, encoding="utf-8", errors="replace")
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed (exit={proc.returncode}): {' '.join(cmd)}\nSTDOUT: {stdout}\nSTDERR: {stderr}")
    try:
        return json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Non-JSON output from {' '.join(cmd)}: {stdout}\nSTDERR: {stderr}") from exc


def locate_profile_for_editor(editor_exe: Path, out_profile: Path, locate_py: Path = DEFAULT_LOCATE_PY) -> Path:
    """Run dynamic RTTI + control-flow locator against the live editor executable."""
    out_profile.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(locate_py), "--editor", str(editor_exe), "--out", str(out_profile), "--overwrite"]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"locate.py failed (exit={proc.returncode}): {proc.stderr or proc.stdout}")
    return out_profile


def activate_candidate_engine(
    connection_path: Path,
    stage_dir: Path,
    out_connection_path: Path,
    engine_dll: Path,
    profile_json: Path | None = None,
    locate_live: bool = False,
    skill_root: Path = SKILL_ROOT,
) -> dict:
    """Stage & atomically hot-swap ONLY this bridge's active-engine.json to a custom candidate DLL."""
    conn = read_json(connection_path)
    if conn.get("status") != "connected":
        raise ValueError(f"Connection file is not connected: {connection_path}")

    scope_cfg_path = Path(conn["scope_config"]).resolve()
    orig_scope = read_json(scope_cfg_path)
    task_root = Path(orig_scope["task_root"]).resolve()
    runtime_root = Path(orig_scope["runtime_root"]).resolve()
    install_root = Path(orig_scope["install_root"]).resolve()
    editor_exe = Path(orig_scope.get("editor_executable", conn["target"]["editor"])).resolve()

    active_asm = Path(conn["active_engine"]["assembly"]).resolve()
    bootstrap_root = active_asm.parent.parent
    select_py = skill_root / "assets" / "pro-native-bridge" / "bootstrap" / "select_engine.py"
    if not select_py.is_file():
        raise FileNotFoundError(f"select_engine.py not found: {select_py}")

    status_info = run_subprocess_json([sys.executable, str(select_py), "--bootstrap-root", str(bootstrap_root), "--status"])
    manifest_sha = status_info["manifest_sha256"]

    stage_dir = stage_dir.resolve()
    if stage_dir.is_relative_to(runtime_root) or runtime_root.is_relative_to(stage_dir):
        raise ValueError(f"Stage directory {stage_dir} must be disjoint from runtime_root {runtime_root}")
    stage_dir.mkdir(parents=True, exist_ok=True)
    evidence_dir = stage_dir / "task-evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)

    staged_profile = evidence_dir / "stu-roles.json"
    if locate_live or profile_json is None or not profile_json.is_file():
        locate_profile_for_editor(editor_exe, staged_profile, skill_root / "assets/stu-native/profile/locate.py")
    else:
        shutil.copy2(profile_json, staged_profile)

    profile_bytes = staged_profile.read_bytes()
    profile_sha = sha256_bytes(profile_bytes)
    profile_obj = json.loads(profile_bytes.decode("utf-8-sig"))
    for cap in ("device-catalog", "data-create-batch", "device-freetag-import", "project-save"):
        state = profile_obj.get("capabilities", {}).get(cap, {}).get("state")
        if state != "verified":
            raise RuntimeError(f"Candidate role profile capability '{cap}' is not verified (state={state})")

    binding_path = stage_dir / "stu-binding.json"
    binding_obj = {
        "schema": BINDING_SCHEMA,
        "engine_contract": PORTABLE_CONTRACT,
        "family": "stu",
        "editor_executable": str(editor_exe),
        "profile_index_file": str(staged_profile),
        "profile_index_sha256": profile_sha,
    }
    binding_raw = encode_json(binding_obj)
    binding_path.write_bytes(binding_raw)
    binding_sha = sha256_bytes(binding_raw)

    nonce = uuid.uuid4().hex[:12]
    staged_dll = stage_dir / f"McgsStuCandidate.{nonce}.dll"
    staged_scope = stage_dir / f"McgsStuCandidate.{nonce}.scope.json"
    shutil.copy2(engine_dll, staged_dll)
    dll_sha = sha256_file(staged_dll)

    scope_obj = {
        "schema": 1,
        "task_root": str(task_root),
        "engineering_root": str(stage_dir),
        "runtime_root": str(runtime_root),
        "install_root": str(install_root),
        "editor_executable": str(editor_exe),
        "transport_client_file": orig_scope["transport_client_file"],
        "transport_client_sha256": orig_scope["transport_client_sha256"],
        "portable_engine_contract": PORTABLE_CONTRACT,
        "portable_binding_file": str(binding_path),
        "portable_binding_sha256": binding_sha,
    }
    scope_raw = encode_json(scope_obj)
    staged_scope.write_bytes(scope_raw)
    scope_sha = sha256_bytes(scope_raw)

    sel_result = run_subprocess_json([
        sys.executable, str(select_py),
        "--bootstrap-root", str(bootstrap_root),
        "--engine-file", str(staged_dll),
        "--engine-scope-file", str(staged_scope),
        "--engine-sha256", dll_sha,
        "--engine-scope-sha256", scope_sha,
        "--manifest-sha256", manifest_sha,
    ])

    new_active = sel_result.get("planned_selection") or sel_result.get("selection")
    deployed_dll = Path(new_active["assembly"]).resolve()
    deployed_scope = deployed_dll.with_suffix(".scope.json")

    updated_conn = dict(conn)
    updated_conn["scope_config"] = str(deployed_scope)
    updated_conn["scope_sha256"] = scope_sha
    updated_conn["active_engine"] = new_active
    updated_conn["candidate_engine_activated"] = True
    updated_conn["candidate_engine_source_dll"] = str(engine_dll.resolve())
    updated_conn["candidate_profile_sha256"] = profile_sha
    write_json(out_connection_path, updated_conn)

    return {
        "ok": True,
        "status": sel_result.get("status", "engine_selected_file_only"),
        "connection_file": str(out_connection_path.resolve()),
        "deployed_dll": str(deployed_dll),
        "deployed_scope": str(deployed_scope),
        "engine_sha256": dll_sha,
        "scope_sha256": scope_sha,
        "profile_sha256": profile_sha,
        "bootstrap_root": str(bootstrap_root),
    }


class OnlineStuBridge:
    """Thin verified transport wrapper using the skill's native_delivery_config + edit_batch_client."""

    def __init__(self, connection_path: Path, skill_root: Path = SKILL_ROOT) -> None:
        self.connection_path = connection_path.resolve()
        self.conn = read_json(self.connection_path)
        if self.conn.get("status") != "connected":
            raise ValueError(f"Connection receipt is not connected: {self.connection_path}")
        target = self.conn["target"]
        active = self.conn["active_engine"]
        self.editor = Path(target["editor"]).resolve()
        self.scope_file = Path(self.conn["scope_config"]).resolve()
        self.scope_sha = self.conn["scope_sha256"]
        self.engine_sha = active["sha256"]
        self.bootstrap_sha = active["bootstrap_scope_sha256"]
        self.process_id = int(target["pid"])
        self.thread_id = int(target["ui_thread"])
        self.creation_filetime = int(target["creation_filetime"])

        client_dir = skill_root / "assets" / "pro-native-bridge" / "client"
        if str(client_dir) not in sys.path:
            sys.path.insert(0, str(client_dir))

        for mod_name in ("edit_batch_client", "native_delivery_config"):
            if mod_name in sys.modules:
                del sys.modules[mod_name]

        import native_delivery_config  # type: ignore
        self.layout = native_delivery_config.configure(str(self.scope_file), self.scope_sha)
        if self.layout.editor_executable != self.editor:
            raise ValueError("Delivery scope editor differs from connection editor")
        import edit_batch_client  # type: ignore
        self.queue = edit_batch_client
        self.transport = edit_batch_client.load_client()

    def call(self, op: str, project: Path, options: dict | None = None, timeout: float = 120.0, request_id: str | None = None, *, attest_engine: bool = False) -> dict:
        if op not in SUPPORTED_OPS:
            raise ValueError(f"Unsupported Stu online op: {op}")
        project_abs = project.expanduser().resolve(strict=True)
        req: dict = {
            "op": op,
            "expected_project": str(project_abs),
            "expected_engine_family": ENGINE_FAMILY,
            "expected_process_id": self.process_id,
            "expected_ui_thread_id": self.thread_id,
            "expected_creation_filetime": self.creation_filetime,
        }
        if op in S7PLUS_OPS:
            options = validate_device_s7plus_options({} if options is None else options, importing=op == DEVICE_S7PLUS_IMPORT_COMMAND)
        if options is not None:
            req["options"] = options
        if attest_engine or op == DEVICE_S7PLUS_IMPORT_COMMAND:
            req["expected_engine_sha256"] = self.engine_sha
        rid = request_id or f"stu-{op}-{uuid.uuid4().hex[:16]}"
        try:
            raw = self.queue.submit(req, rid, timeout)
        except (self.transport.SubmissionError, self.transport.QueueTimeout) as exc:
            return {
                "ok": False,
                "op": op,
                "error_type": type(exc).__name__,
                "error": str(exc),
                "request_id": rid,
                "transport_state": getattr(exc, "state", None),
                "automatic_retry": False,
            }
        return self._verify_receipt(raw, op, project_abs)

    def _verify_receipt(self, receipt: dict, op: str, project: Path) -> dict:
        if receipt.get("ok") is not True:
            return receipt
        expected = {
            "op": op,
            "engine_family": ENGINE_FAMILY,
            "process_id": self.process_id,
            "thread_id": self.thread_id,
            "creation_filetime": self.creation_filetime,
            "engineering_delivery_scope_sha256": self.scope_sha,
            "bridge_bootstrap_scope_sha256": self.bootstrap_sha,
            "engine_sha256": self.engine_sha,
        }
        if op in READ_OPS:
            expected["read_only"] = True
        mismatches = [k for k, v in expected.items() if type(receipt.get(k)) is not type(v) or receipt.get(k) != v]
        for pkey in ("project_path", "application_project_path"):
            val = receipt.get(pkey)
            if not isinstance(val, str) or Path(val).resolve() != project:
                mismatches.append(pkey)
        if mismatches:
            return {
                "ok": False,
                "status": "native_receipt_identity_mismatch",
                "mismatches": mismatches,
                "request_id": receipt.get("request_id"),
                "queue_request_sha256": receipt.get("queue_request_sha256"),
                "native_receipt": receipt,
                "automatic_retry": False,
            }
        return receipt


def run_plc_export(args: argparse.Namespace, work_dir: Path) -> tuple[Path, Path | None, dict]:
    """Run scripts/plc_export_tags.py if requested, returning (xml_path, manifest_path, meta)."""
    if args.xml:
        xml_path = Path(args.xml).resolve(strict=True)
        manifest_path = Path(args.tags_manifest).resolve(strict=True) if args.tags_manifest else None
        return xml_path, manifest_path, {"source": "direct_xml", "xml_path": str(xml_path)}

    export_dir = work_dir / "01_plc_export"
    export_dir.mkdir(parents=True, exist_ok=True)
    xml_out = export_dir / "plc_symbols.xml"
    manifest_out = export_dir / "plc_tags_manifest.json"

    cmd = [sys.executable, "-B", "-X", "utf8", str(args.plc_export_script)]
    if args.ifa_addr:
        cmd += ["--addr", args.ifa_addr]
        if args.ifa_tool:
            cmd += ["--ifa-tool", args.ifa_tool]
        if args.device_id:
            cmd += ["--device-id", args.device_id]
        if args.no_inoapp:
            cmd += ["--no-inoapp"]
    elif args.plc_project:
        cmd += ["--project", str(Path(args.plc_project).resolve(strict=True))]
    elif args.inoapp:
        cmd += ["--inoapp", str(Path(args.inoapp).resolve(strict=True))]
    elif args.plcopen:
        cmd += ["--plcopen", str(Path(args.plcopen).resolve(strict=True))]
    else:
        raise ValueError("Specify one of --xml, --ifa-addr, --plc-project, --inoapp, or --plcopen")

    cmd += [
        "--xml-out", str(xml_out),
        "--manifest-out", str(manifest_out),
        "--device-prefix", args.var_prefix.rstrip("_") if args.var_prefix else args.device,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0 or not xml_out.is_file():
        raise RuntimeError(f"plc-export-tags failed (exit={proc.returncode}):\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
    return xml_out, (manifest_out if manifest_out.is_file() else None), {
        "source": "plc_export_tags",
        "command": cmd,
        "xml_path": str(xml_out),
        "manifest_path": str(manifest_out) if manifest_out.is_file() else None,
    }


def load_tag_specs(args: argparse.Namespace, manifest_path: Path | None) -> list | None:
    if args.tags:
        return [t.strip() for t in args.tags.split(",") if t.strip()]
    if args.tags_file:
        raw = json.loads(Path(args.tags_file).read_text(encoding="utf-8-sig"))
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict) and isinstance(raw.get("tags"), list):
            specs = []
            for row in raw["tags"]:
                if isinstance(row, str):
                    specs.append(row)
                elif isinstance(row, dict):
                    tag = row.get("tag") or row.get("plc_tag")
                    if not tag:
                        continue
                    spec: dict = {"tag": tag}
                    if row.get("var_name") or row.get("hmi_name"):
                        spec["var_name"] = row.get("var_name") or row.get("hmi_name")
                    if isinstance(row.get("native_type"), int):
                        spec["native_type"] = row["native_type"]
                    elif isinstance(row.get("mcgs_kind"), int):
                        spec["native_type"] = row["mcgs_kind"]
                    if row.get("comment") is not None:
                        spec["comment"] = row["comment"]
                    if row.get("unit") is not None:
                        spec["unit"] = row["unit"]
                    specs.append(spec)
            return specs
        raise ValueError(f"Unsupported tags JSON format in {args.tags_file}")
    if args.tags_manifest and not args.import_all:
        explicit_manifest = Path(args.tags_manifest).resolve(strict=True)
        raw = read_json(explicit_manifest)
        tags = raw.get("tags", [])
        specs = []
        for row in tags:
            if isinstance(row, str):
                specs.append(row)
            elif isinstance(row, dict) and (row.get("plc_tag") or row.get("tag")):
                spec = {"tag": row.get("plc_tag") or row.get("tag")}
                if row.get("hmi_name") or row.get("var_name"):
                    spec["var_name"] = row.get("hmi_name") or row.get("var_name")
                if isinstance(row.get("mcgs_kind"), int):
                    spec["native_type"] = row["mcgs_kind"]
                specs.append(spec)
        return specs
    return None


def cmd_activate_engine(args: argparse.Namespace) -> int:
    res = activate_candidate_engine(
        connection_path=Path(args.connection),
        stage_dir=Path(args.stage_dir),
        out_connection_path=Path(args.out_connection),
        engine_dll=Path(args.engine_dll),
        profile_json=None if (args.locate_live or not args.profile_json) else Path(args.profile_json),
        locate_live=args.locate_live,
        skill_root=Path(args.skill_root),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_call(args: argparse.Namespace) -> int:
    options = None
    if args.options_file:
        options = read_json(Path(args.options_file))
    elif args.options_json:
        options = json.loads(args.options_json)
    bridge = OnlineStuBridge(Path(args.connection), Path(args.skill_root))
    res = bridge.call(args.op, Path(args.project), options=options, timeout=args.timeout, request_id=args.id)
    if args.out:
        write_json(Path(args.out), res)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") is True else 1


def compile_delta(before, after):
    """Require complete F4 reports and compare diagnostic multiplicity, ignoring ordering."""
    def errors(receipt):
        entries = receipt.get("diagnostics") or ()
        return Counter(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in entries
                       if not isinstance(row, dict) or str(row.get("severity", "")).strip().casefold()
                       not in ("warning", "info", "警告", "提示", "信息"))

    for receipt in (before, after):
        count = receipt.get("errors")
        complete = type(count) is int and count >= 0 and receipt.get("ok") is True
        # OriginalCheck only sets native_compile_verified when there are zero errors.
        # A non-clean but fully executed F4 can still prove the diagnostic delta.
        if complete and count:
            complete = ((receipt.get("native_compile_executed") is True or
                         receipt.get("native_compile_verified") is True)
                        and isinstance(receipt.get("diagnostics"), list)
                        and sum(errors(receipt).values()) == count)
        elif complete:
            complete = receipt.get("native_compile_verified") is True
        if not complete:
            raise RuntimeError("F4 verification incomplete: " + str(receipt.get("error") or count))
    if after["errors"] > before["errors"] or (after["errors"] and errors(after) - errors(before)):
        raise RuntimeError("F4 found new errors: " + str(after.get("first_error_message") or after["errors"]))
    return {"errors_before": before["errors"], "errors_after": after["errors"], "new_errors": 0}


def _stu_device_path(value):
    path = json.loads(value)
    if (not isinstance(path, list) or not path
            or any(not isinstance(p, str) or not p.strip() or "\0" in p for p in path)):
        raise argparse.ArgumentTypeError("Expected a non-empty array of Stu device names")
    return path


def _device_matches(row, selector, full_path=None):
    if full_path is not None:
        actual = row.get("full_path")
        return (isinstance(actual, list) and bool(actual) and actual[-1] == row.get("name")
                and all(isinstance(p, str) for p in actual)
                and [p.casefold() for p in actual] == [p.casefold() for p in full_path]
                and (not selector or selector.casefold() in (actual[-1].casefold(), "/".join(actual).casefold())))
    if not selector:
        return True
    name = row.get("name", "")
    path = row.get("full_path") or row.get("path")
    if not path and row.get("parent_name"):
        path = [row["parent_name"], name]
    full = "/".join(path) if isinstance(path, (list, tuple)) else str(path or "")
    return selector.casefold() in (name.casefold(), full.casefold())


def cmd_sync(args: argparse.Namespace) -> int:
    work_dir = Path(args.out_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    report: dict = {
        "ok": False,
        "device": args.device,
        "project": str(Path(args.project).resolve()),
        "stages": {},
        "errors": [],
    }

    try:
        if any((args.tia_project is not None, args.aglink_cache, args.cache_out, args.include_udts,
                args.path_prefix, args.batch_size is not None, args.dry_run, args.resume_report,
                args.s7plus_direction_policy)):
            raise ValueError("Siemens source, filtering, batch and dry-run options require --driver siemens-s7plus")
        xml_path, manifest_path, export_meta = run_plc_export(args, work_dir)
        report["stages"]["plc_export"] = export_meta

        conn_path = Path(args.connection).resolve()
        if args.activate_candidate:
            if not args.engine_dll:
                raise ValueError("--activate-candidate requires --engine-dll")
            cand_conn = work_dir / "candidate_connection.json"
            act = activate_candidate_engine(
                connection_path=conn_path,
                stage_dir=work_dir / "candidate_engine_stage",
                out_connection_path=cand_conn,
                engine_dll=Path(args.engine_dll),
                profile_json=None if (args.locate_live or not args.profile_json) else Path(args.profile_json),
                locate_live=args.locate_live,
                skill_root=Path(args.skill_root),
            )
            report["stages"]["activate_candidate_engine"] = act
            conn_path = cand_conn

        bridge = OnlineStuBridge(conn_path, Path(args.skill_root))
        project = Path(args.project).resolve(strict=True)

        caps = bridge.call("capabilities", project, timeout=args.timeout)
        write_json(work_dir / "02_capabilities.json", caps)
        report["stages"]["capabilities"] = {
            "ok": caps.get("ok"),
            "new_features": {
                k: caps.get("features", {}).get(k, {}).get("state")
                for k in ("device-catalog", "data-create-batch", "device-freetag-import", "project-save")
            },
        }
        if caps.get("ok") is not True:
            raise RuntimeError(f"capabilities failed: {caps.get('error')}")
        for k, st in report["stages"]["capabilities"]["new_features"].items():
            if st != "located":
                raise RuntimeError(f"Required online capability '{k}' is not located (state={st})")

        query = {"include_channels": True}
        if args.device:
            query["device"] = args.device
        before_dev = bridge.call("device-catalog", project, options=query, timeout=args.timeout)
        write_json(work_dir / "03_device_catalog_before.json", before_dev)
        if before_dev.get("ok") is not True:
            raise RuntimeError(f"Pre-import device-catalog failed: {before_dev.get('error')}")
        candidates = [r for r in before_dev["devices"] if
                      (args.device and _device_matches(r, args.device))
                      or (not args.device and "freetag" in re.sub(r"[ _.-]", "", str(r.get("ui_path", "")).casefold()))]
        if len(candidates) != 1:
            raise ValueError("Specify one FreeTag device with --device")
        args.device = args.device or candidates[0]["name"]
        report["device"] = candidates[0]["name"]
        before_channels = candidates[0].get("channels", [])
        before_bindings = {c["tag_name"]: c["var_name"] for c in before_channels if c.get("var_name")}
        report["stages"]["before_device_catalog"] = {
            "channel_count": len(before_channels),
            "bound_channel_count": len(before_bindings),
            "cold_loaded": candidates[0].get("cold_loaded"),
        }

        tag_specs = load_tag_specs(args, manifest_path)
        import_opts: dict = {
            "device": args.device,
            "xml_path": str(xml_path),
            "var_prefix": args.var_prefix if args.var_prefix is not None else report["device"] + "_",
            "auto_create_variables": not args.no_auto_create_variables,
            "bind_variables": not args.no_bind_variables,
            "preserve_existing_bindings": not args.no_preserve_existing_bindings,
            "skip_existing_channels": args.skip_existing_channels,
            "save": not args.no_save,
            "compile": False,
            "allow_dirty": args.allow_dirty,
        }
        if tag_specs is not None:
            import_opts["tags"] = tag_specs
            import_opts["import_all"] = False
        else:
            import_opts["import_all"] = True

        if not args.no_compile:
            initial_compile = bridge.call("compile", project, timeout=args.timeout)
            compile_delta(initial_compile, initial_compile)
            report["stages"]["compile_before"] = initial_compile
        imp = bridge.call("device-freetag-import", project, options=import_opts, timeout=args.timeout)
        write_json(work_dir / "04_device_freetag_import.json", imp)
        report["stages"]["device_freetag_import"] = imp
        if imp.get("ok") is not True:
            raise RuntimeError(f"device-freetag-import failed at phase={imp.get('operation_phase')}: {imp.get('error')}")

        if not args.no_compile:
            comp = bridge.call("compile", project, timeout=args.timeout)
            write_json(work_dir / "05_compile.json", comp)
            report["stages"]["compile"] = {
                "ok": comp.get("ok"),
                "native_compile_verified": comp.get("native_compile_verified"),
                "errors": comp.get("errors"),
                "warnings": comp.get("warnings"),
                "first_error_object": comp.get("first_error_object"),
                "first_error_message": comp.get("first_error_message"),
            }
            report["stages"]["compile_delta"] = compile_delta(initial_compile, comp)
        if not args.no_save:
            # F4 compile resolves newly added channels' (obj_id, bound_flag=-1) in memory without always marking m_bModified;
            # persist WndDevice after compile so the saved .MCS has zero cold-reopen drift.
            save_opts = {"save_device": True} if not args.no_compile else {"force": False}
            psave = bridge.call("project-save", project, options=save_opts, timeout=args.timeout)
            write_json(work_dir / "06_project_save.json", psave)
            report["stages"]["project_save"] = psave
            if psave.get("ok") is not True:
                raise RuntimeError(f"project-save failed: {psave.get('error')}")

        after_dev = bridge.call("device-catalog", project, options={"device": args.device, "include_channels": True}, timeout=args.timeout)
        write_json(work_dir / "07_device_catalog_after.json", after_dev)
        if after_dev.get("ok") is not True:
            raise RuntimeError(f"Post-import device-catalog failed: {after_dev.get('error')}")
        matches = [row for row in after_dev["devices"] if _device_matches(row, args.device)]
        if len(matches) != 1 or matches[0]["name"] != report["device"]:
            raise RuntimeError("FreeTag target changed during import")
        after_channels = matches[0].get("channels", [])
        after_by_tag = {c["tag_name"]: c for c in after_channels}

        all_vars: dict[str, dict] = {}
        offset = 0
        while True:
            page = bridge.call("data-catalog", project, options={"offset": offset, "limit": 2048}, timeout=args.timeout)
            if page.get("ok") is not True:
                raise RuntimeError(f"Post-import data-catalog failed: {page.get('error')}")
            for rec in page.get("records", []):
                all_vars[rec["name"].casefold()] = rec
            nxt = page.get("next_offset")
            if nxt is None:
                break
            offset = int(nxt)

        missing_tags = []
        unbound_tags = []
        missing_vars = []
        broken_old_bindings = []

        if tag_specs is not None:
            for item in tag_specs:
                tname = item if isinstance(item, str) else item["tag"]
                ch = after_by_tag.get(tname)
                if ch is None:
                    missing_tags.append(tname)
                elif not args.no_bind_variables:
                    vname = ch.get("var_name", "")
                    if not vname:
                        unbound_tags.append(tname)
                    elif vname.casefold() not in all_vars:
                        missing_vars.append({"tag": tname, "var_name": vname})

        if not args.no_preserve_existing_bindings:
            for old_tag, old_var in before_bindings.items():
                ch = after_by_tag.get(old_tag)
                if ch is None or ch.get("var_name") != old_var:
                    broken_old_bindings.append({
                        "tag": old_tag,
                        "expected_var": old_var,
                        "actual_var": ch.get("var_name") if ch else None,
                    })

        readback = {
            "channels_before": len(before_channels),
            "channels_after": len(after_channels),
            "bound_channels_after": sum(1 for c in after_channels if c.get("var_name")),
            "total_variables_after": len(all_vars),
            "missing_requested_tags": missing_tags,
            "unbound_requested_tags": unbound_tags,
            "missing_bound_variables": missing_vars,
            "broken_old_bindings": broken_old_bindings,
            "readback_ok": not (missing_tags or unbound_tags or missing_vars or broken_old_bindings),
        }
        report["stages"]["readback_verify"] = readback
        if not readback["readback_ok"]:
            raise RuntimeError(f"Post-import readback verification failed: {json.dumps(readback, ensure_ascii=False)}")

        report["ok"] = True
    except Exception as exc:
        report["errors"].append(str(exc))

    report_path = work_dir / "online_sync_report.json"
    write_json(report_path, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1



def tia_source_hashes(project: Path) -> dict[str, str]:
    if not project.is_file() or not TIA_PROJECT.fullmatch(project.suffix):
        raise ValueError("Provide a TIA project, archive or local session")
    system = project.parent / "System"
    files = [project]
    if not project.suffix.casefold().startswith(".zap"):
        files += sorted(p for p in system.glob("PEData*") if p.is_file() and p.suffix.casefold() in (".idx", ".plf"))
    return {path.relative_to(project.parent).as_posix(): sha256_file(path) for path in files}


def latest_tia_snapshot() -> tuple[Path, Path]:
    root = Path(os.environ.get("MCGS_TIA_SNAPSHOT_ROOT") or (Path.cwd() / "local-artifacts")).expanduser().resolve()
    snapshots = []
    for evidence in root.rglob("snapshot_evidence.json"):
        try:
            receipt = read_json(evidence)
            if not all(receipt[key] is True for key in (
                "source_tree_file_identity_length_and_last_write_unchanged",
                "source_before_snapshot_destination_and_source_after_hashes_identical",
            )):
                continue
            def marker(prefix):
                hits = {v for k, v in receipt.items() if isinstance(v, str) and
                        re.fullmatch(prefix + r"_(?:project|file|(?:ap|als|ams|zap)\d+(?:_\d+)?)", k, re.I)}
                if len(hits) != 1:
                    raise ValueError("Ambiguous TIA marker")
                return Path(hits.pop())
            snapshot = marker("snapshot").resolve(strict=True)
            source = marker("source").resolve()
            if not snapshot.is_relative_to(evidence.parent.resolve()) or snapshot == source:
                continue
            recorded = receipt["engineering_save_markers"]
            actual = tia_source_hashes(snapshot)
            if snapshot.name not in recorded or any(actual.get(name) != row["sha256_copy"]
                                                    for name, row in recorded.items()):
                continue
            timestamp = datetime.fromisoformat(receipt["read_finished"])
            if timestamp.tzinfo is not None:
                snapshots.append((timestamp, source, snapshot, evidence))
        except (KeyError, OSError, TypeError, ValueError):
            continue
    if not snapshots:
        raise ValueError(f"No verified TIA snapshot under {root}. Set MCGS_TIA_SNAPSHOT_ROOT or give --tia-project PATH.")
    if len({item[1] for item in snapshots}) != 1:
        raise ValueError("Found snapshots of multiple TIA projects. Choose one with --tia-project PATH.")
    _, _, project, evidence = max(snapshots)
    return project, evidence


def verify_cache_output(receipt: dict, path: Path, digest: str) -> None:
    reported = receipt.get("cache_out")
    if (not isinstance(reported, str) or Path(reported).resolve() != path
            or receipt.get("cache_out_sha256") != digest or sha256_file(path) != digest):
        raise RuntimeError("The written AGLink cache differs from the native plan")


def export_verified_cache(source: Path, destination: Path, digest: str, *, overwrite=False) -> None:
    with tempfile.NamedTemporaryFile(prefix=".s7plus-", dir=destination.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            with source.open("rb") as cache:
                shutil.copyfileobj(cache, stream)
            stream.close()
            if sha256_file(staged) != digest:
                raise RuntimeError("The AGLink export differs from the verified detached cache")
            if overwrite:
                staged.replace(destination)
            elif os.name == "nt":
                staged.rename(destination)  # Windows rename fails if the destination exists.
            else:
                os.link(staged, destination)
        finally:
            stream.close()
            staged.unlink(missing_ok=True)


def prefixed_rows(plan, prefix):
    rows = []
    for item in plan["channels"]:
        row = {"tag": item["tag"]}
        if item.get("var_name"):
            row["var_name"] = ("" if item.get("existing_channel") else prefix) + item["var_name"]
        if "rw_dir" in item:
            row["rw_dir"] = item["rw_dir"]
        rows.append(row)
    return rows


def root_for_tag(tag, aliases, project_key=None):
    """Use the native owner when present. A legacy row must have one possible root."""
    if (not isinstance(aliases, dict) or not isinstance(tag, str)
            or any(not isinstance(v, str) or not v.strip() for v in (*aliases, *aliases.values()))
            or len({k.casefold() for k in aliases}) != len(aliases)
            or len({v.casefold() for v in aliases.values()}) != len(aliases)):
        raise ValueError("Invalid or ambiguous S7Plus root alias")
    hits = []
    for cpu, alias in aliases.items():
        if not tag.startswith(alias + "."):
            continue
        group, _, member = tag[len(alias) + 1:].partition(".")
        if member and group.casefold() in ("blocks", "tags", "udts"):
            hits.append(cpu)
    if project_key is not None:
        if project_key not in hits:
            raise ValueError("S7Plus row differs from its native project key")
        return project_key
    if len(hits) > 1:
        raise ValueError("Ambiguous S7Plus root alias without native project key")
    return hits[0] if hits else None


def verify_selected_root(plan, source):
    """Check the second plan against the first catalog, including cache-only requests."""
    roots = plan.get("root_aliases")
    expected = source.get("selected_project_key")
    live = plan.get("live_project_key")
    if (roots is None and not expected and not live and "selected_project_keys" not in plan
            and not any("project_key" in row for row in plan["channels"])):
        return  # Legacy Pro cache plans with no CPU selection or root evidence.
    keys = plan.get("selected_project_keys", [live] if live else [])
    owners = {root_for_tag(row.get("tag"), roots, row.get("project_key")) for row in plan["channels"]}
    lost_membership = source.get("native_project_keys") and (
        "selected_project_keys" not in plan
        or any(row.get("project_key") != expected for row in plan["channels"]))
    if (not isinstance(roots, dict) or not isinstance(keys, list)
            or any(not isinstance(k, str) or k not in roots for k in keys)
            or len(set(keys)) != len(keys) or (live is not None and keys != [live])
            or (owners and owners != set(keys)) or lost_membership
            or (expected and (keys != [expected] or roots != source.get("selected_root_aliases", roots)))):
        raise RuntimeError("S7Plus plan differs from the verified G2 PLC root selection")


def requested_root(aliases, cpu, manifest_cpu=None):
    if not (cpu or manifest_cpu):
        return None
    native = str(Path(__file__).resolve().parent / "native")
    if native not in sys.path:
        sys.path.insert(0, native)
    from mcs_device_s7plus import manifest_cpu_selector, resolve_cpu_key
    if manifest_cpu:
        # Check both identities before filtering channels, even on a first import_all plan.
        try:
            cpu = manifest_cpu_selector({"name": manifest_cpu}, cpu)
        except ValueError as exc:
            raise ValueError("Manifest CPU differs from the requested PLC") from exc
    return resolve_cpu_key(aliases, cpu)


def _check_requested_tag(row, requested, prefixes, import_all):
    tag = row["tag"]
    if (requested or prefixes or not import_all) and tag not in requested and not any(
        tag == prefix or tag.startswith(prefix + ".") for prefix in prefixes
    ):
        raise RuntimeError(f"S7Plus plan contains an unselected tag: {tag!r}")
    selection = requested.get(tag, {})
    if "var_name" in selection and selection["var_name"] != row["var_name"]:
        raise RuntimeError(f"S7Plus plan changed the requested binding for {tag!r}")
    if "rw_dir" in selection and selection["rw_dir"] != row["rw_dir"]:
        raise RuntimeError(f"S7Plus plan changed the requested read/write direction for {tag!r}")
    return selection


def check_selection_coverage(plan):
    """A dropped native row must not disappear when selectors are rewritten."""
    if plan.get("naming_conflicts", []) != [] or plan.get("unsupported_types", []) != []:
        raise ValueError("S7Plus plan has unresolved conflicts or unsupported types before selection")
    for key in ("selected_count", "requested_count"):
        if key in plan and (type(plan[key]) is not int or plan[key] != len(plan["channels"])):
            raise ValueError("Incomplete S7Plus native selection: " + key)


def narrow_plan(plan, args, source, options, importing, variables, *, pro=False):
    """Convert a detached catalog to an exact native selection, then require a second plan."""
    check_selection_coverage(plan)
    aliases = plan.get("root_aliases") or {}
    records = getattr(args, "_symbol_selection", None)
    cpu = requested_root(aliases, args.tia_plc, source.get("manifest_cpu"))
    selected = plan["channels"]
    if len({row["tag"].casefold() for row in selected}) != len(selected):
        raise ValueError("Duplicate or ambiguous native S7Plus tag")
    if cpu:
        source.update(selected_project_key=cpu, selected_root_aliases=dict(aliases))
        if any("project_key" in row for row in selected):
            if not all(row.get("project_key") for row in selected):
                raise ValueError("Incomplete native S7Plus project membership")
            source["native_project_keys"] = True
        selected = [r for r in selected if root_for_tag(r["tag"], aliases, r.get("project_key")) == cpu]
        if plan["channels"] and not selected:
            raise ValueError("Selected PLC has no matching channel in the native catalog")
    # Check the original request before replacing it with rows from the catalog.
    requested = {row["tag"]: row for row in options.get("tags", [])}
    prefixes = tuple(prefix.rstrip(".") for prefix in options.get("path_prefixes", []))
    if requested.keys() - {row["tag"] for row in selected}:
        raise ValueError("Explicit S7Plus tags missing or outside the selected PLC")
    if requested or prefixes:
        for row in selected:
            _check_requested_tag(row, requested, prefixes, options["import_all"])
    if records:
        from plc_export_tia_tags import require_writable_manifest
        require_writable_manifest({"tags": records})
        verify_explicit_selection(source, plan)
        # The first plan must already identify the cache to which the grant applies.
        # A project input can instead be pinned by its full snapshot at option loading.
        pin = source.get("manifest_cache_sha256")
        bound = (isinstance(pin, str) and re.fullmatch(r"[0-9a-f]{64}", pin) is not None
                 or source.get("manifest_source_attestation") == "manifest_snapshot_and_project"
                 and "project_file" in options and source.get("path") == options["project_file"])
        native = str(Path(__file__).resolve().parent / "native")
        if native not in sys.path:
            sys.path.insert(0, native)
        from mcs_device_s7plus import manifest_selection, _permissions, _tia_writable
        catalog = {}
        for row in selected:
            tag = row["tag"]
            alias = aliases.get(root_for_tag(tag, aliases, row.get("project_key")))
            if alias:
                parts = re.findall(r'(?:"(?:[^"]|"")*"|[^."]+)+', tag[len(alias) + 1:])
                if parts:
                    catalog[tag] = (alias, *parts)
        by_tag = {r["tag"]: r for r in selected}
        selected = []
        if pro and cpu:
            # A projected Pro tree can retain the saved, localized name of its only table.
            from pro_s7plus_payload import table_manifest
            records = table_manifest({"tags": records}, catalog)["tags"]
        for path, item in manifest_selection(records, catalog):
            row = dict(by_tag[path])
            if item.get("mcgs_kind") in (1, 2, 3) and item["mcgs_kind"] != row["native_type"]:
                raise ValueError(f"Manifest type does not match native S7Plus channel {path!r}")
            if options["bind_variables"] and not row["existing_channel"]:
                row["var_name"] = item.get("var_name") or item.get("hmi_name") or row["var_name"]
            if not bound or not _tia_writable(item, _permissions(item)):
                if item.get("rw_dir") == 1 or row.get("rw_dir") == 1:
                    raise ValueError("Write-only symbol lacks explicit TIA permission")
                row["rw_dir"] = 0
            elif item.get("rw_dir") is not None and (not args.s7plus_direction_policy or item["rw_dir"] != 2):
                row["rw_dir"] = item["rw_dir"]
            selected.append(row)
    if not selected:
        if records or options.get("tags") or options.get("path_prefixes"):
            raise ValueError("No requested S7Plus symbol survived selection")
        return False
    rows = prefixed_rows({"channels": selected}, args.var_prefix or "")
    reuse = False
    if args.reuse_existing_obj and options["bind_variables"]:
        for row, channel in zip(rows, selected, strict=True):
            prior = variables.get(row.get("var_name", "").casefold())
            if prior and not channel["existing_channel"]:
                if (prior["native_type"] != channel["native_type"] or prior.get("is_system")
                        or prior["name"].startswith("$")):
                    raise ValueError("Incompatible S7Plus variable reuse")
                row["var_name"] = prior["name"]
                reuse = True
    if not (records or cpu or args.var_prefix or reuse):
        return False
    if "cache_out" in options:
        previous = Path(options["cache_out"])
        verify_cache_output(plan, previous, plan["cache_sha256"])
        options["cache_out"] = str(Path(tempfile.mkdtemp(prefix="selection-", dir=previous.parent)) / "selected.aglink")
    for opts in (options, importing):
        opts.pop("path_prefixes", None)
        opts.update(tags=rows, import_all=False)
    return True


def verify_explicit_selection(source, plan):
    """Keep the selected file and any manifest cache pin bound through import."""
    if "selection_path" in source and sha256_file(Path(source["selection_path"])) != source["selection_sha256"]:
        raise ValueError("Siemens selection changed during planning")
    if source.get("manifest_cache_sha256") and source["manifest_cache_sha256"] != plan.get("cache_sha256"):
        raise ValueError("Siemens selection refers to a different AGLink cache")


def s7plus_options(args: argparse.Namespace, work_dir: Path) -> tuple[dict, dict, dict]:
    if (args.tia_project is not None) == (args.aglink_cache is not None):
        raise ValueError("Choose exactly one of --tia-project or --aglink-cache")
    if any((args.xml, args.ifa_addr, args.plc_project, args.inoapp, args.plcopen, args.tags,
            args.device_id, args.no_inoapp)):
        raise ValueError("Siemens sync requires a TIA project or AGLink input")
    if not (args.import_all or args.path_prefix or args.tags_file or args.tags_manifest):
        raise ValueError("Specify --import-all, --path-prefix or --tags-file")
    if args.import_all and (args.path_prefix or args.tags_file or args.tags_manifest):
        raise ValueError("Use --import-all or the explicit tag/path selection, not both")
    if args.tags_file and args.tags_manifest:
        raise ValueError("Use only one Siemens selection file")
    if args.resume_report and (not args.aglink_cache or not args.tags_file or args.path_prefix
                               or args.activate_candidate or args.no_bind_variables or args.no_auto_create_variables
                               or args.s7plus_direction_policy):
        raise ValueError("Recovery requires the original cache and exact tag list with the engine already connected")
    source_evidence = {}
    if args.tia_project is not None:
        if args.tia_project:
            source = Path(args.tia_project).expanduser().resolve(strict=True)
        else:
            source, evidence = latest_tia_snapshot()
            source_evidence["snapshot_evidence"] = str(evidence)
        source_evidence["sha256"] = tia_source_hashes(source)
        source_key = "project_file"
    else:
        source = Path(args.aglink_cache).expanduser().resolve(strict=True)
        source_evidence["sha256"] = {source.name: sha256_file(source)}
        source_key = "cache_file"
    source_evidence["path"] = str(source)
    options = {
        source_key: str(source),
        "import_all": args.import_all,
        "include_udts": args.include_udts,
        "skip_existing_channels": True,
        "auto_create_variables": not (args.no_auto_create_variables or args.no_bind_variables),
        "bind_variables": not args.no_bind_variables,
    }
    if args.device:
        options["device"] = args.device
    if getattr(args, "stu_device_path", None) is not None:
        options["full_path"] = list(args.stu_device_path)
    if args.path_prefix is not None:
        options["path_prefixes"] = args.path_prefix
    spec_file = args.tags_file or args.tags_manifest
    if spec_file:
        from plc_export_tia_tags import read_explicit_selection
        path = Path(spec_file).expanduser().resolve(strict=True)
        selected, digest = read_explicit_selection(path, tia_plc=args.tia_plc)
        source_evidence.update(selection_path=str(path), selection_sha256=digest)
        if isinstance(selected, dict):
            from native_tool import check_s7plus_manifest_source
            from mcs_device_s7plus import manifest_cpu_selector, _permissions
            if args.path_prefix:
                raise ValueError("Cannot expand a Siemens manifest selection with path prefixes")
            source_evidence["manifest_source_attestation"] = check_s7plus_manifest_source(
                selected, None, options.get("project_file"), options.get("cache_file"))
            source_evidence["manifest_cache_sha256"] = selected.get("provenance", {}).get("aglink_cache_sha256")
            source_evidence["manifest_cpu"] = manifest_cpu_selector(selected.get("plc"), args.tia_plc)
            records = []
            for item in selected["tags"]:
                flags = _permissions(item)
                if flags.get("ExternalAccessible") is not False and flags.get("ExternalVisible") is not False:
                    records.append(item)
            if not records:
                source_evidence["empty_selection"] = True
                return {}, {}, source_evidence
            # A denied row can share a native path with an apparent grant.
            # Check the full join for ambiguity before dropping denied rows.
            args._symbol_selection = selected["tags"]
            source_evidence["selected_symbol_count"] = len(records)
            options["import_all"] = True
            selected = []
        rows = []
        for item in selected:
            row = {"tag": item} if isinstance(item, str) else item
            if not isinstance(row, dict):
                raise ValueError("Invalid S7Plus selection row")
            tag = row.get("tag") or row.get("plc_tag") or row.get("path")
            name = row.get("var_name") or row.get("hmi_name")
            resolved = {"tag": tag}
            if name:
                resolved["var_name"] = name
            if row.get("rw_dir") is not None:
                resolved["rw_dir"] = row["rw_dir"]
            rows.append(resolved)
        if rows:
            options["tags"] = rows
        elif not args.path_prefix and not source_evidence.get("selected_symbol_count"):
            source_evidence["empty_selection"] = True
            return {}, {}, source_evidence
    if getattr(args, "family", None) != "pro":
        if args.allow_dirty:
            options["allow_dirty"] = True
        if args.reuse_existing_obj:
            options["reuse_existing_obj"] = True
    import_options = dict(options, save=False)
    if args.batch_size is not None:
        import_options["batch_size"] = args.batch_size
    if args.cache_out:
        destination = Path(args.cache_out).expanduser()
        cache_target = destination.parent.resolve() / destination.name
        if cache_target.exists() and args.overwrite:
            if source.samefile(cache_target):
                raise ValueError("Cache output cannot replace the input")
            source_evidence["replace_cache"] = str(cache_target)
            cache_target = Path(tempfile.mkdtemp(prefix="cache-", dir=work_dir)) / "result.aglink"
        import_options["cache_out"] = str(cache_target)
    if args.tia_project is not None and (tia_major(source) >= 21 or not args.dry_run or args.cache_out):
        stage = Path(tempfile.mkdtemp(prefix="s7plus-plan-", dir=work_dir))
        options["cache_out"] = str(stage / "planned.aglink")
    elif args.dry_run and args.cache_out:
        options["cache_out"] = import_options["cache_out"]
    return (
        validate_device_s7plus_options(options, importing=False),
        validate_device_s7plus_options(import_options, importing=True),
        source_evidence,
    )


def s7plus_device_catalog(receipt: dict, device: str, full_path=None) -> tuple[dict, list]:
    devices = receipt.get("devices")
    if not isinstance(devices, list) or any(not isinstance(row, dict) for row in devices):
        raise RuntimeError("Invalid Stu device-catalog")
    if receipt.get("device_count") != len(devices) or receipt.get("total_device_count") != len(devices):
        raise RuntimeError("Incomplete Stu device-catalog")
    def is_target(row):
        ui = row.get("ui_path")
        return (row.get("is_tag_device") is True and isinstance(ui, str)
                and re.search(r"s7[ _.-]*(?:plus|\+).*\.ui$", PureWindowsPath(ui).name, re.I))
    targets = [row for row in devices if is_target(row) and _device_matches(row, device, full_path)]
    if len(targets) != 1 or sum(_device_matches(row, device or targets[0]["name"], full_path) for row in devices) != 1:
        raise RuntimeError(f"Expected one exact Stu S7Plus device named {device!r}, found {len(targets)}")
    target = targets[0]
    for row in devices:
        if row.get("is_tag_device") is not True:
            continue
        channels = row.get("channels")
        if not isinstance(channels, list) or row.get("channel_count") != len(channels):
            raise RuntimeError(f"Incomplete channel catalog for Stu device {row.get('name')!r}")
    return target, [row for row in devices if row is not target]


def s7plus_g2_driver(receipt: dict, target: dict) -> Path | None:
    if target.get("ui_module_loaded") is True and target.get("ui_path"):
        return Path(target["ui_path"]).resolve()
    return None


def s7plus_verify_loaded_driver(plan: dict, driver: Path) -> None:
    location = plan.get("driver_location")
    image_path = location.get("image_path") if isinstance(location, dict) else None
    if (not isinstance(image_path, str) or not image_path
            or location.get("loaded_bytes_verified") is not True
            or Path(image_path).resolve() != driver):
        raise RuntimeError("S7Plus plan did not attest the loaded driver used for the direction policy")


def s7plus_data_catalog(call, phase: str) -> tuple[dict, bool]:
    offset, count, dirty = 0, None, None
    records = {}
    while True:
        receipt = call("data-catalog", f"{phase}_{offset:06}", {"offset": offset, "limit": 2048})
        page = receipt.get("records")
        total = receipt.get("data_count")
        page_dirty = receipt.get("data_module_dirty")
        if (not isinstance(page, list) or type(total) is not int or total < 0
                or type(page_dirty) is not int or page_dirty not in (0, 1)
                or receipt.get("offset") != offset or "next_offset" not in receipt
                or (count is not None and (count != total or dirty != page_dirty))):
            raise RuntimeError("Incomplete or inconsistent Stu data-catalog page")
        count, dirty = total, page_dirty
        for index, row in enumerate(page, start=offset):
            if not isinstance(row, dict):
                raise RuntimeError("Invalid Stu variable row")
            name = row.get("name")
            if (not isinstance(name, str) or not name or name.casefold() in records or row.get("index") != index
                    or type(row.get("native_id")) is not int or type(row.get("native_type")) is not int):
                raise RuntimeError(f"Invalid or ambiguous Stu variable identity at index {index}")
            records[name.casefold()] = row
        offset += len(page)
        next_offset = receipt["next_offset"]
        if next_offset is None and offset == count:
            return records, bool(dirty)
        if not page or type(next_offset) is not int or next_offset != offset or offset >= count:
            raise RuntimeError("Invalid Stu data-catalog pagination")


def s7plus_channels(device: dict) -> dict:
    channels, channel_numbers, positions = {}, set(), set()
    for offset, row in enumerate(device["channels"]):
        if not isinstance(row, dict):
            raise RuntimeError(f"Invalid S7Plus channel at vector index {offset}")
        tag, number = row.get("tag_name"), row.get("ch_index")
        position = row.get("vector_index")
        if (not isinstance(tag, str) or (not tag and number != -2) or tag in channels
                or type(number) is not int or (number != -2 and not 0 <= number <= 0x7fffffff)
                or number in channel_numbers or type(position) is not int
                or not 0 <= position <= 0x7fffffff or position in positions
                or not isinstance(row.get("var_name"), str)
                or any(type(row.get(key)) is not int for key in ("data_type", "rw_dir", "var_type"))):
            raise RuntimeError(f"Invalid or ambiguous S7Plus channel at vector index {offset}")
        channels[tag] = row
        channel_numbers.add(number)
        positions.add(position)
    return channels


def verify_s7plus_source(plan: dict, options: dict, source: dict) -> bool:
    verify_explicit_selection(source, plan)
    verify_selected_root(plan, source)
    path = Path(source["path"])
    is_project = "project_file" in options
    alias_staged = plan.get("tia_project_alias_used")
    if alias_staged is True:
        parser_count = plan.get("native_parser_records")
        cpu, roots = plan.get("live_project_key"), plan.get("root_aliases")
        selected = plan.get("selected_project_keys") or ([cpu] if cpu else [])
        if (not is_project or tia_major(path) < 21 or "cache_out" not in options
                or not isinstance(roots, dict) or not isinstance(selected, list)
                or (cpu and cpu not in selected)
                or not all(isinstance(k, str) and k.strip() and isinstance(roots.get(k), str)
                           and roots[k].strip() for k in selected)
                or type(parser_count) is not int or parser_count < int(bool(plan["channels"]))
                or not all(root_for_tag(row["tag"], roots, row.get("project_key")) in selected
                           for row in plan["channels"])):
            raise RuntimeError("S7Plus AP21 alias lacks the verified G2 PLC root or staged cache")
    elif alias_staged is not False:
        raise RuntimeError("S7Plus plan did not declare whether it staged an AP21 alias")
    actual = tia_source_hashes(path) if is_project else {path.name: sha256_file(path)}
    if source["sha256"] != actual:
        raise RuntimeError("S7Plus source changed after planning")
    if not is_project and actual[path.name] != plan["cache_sha256"]:
        raise RuntimeError("The AGLink cache file differs from the native plan")
    if "cache_out" in options:
        verify_cache_output(plan, Path(options["cache_out"]), plan["cache_sha256"])
    return alias_staged


def verify_s7plus_plan_release(receipt):
    if ("publish_cache_release_error" in receipt or "publish_detached_release_error" in receipt
            or (("publish_disposition" in receipt or "publish_detached_released" in receipt)
                and (receipt.get("publish_disposition") != "prepared"
                     or receipt.get("publish_detached_released") is not True))):
        raise RuntimeError("Stu S7Plus plan failed to release publication resources")


def s7plus_plan_rows(receipt: dict, options: dict, before: dict, before_vars: dict, placeholders=(),
                     *, require_available=True, source=None) -> dict:
    rows = receipt.get("channels")
    digest = receipt.get("cache_sha256")
    if (receipt.get("status") != "planned"
            or not s7plus_plan_counts_match(receipt, require_available=require_available)
            or receipt.get("read_only") is not True or receipt.get("write_attempted") is not False
            or receipt.get("native_result_may_be_partial") is not False
            or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
        detail = receipt.get("apply_unavailable_reason") or receipt.get("status")
        raise RuntimeError(f"Incomplete S7Plus plan, expected verified detached cache and channel rows ({detail})")
    if receipt.get("naming_conflicts") != [] or receipt.get("unsupported_types") != []:
        raise RuntimeError("S7Plus plan has unresolved conflicts or unsupported types")
    verify_selected_root(receipt, source or {})
    requested = {item["tag"]: item for item in options.get("tags", [])}
    prefixes = tuple(prefix.rstrip(".") for prefix in options.get("path_prefixes", []))
    result = {}
    created = {}
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError("Invalid S7Plus plan row")
        tag, name = row.get("tag"), row.get("var_name")
        if (not isinstance(tag, str) or not tag or tag in result or not isinstance(name, str)
                or any(type(row.get(key)) is not int for key in ("data_type", "rw_dir", "native_type"))
                or row["native_type"] not in (1, 2, 3)
                or row.get("existing_channel") is not (tag in before)
                or type(row.get("create_variable")) is not bool):
            raise RuntimeError(f"Invalid S7Plus plan identity or type for {tag!r}")
        selection = _check_requested_tag(row, requested, prefixes, options["import_all"])
        if tag in before and before[tag]["ch_index"] == -2:
            raise RuntimeError(f"S7Plus status slot cannot be imported: {tag!r}")
        preserve = tag in before and options["skip_existing_channels"]
        if tag in before and tag not in placeholders and (
            before[tag]["var_type"] != row["native_type"] or before[tag]["data_type"] != row["data_type"]
            or (before[tag]["rw_dir"] != row["rw_dir"] and (preserve or "rw_dir" not in selection))
        ):
            raise RuntimeError(f"S7Plus plan changed existing channel data type or direction for {tag!r}")
        previous = before.get(tag, {}).get("var_name", "")
        implicit_rebind = tag in before and tag not in placeholders and "var_name" not in selection
        if (preserve or implicit_rebind or not options["bind_variables"]) and name != previous:
            raise RuntimeError(f"S7Plus plan would alter the existing binding for {tag!r}")
        existing_var = before_vars.get(name.casefold())
        if name and not preserve and (name.startswith("$") or (existing_var and existing_var.get("is_system"))):
            raise RuntimeError(f"Cannot bind S7Plus channel to a system or device status variable: {name!r}")
        if options["bind_variables"] and not preserve and (
            not name or (existing_var is None and not options["auto_create_variables"])
        ):
            raise RuntimeError(f"S7Plus plan has no available binding for {tag!r}")
        if name and existing_var is not None and existing_var["native_type"] != row["native_type"]:
            raise RuntimeError(f"S7Plus plan conflicts with the variable type for {tag!r}")
        key = name.casefold()
        if key in created and created[key] != row["native_type"]:
            raise RuntimeError(f"Incompatible shared variable for {tag!r}")
        if row["create_variable"] is not bool(name and existing_var is None and key not in created):
            raise RuntimeError(f"S7Plus variable plan does not match the original variable catalog for {tag!r}")
        if row["create_variable"]:
            created[key] = row["native_type"]
        result[tag] = row
    retained_bindings = sum(bool(before[row["tag"]]["var_name"]) for row in rows
                            if options["skip_existing_channels"] and row["existing_channel"])
    if (receipt["channels_before_count"] != len(before)
            or receipt["selected_existing_bindings_preserved"] != retained_bindings):
        raise RuntimeError("S7Plus plan counts do not match the original catalogs and detailed rows")
    missing = sorted(requested.keys() - result.keys())
    if missing:
        raise RuntimeError(f"S7Plus plan omitted explicitly selected tags: {missing}")
    return result


def verify_s7plus_resume(path, project, device, source, options, caps, current_dev, current_other, current_vars):
    previous = read_json(path)
    stages = previous.get("stages", {})
    if (previous.get("ok") is not False or previous.get("driver") != S7PLUS_DRIVER
            or previous.get("device") != current_dev["name"] or previous.get("dry_run") is not False
            or not isinstance(previous.get("project"), str) or Path(previous["project"]).resolve() != project
            or stages.get("source") != source
            or any(key in stages for key in ("06_compile", "07_project_save"))):
        raise RuntimeError("Recovery report does not describe this unsaved Siemens source and project")

    host_identity = ("engine_family", "process_id", "creation_filetime", "thread_id",
                     "editor_image_sha256", "bridge_bootstrap_scope_sha256")
    prior_identity = {}

    def previous_receipt(op, name, options=None, *, ok=True):
        stage = stages.get(name, {})
        recorded = stage.get("receipt")
        target = path.parent / (name + ".json")
        if not isinstance(recorded, str) or Path(recorded).resolve() != target:
            raise RuntimeError(f"Recovery report has no exact evidence path for {name}")
        receipt = read_json(target)
        sha = receipt.get("queue_request_sha256")
        rid = receipt.get("request_id")
        if (stage.get("ok") is not ok or receipt.get("ok") is not ok or receipt.get("op") != op
                or not isinstance(rid, str) or not rid or not isinstance(sha, str)
                or re.fullmatch(r"[0-9a-f]{64}", sha) is None
                or receipt.get("queue_automatic_retry") is not False
                or any(caps.get(key) is None or receipt.get(key) != caps[key] for key in host_identity)
                or any(not isinstance(receipt.get(key), str) or Path(receipt[key]).resolve() != project
                       for key in ("project_path", "application_project_path"))):
            raise RuntimeError(f"Recovery evidence for {name} does not match the current editor or request")
        for key in ("engine_sha256", "engineering_delivery_scope_sha256"):
            value = receipt.get(key)
            if (not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None
                    or prior_identity.setdefault(key, value) != value):
                raise RuntimeError(f"Recovery receipts disagree on their original {key}")
        if op == DEVICE_S7PLUS_PLAN_COMMAND:
            verify_s7plus_plan_release(receipt)
        if not ok and stage.get("failure") != receipt:
            raise RuntimeError("Recovery report's failed result differs from the original request receipt")
        return receipt

    previous_receipt("capabilities", "01_capabilities")
    original_dev_receipt = previous_receipt("device-catalog", "02_device_catalog_before")
    original_dev, original_other = s7plus_device_catalog(original_dev_receipt, device, options.get("full_path"))
    original_vars, original_data_dirty = s7plus_data_catalog(previous_receipt, "03_data_catalog_before")
    original_plan = previous_receipt(DEVICE_S7PLUS_PLAN_COMMAND, "04_device_s7plus_plan")
    if "04b_selected_plan" in stages:
        selected_plan = previous_receipt(DEVICE_S7PLUS_PLAN_COMMAND, "04b_selected_plan")
        if (not s7plus_plan_counts_match(original_plan)
                or any(selected_plan.get(key) != original_plan.get(key) for key in
                       ("channels", "live_project_key", "selected_project_keys", "root_aliases", "cache_sha256"))):
            raise RuntimeError("Recovery selection differs from the original explicit S7Plus plan")
        original_plan = selected_plan
    failed = previous_receipt(DEVICE_S7PLUS_IMPORT_COMMAND, "05_device_s7plus_import", ok=False)
    ids = (original_plan["request_id"], failed["request_id"])
    if (original_dev_receipt.get("device_doc_dirty") != 0 or original_data_dirty
            or original_dev["channels"] or ids[0] == ids[1]
            or failed.get("status") != "native_write_indeterminate"
            or failed.get("operation_phase") != "create_channels" or failed.get("batch_index") != 0
            or failed.get("tree_published") is not True or failed.get("write_attempted") is not True
            or failed.get("native_result_may_be_partial") is not True or failed.get("bindings_verified") is not False
            or failed.get("automatic_retry") is not False or failed.get("saved") is not False
            or any(failed.get(key) is True for key in ("project_saved", "device_module_saved", "data_module_saved"))
            or failed.get("publish_disposition") != "committed" or failed.get("publish_raw_cache_verified") is not True
            or failed.get("channels_added") != 0 or not s7plus_plan_counts_match(original_plan)
            or failed.get("channels") != original_plan["channels"]
            or any(failed.get(key) != original_plan.get(key) for key in
                   ("live_project_key", "selected_project_keys", "root_aliases", "cache_sha256"))
            or original_plan.get("device") != current_dev["name"] or failed.get("device") != current_dev["name"]):
        raise RuntimeError("Recovery only accepts the verified, unsaved first-channel-batch placeholder failure")

    original_rows = list(s7plus_plan_rows(original_plan, options, {}, original_vars).values())
    requested = {row["tag"]: (row.get("var_name"), row.get("rw_dir")) for row in options.get("tags", [])}
    if (requested != {row["tag"]: (row["var_name"], row["rw_dir"]) for row in original_rows}
            or any(not row["create_variable"] for row in original_rows)
            or list(source["sha256"].values()) != [original_plan["cache_sha256"]]
            or failed.get("error") != "S7Plus native channel creation readback differs: " + original_rows[0]["tag"]):
        raise RuntimeError("Recovery requires the original precise channel selection, source cache, and failure")

    batch = failed.get("batch_size")
    committed = failed.get("variables_created")
    channels = current_dev["channels"]
    if (type(batch) is not int or not 1 <= batch <= 0x7fffffff
            or type(committed) is not int or committed != min(batch, len(original_rows))
            or len(channels) != committed or current_dev.get("bound_channel_count") != 0):
        raise RuntimeError("Current recovery channel/variable count is not the original partial batch")
    identity_fields = ("name", "model", "parent_name", "depth", "native_class", "ui_path")
    if (any(current_dev.get(key) != original_dev.get(key) for key in identity_fields)
            or current_other != original_other):
        raise RuntimeError("Device identity or an unrelated device changed before recovery")

    for i, (actual, row) in enumerate(zip(channels, original_rows)):
        kind, tag = row["native_type"], row["tag"]
        expected = {"vector_index": i, "ch_index": i, "tag_name": tag, "var_name": "",
                    "extra_name": "", "var_type": kind, "data_type": 0, "rw_dir": kind, "comment": tag}
        if any(type(actual.get(key)) is not type(value) or actual.get(key) != value
               for key, value in expected.items()):
            raise RuntimeError(f"Current channel is not the verified recovery placeholder: {tag}")

    if (len(current_vars) != len(original_vars) + committed
            or any(current_vars.get(name) != row for name, row in original_vars.items())):
        raise RuntimeError("Original variables or the size of the partial variable catalog changed before recovery")
    first_id = max((row["native_id"] for row in original_vars.values()), default=-1) + 1
    for i, row in enumerate(original_rows[:committed]):
        name = row["var_name"]
        variable = current_vars.get(name.casefold(), {})
        expected = {"index": len(original_vars) + i, "native_id": first_id + i, "native_type": row["native_type"],
                    "name": name, "unit": "", "initial_text": "0"}
        if any(type(variable.get(key)) is not type(value) or variable.get(key) != value
               for key, value in expected.items()):
            raise RuntimeError(f"Current variable is not from the verified partial batch: {name}")

    return original_dev, original_other, original_plan, {
        "previous_report": str(path), "failed_request_id": ids[1], "failed_request_sha256": failed["queue_request_sha256"],
        "verified_placeholder_channels": committed, "verified_partial_variables": committed, "automatic_replay": False,
    }


def s7plus_channel_readback(before_dev, after_dev, plan, before_other, after_other) -> dict:
    before, after = s7plus_channels(before_dev), s7plus_channels(after_dev)
    issues = []
    expected = before.keys() | plan.keys()
    issues += [f"Missing channel: {tag}" for tag in sorted(expected - after.keys())]
    issues += [f"Unexpected channel: {tag}" for tag in sorted(after.keys() - expected)]
    for tag in expected & after.keys():
        actual = after[tag]
        prior = before.get(tag)
        intended = plan.get(tag)
        if prior is not None:
            stable = ("vector_index", "ch_index", "extra_name", "data_type", "comment")
            preserve = intended is None or prior["ch_index"] == -2
            if preserve:
                stable += ("rw_dir",)
            if any(prior.get(key) != actual.get(key) for key in stable):
                issues.append(f"Existing channel metadata or index changed: {tag}")
            if prior["var_type"] != actual["var_type"] or (preserve and prior["var_name"] != actual["var_name"]):
                issues.append(f"Existing channel binding changed: {tag}")
        if intended is not None:
            if (actual["var_type"] != intended["native_type"]
                    or any(intended[key] != actual[key] for key in ("data_type", "rw_dir", "var_name"))):
                issues.append(f"Channel type, direction or binding does not match plan: {tag}")
    stable_device = ("name", "model", "parent_name", "full_path", "depth", "native_class", "ui_path", "channels")
    if any(before_dev.get(key) != after_dev.get(key) for key in stable_device[:-1]):
        issues.append("Target device identity changed")
    if [[row.get(key) for key in stable_device] for row in before_other] != [
        [row.get(key) for key in stable_device] for row in after_other
    ]:
        issues.append("Unrelated device identity or channels changed")
    return {
        "channels_before": len(before), "channels_after": len(after), "planned_channels": len(plan),
        "readback_ok": not issues, "issues": sorted(issues),
    }


def s7plus_readback(before_dev, after_dev, plan, before_vars, after_vars, before_other, after_other) -> dict:
    result = s7plus_channel_readback(before_dev, after_dev, plan, before_other, after_other)
    issues = result["issues"]
    for tag, row in plan.items():
        wanted = row["var_name"]
        variable = after_vars.get(wanted.casefold())
        if wanted and (variable is None or variable["native_type"] != row["native_type"]):
            issues.append(f"Missing bound variable or wrong variable type for {tag}: {wanted}")
    wanted_vars = {row["var_name"].casefold() for row in plan.values() if row["var_name"]}
    for name, prior in before_vars.items():
        if after_vars.get(name) != prior:
            issues.append(f"Existing variable changed or missing: {prior['name']}")
    issues += [f"Unexpected variable: {after_vars[name]['name']}"
               for name in sorted(after_vars.keys() - before_vars.keys() - wanted_vars)]
    by_id = {}
    for key, variable in after_vars.items():
        by_id.setdefault(variable["native_id"], set()).add(key)
    for name in wanted_vars & after_vars.keys():
        if len(by_id[after_vars[name]["native_id"]]) != 1:
            issues.append(f"Bound variable has an ambiguous ID: {after_vars[name]['name']}")
    result.update(variables_before=len(before_vars), variables_after=len(after_vars),
                  readback_ok=not issues, issues=sorted(issues))
    return result


def cmd_s7plus_sync(args: argparse.Namespace) -> int:
    work_dir = Path(args.out_dir).expanduser().resolve()
    resume_path = Path(args.resume_report).expanduser().resolve() if args.resume_report else None
    if resume_path is not None and resume_path.parent == work_dir:
        print("Use a different output directory to preserve the original recovery report and receipts", file=sys.stderr)
        return 1
    work_dir.mkdir(parents=True, exist_ok=True)
    project = Path(args.project).expanduser().resolve()
    report = {
        "ok": False, "driver": S7PLUS_DRIVER, "device": args.device,
        "project": str(project), "dry_run": args.dry_run, "ap21_alias_staged": False, "stages": {}, "errors": [],
    }
    stages = report["stages"]
    try:
        options, import_options, source = s7plus_options(args, work_dir)
        # Recovery compares the input before planning. Derived native membership
        # belongs to the plan receipts, not to the immutable input snapshot.
        if args.tia_plc:
            source["requested_plc"] = args.tia_plc
        stages["source"] = dict(source)
        if source.get("empty_selection"):
            report.update(ok=True, status="no_changes", write_attempted=False)
            write_json(work_dir / "online_sync_report.json", report)
            print(json.dumps(report, ensure_ascii=False))
            return 0
        if not project.is_file() or project.suffix.casefold() != ".mcs":
            raise ValueError("Specify the authorized Stu .MCS target with --project")
        conn_path = Path(args.connection).resolve()
        if args.activate_candidate:
            if not args.engine_dll:
                raise ValueError("--activate-candidate requires --engine-dll")
            stages["activate_candidate_engine"] = activate_candidate_engine(
                connection_path=conn_path,
                stage_dir=work_dir / "candidate_engine_stage",
                out_connection_path=work_dir / "candidate_connection.json",
                engine_dll=Path(args.engine_dll),
                profile_json=Path(args.profile_json) if args.profile_json and not args.locate_live else None,
                locate_live=args.locate_live,
                skill_root=Path(args.skill_root),
            )
            conn_path = work_dir / "candidate_connection.json"
        bridge = OnlineStuBridge(conn_path, Path(args.skill_root))

        def call(op, evidence_name, call_options=None):
            receipt = bridge.call(op, project, options=call_options, timeout=args.timeout, attest_engine=True)
            evidence = work_dir / (evidence_name + ".json")
            write_json(evidence, receipt)
            stages[evidence_name] = {"ok": receipt.get("ok"), "status": receipt.get("status"),
                                     "operation_phase": receipt.get("operation_phase"), "receipt": str(evidence)}
            if receipt.get("ok") is not True:
                stages[evidence_name]["failure"] = receipt
                detail = receipt.get("error") or receipt.get("first_error_message") or receipt.get("status")
                raise RuntimeError(f"{op} failed at phase={receipt.get('operation_phase')}: {detail}")
            if (op in (DEVICE_S7PLUS_PLAN_COMMAND, DEVICE_S7PLUS_IMPORT_COMMAND)
                    and "full_path" in options and (receipt.get("full_path") != options["full_path"]
                                                   or receipt.get("device") != options["full_path"][-1])):
                raise RuntimeError(f"{op} returned a different Stu device path")
            if op == DEVICE_S7PLUS_PLAN_COMMAND:
                verify_s7plus_plan_release(receipt)
            return receipt

        caps = call("capabilities", "01_capabilities")
        required = ["device-catalog", "data-catalog", DEVICE_S7PLUS_PLAN_COMMAND]
        if not args.dry_run:
            required.append(DEVICE_S7PLUS_IMPORT_COMMAND)
            if not args.no_compile:
                required.append("compile")
            if not args.no_save:
                required.append("project-save")
        for op in required:
            state = caps.get("features", {}).get(op, {}).get("state")
            if state != "located":
                raise RuntimeError(f"Required online capability {op!r} is not located (state={state})")
        catalog = {"include_channels": True}
        before_dev_receipt = call("device-catalog", "02_device_catalog_before", catalog)
        before_dev, before_other = s7plus_device_catalog(before_dev_receipt, args.device, options.get("full_path"))
        report["device"] = before_dev["name"]
        args.device = options["device"] = import_options["device"] = args.device or before_dev["name"]
        if "full_path" in options:
            options["full_path"] = import_options["full_path"] = list(before_dev["full_path"])
        g2_driver = s7plus_g2_driver(before_dev_receipt, before_dev)
        native_direction = args.s7plus_direction_policy == "native"
        tags = options.get("tags", [])
        narrowed = sum(row.get("rw_dir") == 0 for row in tags)
        if native_direction and tags:
            selection = [{key: value for key, value in row.items() if key != "rw_dir" or value != 2}
                         for row in tags]
            options["tags"] = import_options["tags"] = selection
        if native_direction or g2_driver is not None:
            stages["direction_policy"] = {
                "policy": "explicit_direction_preview" if narrowed else "native",
                "explicit_native_policy": native_direction,
                "driver_path": before_dev["ui_path"],
                "selectors_using_native_direction": sum(row.get("rw_dir") == 2 for row in tags) if native_direction else 0,
            }
        if g2_driver is not None:
            stages["direction_policy"]["editor_image_sha256"] = before_dev_receipt.get("editor_image_sha256")
        before_vars, data_dirty = s7plus_data_catalog(call, "03_data_catalog_before")
        before_channels = s7plus_channels(before_dev)
        if not getattr(args, "skip_existing_channels", False) and any(
            row["tag"] in before_channels and any(
                key in row and row[key] != before_channels[row["tag"]][key] for key in ("rw_dir", "var_name")
            ) for row in options.get("tags", [])
        ):
            options["skip_existing_channels"] = import_options["skip_existing_channels"] = False
        compare_dev, compare_other = before_dev, before_other
        original_plan = None
        placeholders = ()
        if resume_path is not None:
            if before_dev_receipt.get("device_doc_dirty") != 0:
                raise RuntimeError("Device document has unsaved changes outside the recoverable partial batch")
            compare_dev, compare_other, original_plan, recovery = verify_s7plus_resume(
                resume_path, project, args.device, source, options, caps, before_dev, before_other, before_vars)
            recovery["data_module_dirty_before"] = data_dirty
            stages["recovery_preimage"] = recovery
            placeholders = before_channels.keys()
            options["skip_existing_channels"] = import_options["skip_existing_channels"] = False
        plan = call(DEVICE_S7PLUS_PLAN_COMMAND, "04_device_s7plus_plan", options)
        if narrow_plan(plan, args, source, options, import_options, before_vars):
            digest = plan["cache_sha256"]
            owners = {row["tag"]: row.get("project_key") for row in plan["channels"]}
            plan = call(DEVICE_S7PLUS_PLAN_COMMAND, "04b_selected_plan", options)
            if plan.get("cache_sha256") != digest:
                raise RuntimeError("S7Plus cache changed during selection")
            if any(row["tag"] not in owners or owners[row["tag"]] != row.get("project_key")
                   for row in plan["channels"]):
                raise RuntimeError("S7Plus native PLC ownership changed during selection")
        expected = s7plus_plan_rows(plan, options, before_channels, before_vars, placeholders,
                                    require_available=not args.dry_run, source=source)
        if plan.get("driver_location") and (native_direction or g2_driver is not None):
            s7plus_verify_loaded_driver(plan, Path(before_dev["ui_path"]).resolve())
        if original_plan is not None:
            fields = ("tag", "project_key", "var_name", "native_type", "data_type", "rw_dir")
            expected_rows = [tuple(row.get(key) for key in fields) for row in original_plan["channels"]]
            if ([tuple(row.get(key) for key in fields) for row in expected.values()] != expected_rows
                    or any(plan.get(key) != original_plan.get(key)
                           for key in ("live_project_key", "selected_project_keys", "root_aliases", "cache_sha256"))):
                raise RuntimeError("Recovery re-plan differs from the original approved selection")
        report["ap21_alias_staged"] = verify_s7plus_source(plan, options, source)
        stages["04_device_s7plus_plan"].update(
            ap21_alias_staged=report["ap21_alias_staged"],
            live_project_key=plan.get("live_project_key"),
            cache_sha256=plan["cache_sha256"],
        )
        if args.dry_run and args.cache_out:
            if args.tia_project is not None:
                export_verified_cache(Path(options["cache_out"]), Path(import_options["cache_out"]), plan["cache_sha256"])
            stages["cache_out"] = {"path": import_options["cache_out"], "sha256": plan["cache_sha256"]}
        if not args.dry_run and not expected:
            report.update(status="no_changes", write_attempted=False)
        if not args.dry_run and expected:
            if not args.allow_dirty and (before_dev_receipt.get("device_doc_dirty") != 0 or (data_dirty and original_plan is None)):
                raise RuntimeError("Stu device or data module already has unsaved changes")
            if "project_file" in options:
                import_options.pop("project_file")
                import_options["cache_file"] = options["cache_out"]
            if not args.no_compile:
                initial_compile = call("compile", "04c_compile_before")
                compile_delta(initial_compile, initial_compile)
                stages["04c_compile_before"] = initial_compile
            verify_explicit_selection(source, plan)
            applied = call(DEVICE_S7PLUS_IMPORT_COMMAND, "05_device_s7plus_import", import_options)
            if (applied.get("status") != "imported_unsaved" or not s7plus_plan_counts_match(applied)
                    or applied.get("saved") is not False or applied.get("native_result_may_be_partial") is not False
                    or applied.get("read_only") is not False or applied.get("write_attempted") is not True
                    or applied.get("bindings_verified") is not True or applied.get("tree_published") is not True
                    or any(applied.get(key) is True for key in ("project_saved", "device_module_saved", "data_module_saved"))):
                stages["05_device_s7plus_import"]["failure"] = applied
                raise RuntimeError("S7Plus did not report a complete unsaved import")
            stages["05_device_s7plus_import"].update(
                ap21_alias_staged=report["ap21_alias_staged"], source_cache_sha256=plan["cache_sha256"],
            )
            if (applied.get("cache_sha256") != plan["cache_sha256"] or applied.get("tia_project_alias_used") is not False
                    or any(applied.get(key) != plan.get(key) for key in (
                        "root_aliases", "live_project_key", "selected_project_keys", "channels", "channels_before_count",
                        "selected_existing_bindings_preserved", "existing_channels_preserved"))
                    or type(applied.get("channels_added")) is not int
                    or applied["channels_added"] != plan["planned_channels_added"]
                    or type(applied.get("batch_size")) is not int
                    or applied["batch_size"] != import_options["batch_size"]
                    or type(applied.get("variables_created")) is not int
                    or applied["variables_created"] != plan["planned_variables_created"]
                    or type(applied.get("channels_after_count")) is not int
                    or applied["channels_after_count"] != len(before_channels) + applied["channels_added"]
                    or type(applied.get("bound_channels_after_count")) is not int
                    or applied["bound_channels_after_count"] != (
                        sum(bool(row["var_name"]) for row in expected.values()) +
                        sum(bool(row["var_name"]) for tag, row in before_channels.items() if tag not in expected))):
                stages["05_device_s7plus_import"]["failure"] = applied
                raise RuntimeError("The completed unsaved import differs from the native plan")
            if args.cache_out:
                verify_cache_output(applied, Path(import_options["cache_out"]), plan["cache_sha256"])
                stages["cache_out"] = {"path": import_options["cache_out"], "sha256": plan["cache_sha256"]}
            if not args.no_compile:
                compiled = call("compile", "06_compile")
                stages["06_compile"] = compiled
                stages["compile_delta"] = compile_delta(initial_compile, compiled)
                report["native_compile_verified"] = compiled.get("native_compile_verified") is True
            else:
                report["native_compile_verified"] = False
            before_save_dev, before_save_other = s7plus_device_catalog(
                call("device-catalog", "06b_device_catalog_before_save", catalog), args.device, options.get("full_path"))
            before_save = s7plus_channel_readback(compare_dev, before_save_dev, expected, compare_other, before_save_other)
            stages["before_save_readback_verify"] = before_save
            if not before_save["readback_ok"]:
                raise RuntimeError("S7Plus channel readback after F4 did not match the plan; project was not saved")
            create = original_plan is not None or any(row["create_variable"] for row in expected.values())
            if args.no_save:
                report.update(saved=False, status="imported_unsaved")
            else:
                save = call("project-save", "07_project_save", {"save_device": True, "save_data": create})
                if (save.get("project_saved") is not True or save.get("device_module_saved") is not True
                        or create and save.get("data_module_saved") is not True
                        or any(save.get(key) is not False for key in ("device_dirty_after", "data_dirty_after", "root_dirty_after"))):
                    stages["07_project_save"]["failure"] = save
                    raise RuntimeError("Stu did not verify the expected project/module saves and clean dirty flags")
            after_dev, after_other = s7plus_device_catalog(
                call("device-catalog", "08_device_catalog_after", catalog), args.device, options.get("full_path"))
            after_vars, _ = s7plus_data_catalog(call, "09_data_catalog_after")
            result = s7plus_readback(compare_dev, after_dev, expected, before_vars, after_vars, compare_other, after_other)
            stages["readback_verify"] = result
            if not result["readback_ok"]:
                raise RuntimeError("S7Plus channel and variable readback did not match the plan")
        if source.get("replace_cache") and "cache_out" in stages:
            destination = Path(source["replace_cache"])
            export_verified_cache(Path(stages["cache_out"]["path"]), destination, plan["cache_sha256"], overwrite=True)
            stages["cache_out"]["path"] = str(destination)
        report["ok"] = True
    except Exception as exc:
        report["errors"].append(str(exc))
    write_json(work_dir / "online_sync_report.json", report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="McgsStu / McgsPro 在线原生自动导入客户端")
    parser.add_argument("--skill-root", default=str(SKILL_ROOT), help="mcgs-engineering 技能根目录")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_act = sub.add_parser("activate-engine", help="在隔离桥接会话中热切换至自定义候选 McgsStuBusinessEngine.dll")
    p_act.add_argument("--connection", required=True, help="prepare-online 生成的连接 JSON")
    p_act.add_argument("--stage-dir", required=True, help="隔离的候选引擎 staging 目录（需与 runtime_root 互不包含）")
    p_act.add_argument("--out-connection", required=True, help="输出更新后的候选连接 JSON")
    p_act.add_argument("--engine-dll", required=True, help="候选 McgsStuBusinessEngine.dll 路径")
    p_act.add_argument("--profile-json", help="可选预生成的 located_profile.json")
    p_act.add_argument("--locate-live", action="store_true", help="对目标 McgsSetStu.exe 现场运行 locate.py")
    p_act.set_defaults(func=cmd_activate_engine)

    p_call = sub.add_parser("call", help="调用单条 Stu 原生在线命令")
    p_call.add_argument("--connection", required=True, help="连接 JSON")
    p_call.add_argument("--project", required=True, help="目标 .MCS 工程绝对路径")
    p_call.add_argument("--op", required=True, choices=sorted(SUPPORTED_OPS), help="原生命令名")
    p_call.add_argument("--options-json", help="内联 JSON 参数对象")
    p_call.add_argument("--options-file", help="参数 JSON 文件路径")
    p_call.add_argument("--timeout", type=float, default=120.0, help="命令超时（秒）")
    p_call.add_argument("--id", help="可选请求 ID")
    p_call.add_argument("--out", help="可选结果保存路径")
    p_call.set_defaults(func=cmd_call)

    p_sync = sub.add_parser("sync", help="端到端自动导出/导入/保存/F4编译/回读核验")
    p_sync.add_argument("--driver", choices=("inovance-freetag", S7PLUS_DRIVER), default="inovance-freetag",
                        help="目标驱动（默认 inovance-freetag）")
    p_sync.add_argument("--family", choices=("stu", "pro"), help="按工程后缀自动识别 Stu 或 Pro")
    p_sync.add_argument("--connection", help="Stu 连接 JSON，或含 scope_config 与 scope_sha256 的 Pro 接入回执")
    p_sync.add_argument("--scope-config", help="Pro 的 .scope.json 路径")
    p_sync.add_argument("--scope-sha256", help="核验 Pro 连接配置的 SHA-256")
    p_sync.add_argument("--device-path-file", help="Pro 设备身份 JSON，含完整 path 数组和 uid")
    p_sync.add_argument("--close-reopen", action="store_true", help="Pro 保存检查后同进程关闭重开并冷回读")
    p_sync.add_argument("--prepare-empty-g2", metavar="ABSOLUTE_MCP",
                        help="仅限 Pro 零通道 G2 隔离副本。重复指定该副本绝对路径，授权先原厂保存并释放驱动前端，禁与 --dry-run 同用")
    p_sync.add_argument("--project", required=True, help="已打开的目标 .MCS 或 .MCP 隔离副本路径")
    p_sync.add_argument("--device", default="", help="目标设备名，单一匹配时自动选择")
    p_sync.add_argument("--stu-device-path", type=_stu_device_path, help="Stu S7Plus 完整设备路径，JSON 分段数组")
    p_sync.add_argument("--reuse-existing-obj", action="store_true")
    p_sync.add_argument("--overwrite", "--force", action="store_true")
    p_sync.add_argument("--out-dir", required=True, help="运行证据输出目录")
    p_sync.add_argument("--xml", help="直接指定 FreeTag XML 路径（跳过 PLC 导出）")
    p_sync.add_argument("--ifa-addr", help="连接运行中的汇川 iFA OpenApi 导出 XML")
    p_sync.add_argument("--ifa-tool", default=os.environ.get("MCGS_IFA_TOOL", ""), help="iFA接口工具.exe 路径（仅 --ifa-addr）")
    p_sync.add_argument("--device-id", help="指定 PLC 设备 GUID（仅 --ifa-addr）")
    p_sync.add_argument("--no-inoapp", action="store_true", help="实时 --ifa-addr 模式禁用本地 .inoapp 补全")
    p_sync.add_argument("--plc-project", help="解析本地 iFA 工程目录或 .fasln 导出 XML（纯离线 .inoapp）")
    p_sync.add_argument("--inoapp", help="解析本地 .inoapp 导出 XML")
    p_sync.add_argument("--plcopen", help="解析本地 PLCopen XML 导出 XML")
    p_sync.add_argument("--plc-export-script", default=str(DEFAULT_PLC_EXPORT_SCRIPT), help="plc_export_tags.py 路径")
    p_sync.add_argument("--tia-project", nargs="?", const="", metavar="AP_FILE",
                        help="Siemens TIA .ap* 完整工程中的项目文件。不带路径时选取已核验的最新只读副本")
    p_sync.add_argument("--tia-plc", "--cpu", help="目标 PLC 名称或站点/CPU")
    p_sync.add_argument("--aglink-cache", help="Siemens 原生 AGLink 缓存，和 --tia-project 互斥")
    p_sync.add_argument("--cache-out", help="Siemens 输出新 AGLink 缓存的路径")
    p_sync.add_argument("--include-udts", action="store_true", help="Siemens 包含已解析的 UDT 成员")
    p_sync.add_argument("--path-prefix", action="append", help="Siemens 按原生路径前缀过滤，可重复")
    p_sync.add_argument("--batch-size", type=int, help="Siemens 单批最多新增的通道，默认 2000，须为正整数")
    p_sync.add_argument("--dry-run", action="store_true", help="Siemens 只读目录和计划")
    p_sync.add_argument("--s7plus-direction-policy", choices=["native"],
                        help="按实际驱动计划核对方向，Stu G2 可采用已验证的冷开读写方向")
    p_sync.add_argument("--resume-report", help="核验 Siemens 首批占位通道的已知失败前像，再继续同一导入")
    p_sync.add_argument("--tags", help="逗号分隔的 PLC 标签名列表（增量导入）")
    p_sync.add_argument("--tags-file", help="标签列表 JSON（数组或 {tags:[...]}）")
    p_sync.add_argument("--tags-manifest", help="plc_tags_manifest.json 路径")
    p_sync.add_argument("--import-all", action="store_true", help="导入驱动识别出的合格叶子标签")
    p_sync.add_argument("--var-prefix", help="新建变量名前缀（默认 <device>_）")
    p_sync.add_argument("--skip-existing-channels", action="store_true", help="保留已有通道不被重建")
    p_sync.add_argument("--no-auto-create-variables", action="store_true", help="禁用自动创建缺失标量变量")
    p_sync.add_argument("--no-bind-variables", action="store_true", help="禁用自动变量绑定")
    p_sync.add_argument("--no-preserve-existing-bindings", action="store_true", help="不自动保留旧通道变量绑定")
    p_sync.add_argument("--no-save", action="store_true", help="导入后不自动落盘保存")
    p_sync.add_argument("--no-compile", action="store_true", help="跳过 F4 原厂编译校验")
    p_sync.add_argument("--allow-dirty", action="store_true", help="允许在脏工程状态下导入")
    p_sync.add_argument("--activate-candidate", action="store_true", help="热切换当前桥接会话至自定义候选 DLL")
    p_sync.add_argument("--engine-dll", help="自定义候选 McgsStuBusinessEngine.dll 路径")
    p_sync.add_argument("--profile-json", help="自定义候选 located_profile.json 路径")
    p_sync.add_argument("--locate-live", action="store_true", help="热切换时现场运行 locate.py")
    p_sync.add_argument("--timeout", type=float, default=180.0, help="单条原生命令超时（秒）")
    p_sync.set_defaults(func=cmd_sync)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.subcommand == "sync":
        suffix = Path(args.project).suffix.casefold()
        family = args.family or ("pro" if suffix == ".mcp" else "stu")
        if args.stu_device_path is not None and (family != "stu" or args.driver != S7PLUS_DRIVER):
            parser.error("--stu-device-path requires Stu S7Plus")
        if family == "pro":
            if suffix != ".mcp" or args.driver != S7PLUS_DRIVER:
                parser.error("Pro sync requires --driver siemens-s7plus and a .MCP project")
            from sync_plc_to_hmi_pro_s7plus import cmd_pro_sync
            return cmd_pro_sync(args)
        if suffix == ".mcp" or any((args.scope_config, args.scope_sha256, args.device_path_file, args.close_reopen,
                                    args.prepare_empty_g2 is not None)):
            parser.error("Use --family pro for an MCP project or Pro-specific options")
        if not args.connection:
            parser.error("Stu sync requires --connection")
        if args.driver == S7PLUS_DRIVER:
            return cmd_s7plus_sync(args)
    return args.func(args)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
