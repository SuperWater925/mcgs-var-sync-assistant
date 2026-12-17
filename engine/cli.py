"""PlcMcgsSync CLI. Native project operations and local diagnostics."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sys
import threading

if not __package__:  # Also support python engine/cli.py ...
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine.core.errors import report_error
from engine.core.mapping_rules import AliasLockTableIO
from engine.core.execution import evidence
from engine.core.orchestrator import Orchestrator
from engine.core.registry_db import RegistryDB
from engine.ir.models import BindingConfig, HMI_MODES, HMI_PLATFORMS, PLC_PLATFORMS, encode
from engine.server import DEFAULT_DB, DEFAULT_PORT, serve


def parser():
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--db", "--db-path", type=Path)
    common.add_argument("--collector", type=Path)
    root = argparse.ArgumentParser(prog="PlcMcgsSync", description=__doc__, parents=[common])
    commands = root.add_subparsers(dest="command", required=True)

    def command(name, *, binding=False, aliases=()):
        cmd = commands.add_parser(name, parents=[common], aliases=aliases)
        if binding:
            cmd.add_argument("binding", nargs="?")
            cmd.add_argument("--binding-id", "--binding")
        return cmd

    server = command("serve")
    for name in ("stu-wait", "stu-exit", "stu-exit-result", "stu-reopen", "stu-close-clean"):
        stu = command(name)
        if name != "stu-exit-result":
            stu.add_argument("--connection", required=True, type=Path)
            stu.add_argument("--project", required=True, type=Path)
            if name in ("stu-wait", "stu-exit"):
                stu.add_argument("--timeout", type=int, default=30 if name == "stu-exit" else 90)
        if name in ("stu-exit", "stu-exit-result"):
            stu.add_argument("--stu-pid", type=int, required=True)
            stu.add_argument("--creation-filetime", type=int, required=True)
    server.add_argument("--host", default="127.0.0.1")
    server.add_argument("--port", type=int, default=DEFAULT_PORT)
    server.add_argument("--allow-real-binding", dest="allow_real_bindings", action="append", default=[],
                        metavar="ID", help="兼容旧启动参数，已无需单独授权")
    drivers = command("drivers")
    inspect = command("inspect-hmi")
    for cmd in (drivers, inspect):
        cmd.add_argument("--plc-platform", help=" / ".join(PLC_PLATFORMS))
        cmd.add_argument("--hmi-platform", help=" / ".join(HMI_PLATFORMS))
    drivers.add_argument("--hmi-driver", default="auto")
    drivers.add_argument("--hmi-mode", choices=HMI_MODES, default="auto")
    project = inspect.add_mutually_exclusive_group(required=True)
    project.add_argument("project_path", nargs="?", help="离线只读探测 .MCS 或 .MCP 工程中的设备")
    project.add_argument("--hmi-project-path", "--hmi-project", "--project")
    cpus = command("inspect-plc")
    cpus.add_argument("project_path", help="只读探测 PLC 工程中的 CPU 或控制器")
    cpus.add_argument("--plc-platform", choices=PLC_PLATFORMS, help="默认按文件扩展名识别")
    cpus.add_argument("--allow-headless-open", action="store_true",
                      help="未附着到已打开工程时，允许博图无头只读探测隔离副本")
    add = command("binding-add")
    add.add_argument("--config", type=Path, help="BindingConfig JSON 文件")
    add.add_argument("--binding-id")
    add.add_argument("--name")
    add.add_argument("--plc-platform", help=" / ".join(PLC_PLATFORMS))
    add.add_argument("--plc-project-path", "--plc-project")
    add.add_argument("--plc-cpu", "--cpu", help="留空或省略时自动识别唯一 CPU")
    add.add_argument("--plc-filter", type=json.loads)
    add.add_argument("--hmi-platform", help=" / ".join(HMI_PLATFORMS))
    add.add_argument("--hmi-project-path", "--hmi-project")
    add.add_argument("--hmi-device", "--device")
    add.add_argument("--hmi-driver", help="驱动 ID，默认 auto。可通过 drivers 查询兼容性")
    add.add_argument("--hmi-mode", choices=HMI_MODES,
                     help="默认 auto。在线连接打开的工程，离线直接读写已关闭的工程")
    add.add_argument("--hmi-options", type=json.loads, help="本机 HMI 配置 JSON 对象，真实设备行使用 device_row")
    add.add_argument("--sync-policy", "--policy", choices=("option_a", "option_b"))
    add.add_argument("--s7plus-direction-policy", choices=("native", "tia"))
    add.add_argument("--auto-watch-enabled", action=argparse.BooleanOptionalAction, default=None)
    command("binding-list")
    command("binding-delete", binding=True)
    scan = command("scan", binding=True)
    scan.add_argument("--raw-root", type=Path)
    scan.add_argument("--trigger", default="manual")
    scan.add_argument("--force-full", action="store_true")
    scan.add_argument("--auto-execute-safe", action="store_true")
    apply = command("apply", binding=True)
    apply.allow_abbrev = False
    apply.add_argument("--run-id", required=True)
    apply.add_argument("--item-ids", nargs="+", help="指定确认项，省略时仅执行安全项")
    apply.add_argument("--rename-modes", type=json.loads, default={})
    apply.add_argument("--dry-run", action="store_true")
    apply.add_argument("--allow-stu-initialization", action="store_true",
                       help="仅对明确勾选的空白 G2 首次导入，授权清洁关闭工程、初始化、同会话重开、F4 和保存")
    apply.add_argument("--allow-static-cleanup", action="store_true",
                       help="允许对勾选的静态清理项复扫引用，通过检查后才可执行")
    command("adopt-baseline", binding=True).add_argument("--run-id")
    export = command("aliases", binding=True, aliases=["aliases-export"])
    export.add_argument("--output", "--out", "--file", type=Path, help="导出到新的 .csv 或 .json 文件")
    for name in ("aliases-preview", "aliases-apply"):
        cmd = command(name, binding=True)
        source = cmd.add_mutually_exclusive_group(required=True)
        source.add_argument("--file", "--input", type=Path, help="本机 CSV 或 JSON 对表文件")
        source.add_argument("--rows", "--aliases", type=json.loads, help="内联 JSON 对表数组")
        if name == "aliases-preview":
            cmd.add_argument("--output", "--out", type=Path, help="将预演结果保存为新 .json 文件")
        else:
            source.add_argument("--preview", type=json.loads, help="已预演的 JSON 对象")
            source.add_argument("--preview-file", type=Path, help="由 aliases-preview 保存的 JSON 文件")
    command("runs", binding=True)
    command("backups", binding=True)
    rollback = command("rollback", binding=True)
    rollback.add_argument("--backup-id", required=True)
    rollback.add_argument("--force", action="store_true", help="确认备份当前工程后强制恢复指定快照")
    rollback.add_argument("--published-copy", type=Path, help="本机在线回滚，提供与保存回执摘要一致的独立 MCS 副本")
    watch = command("watch", binding=True)
    watch.add_argument("--debounce", type=float)
    watch.add_argument("--poll-interval", type=float)
    watch.add_argument("--seconds", type=float, help="仅运行指定秒数，默认持续监听")
    command("events").add_argument("--since-id", type=int, default=0)
    return root


def _save_alias_file(path, data, *, table=False):
    suffix = path.suffix.lower()
    if table and suffix == ".csv":
        raw = AliasLockTableIO.export_csv(data)
    elif suffix == ".json":
        raw = (AliasLockTableIO.export_json(data) if table else encode(data)).encode("utf-8")
    else:
        raise ValueError("对表须保存为 .csv 或 .json，预演须保存为 .json")
    with path.open("xb") as stream:
        stream.write(raw)


def _alias_command(args, engine, bid):
    if args.command in ("aliases", "aliases-export"):
        result = engine.aliases(bid)
        if args.output:
            _save_alias_file(args.output, result["aliases"], table=True)
            result["output"] = str(args.output)
        return result
    if args.file is not None or args.rows is not None:
        if args.file is not None:
            if args.file.suffix.lower() not in (".json", ".csv"):
                raise ValueError("对表输入仅支持 CSV 或 JSON")
            rows = args.file.read_bytes()
        elif isinstance(args.rows, list):
            rows = args.rows
        else:
            raise ValueError("--rows 必须是 JSON 数组")
        result = engine.preview_aliases(bid, rows)
        preview = result["preview"]
        if args.command == "aliases-preview":
            if args.output:
                _save_alias_file(args.output, preview)
                result["output"] = str(args.output)
            return result
    elif args.command == "aliases-apply":
        preview = (json.loads(args.preview_file.read_text("utf-8-sig"))
                   if args.preview_file is not None else args.preview)
        if isinstance(preview, dict) and "preview" in preview:
            preview = preview["preview"]
    else:
        raise ValueError("请提供对表数据")
    if not isinstance(preview, dict):
        raise ValueError("preview 须为预演结果对象")
    return engine.apply_aliases(bid, preview)


def execute(args, engine):
    if args.command == "inspect-plc":
        from engine.adapters.plc.cpu_inspection import inspect_plc_cpus
        return inspect_plc_cpus(args.project_path, plc_platform=args.plc_platform,
                                allow_headless_open=args.allow_headless_open,
                                collector_path=getattr(args, "collector", None))
    if args.command in ("drivers", "inspect-hmi"):
        from engine.adapters.hmi import driver_registry
        if args.command == "drivers":
            return driver_registry.driver_catalog(plc_platform=args.plc_platform, hmi_platform=args.hmi_platform,
                                                  hmi_driver=args.hmi_driver, hmi_mode=args.hmi_mode)
        # Pass the original spelling so the inspector can reject symbolic links.
        return driver_registry.inspect_hmi_devices(args.project_path or args.hmi_project_path,
                                                   hmi_platform=args.hmi_platform, plc_platform=args.plc_platform)
    db = engine.db
    if args.command == "binding-add":
        config = json.loads(args.config.read_text(encoding="utf-8-sig")) if args.config else {}
        config.update({k: v for k, v in vars(args).items()
                       if k in BindingConfig.__dataclass_fields__ and v is not None})
        saved = engine.save_binding(BindingConfig.from_dict(config))
        return dict(binding=dict(saved.to_dict(), **evidence(saved)))
    if args.command == "binding-list":
        return dict(bindings=[dict(b.to_dict(), **evidence(b)) for b in db.list_bindings()])
    if args.command == "events":
        return dict(events=db.list_events(args.since_id))
    bid = args.binding_id or args.binding
    if not bid:
        raise ValueError("请提供 binding_id")
    binding = db.get_binding(bid)
    match args.command:
        case "binding-delete":
            engine.delete_binding(bid)
            return dict(deleted_id=bid)
        case "scan":
            return engine.scan(bid, raw_root=args.raw_root, trigger=args.trigger, force_full=args.force_full,
                               auto_execute_safe=args.auto_execute_safe)
        case "apply":
            if args.allow_static_cleanup and not args.item_ids:
                raise ValueError("静态清理须明确勾选 --item-ids")
            options = {"allow_static_cleanup": True} if args.allow_static_cleanup else {}
            if args.allow_stu_initialization:
                options["allow_stu_initialization"] = True
            return engine.apply(bid, args.run_id, item_ids=args.item_ids,
                                rename_modes=args.rename_modes, dry_run=args.dry_run, **options)
        case "adopt-baseline":
            return engine.adopt_baseline(bid, run_id=args.run_id)
        case "aliases" | "aliases-export" | "aliases-preview" | "aliases-apply":
            return _alias_command(args, engine, bid)
        case "runs":
            return dict(runs=db.list_runs(bid))
        case "backups":
            return dict(backups=db.list_backups(bid))
        case "rollback":
            return engine.rollback(bid, args.backup_id, published_copy=args.published_copy, force=args.force,
                                   confirm_backup_id=args.backup_id if args.force else None)
        case "watch":
            engine.start_watch(bid)
            print(encode(dict(ok=True, binding_id=bid, watching=True)), flush=True)
            try:
                threading.Event().wait(args.seconds)
            finally:
                engine.stop_watch(bid)
                db.set_watch(bid, binding.auto_watch_enabled)
            return dict(binding_id=bid, watching=False)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    path = getattr(args, "db", DEFAULT_DB)
    collector = getattr(args, "collector", None)
    try:
        if args.command in ("drivers", "inspect-hmi", "inspect-plc"):
            # Discovery should neither create a ledger nor migrate its schema.
            print(encode(dict(ok=True, **execute(args, None))))
            return 0
        if args.command == "stu-exit-result":
            from engine.adapters.hmi.mcgs_stu import StuBridge
            result = StuBridge.exit_result(stu_pid=args.stu_pid, creation_filetime=args.creation_filetime)
            print(encode(dict(result, ok=True)))
            return 0
        if args.command in ("stu-wait", "stu-exit", "stu-reopen", "stu-close-clean"):
            from engine.adapters.hmi.mcgs_stu import StuBridge
            project = args.project.resolve(strict=True)
            options = {"connection": str(args.connection.resolve(strict=True))}
            bridge = StuBridge.from_binding(BindingConfig(hmi_project_path=str(project),
                                                          hmi_mode="online_stu", hmi_options=options))
            if args.command == "stu-wait":
                result = bridge.wait_until_ready(args.timeout)
            elif args.command == "stu-reopen":
                result = bridge.reopen_project()
            elif args.command == "stu-close-clean":
                result = bridge.close_project_clean()
            else:
                result = bridge.close_editor(stu_pid=args.stu_pid, creation_filetime=args.creation_filetime,
                                             timeout=args.timeout)
            ok = args.command != "stu-exit" or result["exited"] is True
            print(encode(dict(result, ok=ok)))
            return 0 if ok else 2
        if args.command == "serve":
            serve(path, args.port, host=args.host, collector_path=collector, allow_real_bindings=args.allow_real_bindings)
            return 0
        with closing(RegistryDB(path)) as db:
            with closing(Orchestrator(db, collector_path=collector,
                                      debounce_seconds=getattr(args, "debounce", None),
                                      poll_interval=getattr(args, "poll_interval", None))) as engine:
                data = execute(args, engine)
                print(encode(dict(ok=True, **data)))
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(encode(dict(ok=False, error=report_error(error))))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
