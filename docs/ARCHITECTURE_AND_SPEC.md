# 昆仑通态变量同步助手 · 总体架构与接口规格

GitHub 仓库路径名为 `mcgs-var-sync-assistant`。自研源码采用 **GNU AGPL-3.0**，协议全文见 [LICENSE](../LICENSE)。代码中的 `PlcMcgsSync` 是服务、程序集和数据结构使用的内部标识。

## 1. 产品定位与默认行为

本项目在 Windows 上通过 WPF 托盘、Python 本地引擎和平台采集器，把 PLC 变量同步到昆仑通态的设备通道和实时数据库。支持博图 S7Plus、汇川 FreeTag、通用表格和 CODESYS PLCopen 等数据源。实际读写能力由 HMI 平台与驱动共同决定，详见第 6.3 节。

PLC 提供目标变量。引擎把当前 HMI 通道与 `ObjData` 实时库变量按名称、ID 和路径核对，再与 PLC 比较。台账保留历史映射、改名线索及别名锁。经核实的现状可以刷新过期台账。

**方案 A 开启自动监听后会写入真实工程。** 无业务引用、驱动支持且通过安全检查的新增、修改、改名、删除、撤销可见和孤儿清理项进入 `auto_apply`。需要核对的项目进入 `require_confirm`，附带原因和引用位置。方案 B 的变更由用户选择。首次运行建议先在隔离副本中进行手动扫描。具体规则见第 6.8 节。

## 2. 运行环境与桥接代码

| 组件 | 用途与要求 |
| --- | --- |
| Python 3.11+ | 引擎使用标准库中的 `sqlite3`、`http.server`、`unittest`、`xml.etree.ElementTree` 等模块 |
| .NET | 博图采集器以 .NET Framework 4.8 为目标框架，桌面端使用 Windows 上的 WPF |
| PowerShell 7 | 启动、停止服务或按需调用桥接脚本 |
| TIA Portal | 使用 Openness 时须在本机安装相应版本并配置访问权限。采集器动态解析 V18 至 V21 的本地程序集 |
| MCGS | 工程读写按目标设备、驱动和原厂版本核验。在线提交依赖目标编辑器及本机已验证的桥接产物 |
| 自研桥接代码 | `scripts/tia_manifest_model.py` 解析 SimaticML，`scripts/plc_export_tia_tags.py` 处理博图类型和过滤，`scripts/plc_export_tags.py` 导出汇川符号，`scripts/stu_native_client.py` 与在线 Stu 桥接进程通信 |

引擎优先查找环境变量 `MCGS_ENGINEERING_ROOT` 指定的桥接根目录。未指定时，优先复用已有的本机 `mcgs-engineering` 安装，再查找仓库中的 `bridges/mcgs-engineering`。目录应直接包含 `scripts/`。选定目录后，仍需校验实际运行版本的摘要和能力。

仓库包含自研源码。厂商安装包、DLL、驱动和运行时由使用者在本机另行安装。测试使用合成夹具，实盘测试须显式提供授权工程副本，配置示例见[引擎说明](../engine/README.md)。自动化测试通过命令行、无头脚本或隔离的测试接口执行，禁止模拟键鼠、操作其他应用窗口、修改注册表或干扰用户正在编辑的工程。不得将工程文件、状态数据库、缓存、备份、日志或会话回执提交到公开仓库。

## 3. 主要目录

```text
mcgs-var-sync-assistant/
├── bridges/
│   └── mcgs-engineering/                # 自研桥接源码
├── docs/
│   └── ARCHITECTURE_AND_SPEC.md         # 本设计文档
├── collectors/                          # 平台专用原生采集器（薄进程）
│   └── TiaOpennessCollector/            # C# .NET Framework 4.8 CLI
│       ├── TiaOpennessCollector.csproj
│       ├── Program.cs                   # CLI: inspect / export / list-sessions
│       ├── AssemblyLoader.cs            # 动态解析 V18~V21 Openness DLL
│       ├── TiaSessionClient.cs          # Attach 运行中 TIA 或无头只读打开隔离工程副本
│       ├── IncrementalExporter.cs       # 按 ModifiedDate 增量导出 db/tag_tables/types + tag_attributes.json
│       └── Models.cs                    # JSON 回执与缓存索引模型
├── engine/                              # Python 3.11+ 标准库同步中台
│   ├── __init__.py
│   ├── ir/
│   │   ├── __init__.py
│   │   └── models.py                    # CanonicalTagIR v2 + SyncPlan + DiffAction 模型
│   ├── adapters/
│   │   ├── plc/
│   │   │   ├── base.py                  # IPlcSourceAdapter 抽象基类与能力声明
│   │   │   ├── tia_portal.py            # 调 TiaOpennessCollector + 复用 tia_manifest_model
│   │   │   ├── inovance_ifa.py          # iFA OpenApi + .inoapp
│   │   │   ├── tabular_plc.py           # CSV / XLSX
│   │   │   └── codesys_plcopen.py       # PLCopen XML
│   │   └── hmi/
│   │       ├── base.py                  # IHmiTargetAdapter 能力契约
│   │       ├── mcgs_stu.py              # McgsStu 在线与离线适配器
│   │       └── mcgs_pro.py              # McgsPro 在线与离线适配器
│   ├── core/
│   │   ├── naming.py                    # 原厂命名、重名检查与别名锁定
│   │   ├── registry_db.py               # SQLite 映射台账（绑定配置、基线快照、别名锁定、同步历史）
│   │   ├── diff_engine.py               # 三方 Diff + 重命名启发式匹配 + 方案 A 策略分类
│   │   ├── watcher.py                   # 防抖文件监听（System/PEData.plf & .idx）+ 并发避让
│   │   ├── rollback.py                  # 同步前快照备份（原件+.bak+SHA256）与原子恢复
│   │   └── orchestrator.py              # 端到端同步编排（采集 -> IR -> Diff -> 方案 A 分流 -> 执行/待确认）
│   ├── cli.py                           # 命令行入口（供测试与自动化联调）
│   └── server.py                        # 本地 HTTP JSON IPC 服务（供桌面托盘 UI 调用）
├── app/                                 # Windows 桌面界面 + 系统托盘（WPF）
└── tests/                               # Python unittest 全套单测与集成测试
    ├── fixtures/                        # SimaticML 最小真格式样本（DB/TagTable/UDT/tag_attributes）
    ├── test_ir_and_naming.py
    ├── test_registry_db.py
    ├── test_diff_engine.py
    ├── test_watcher_and_rollback.py
    ├── test_tia_adapter.py
    └── test_server_ipc.py
```

---

## 4. 核心契约设计

### 4.1 统一中间模型 `CanonicalTagIR v2`（`engine/ir/models.py`）
统一表示**符号寻址**（博图 S7Plus / 汇川 FreeTag / Codesys）和**绝对地址**（S7-TCP / 三菱 / 信捷 / Modbus）：
- `canonical_key: str`：平台内规范化唯一键（如 `tia::DB10.TempSet` 或 `ifa::Application.GVL.TempSet`；大小写不敏感归一化键另存 `normalized_key`）
- `platform: str`：`tia_portal` | `inovance_ifa` | ...
- `addressing_mode: str`：`symbolic` | `absolute` | `hybrid`
- **符号寻址字段**：`symbolic_path`（原始路径）、`symbol_parts`（段列表，含数组下标）、`container_name`（DB/TagTable/GVL 名）、`container_kind`（`global_db` | `instance_db` | `array_db` | `plc_tag_table` | `gvl` | ...）、`member_order`（容器内声明序号，辅助重命名匹配）
- **绝对地址字段（预留）**：`logical_address`（如 `%I0.0`）、`db_number`、`db_bit_offset`、`address_area`、`byte_offset`、`bit_offset`、`register_type`、`byte_order`
- **类型与权限**：`iec_type`、`canonical_type`（`Bool` / `Int8` / `UInt8` / `Int16` / `UInt16` / `Int32` / `UInt32` / `Int64` / `UInt64` / `Float32` / `Float64` / `String` / `WString` / `Byte` / `Word` / `DWord` / `Time` / `Date` / `DateTime` / `Unknown`）、`mcgs_kind`（`1=Bool`, `2=Numeric`, `3=String`）、`string_length`、`array_dimensions`、`access`（`RO` | `RW` | `WO`）、`external_accessible`、`external_visible`、`external_writable`
- **状态与语义**：`eligibility`（`eligible` | `excluded` | `pending_validation`）、`exclusion_reasons: list[str]`、`comment: str`、`comments_by_locale: dict[str, str]`、`source_file: str`、`source_modified_utc: str | None`、`content_hash: str`

### 4.2 命名与别名锁定规则（`engine/core/naming.py`）

实时库名称按 HMI 平台、设备和驱动生成，详见第 6.5 节。名称冲突或超过当前在线桥接能力时提示用户处理。`alias_locked = True` 的映射默认保留现场别名，后续同步仅更新通道路径。

### 4.3 差异计算与重命名匹配（`engine/core/diff_engine.py`）

`build_plan` 接收历史映射 `baseline_tags`、当前 PLC 变量 `plc_tags`、当前通道快照 `hmi_channels` 和策略 `policy`。整合实时库与引用信息后，`plan_inventory` 输出可执行计划。判定按以下规则进行。

| 动作 | 判定依据 |
| --- | --- |
| `ADD` | PLC 变量符合过滤条件且目标设备没有对应通道 |
| `UPDATE_METADATA` | PLC 提供了注释，规范化后与实时库注释不同。明确空文本表示清空，数据源缺失注释时保留现场内容 |
| `UPDATE_ACCESS` | 实际权限或方向与目标不同。原厂 G2 冷开后 `rw_dir=2` 的只读兼容行为按方向策略处理 |
| `UPDATE_TYPE` | 标量类型、MCGS 大类或字符串长度发生变化 |
| `RENAME_CANDIDATE` | 同容器内新增与移除的变量类型兼容，偏移、地址、注释、声明顺序和名称相似度支持唯一匹配 |
| `DELETE` / `VISIBILITY_REVOKED` | PLC 已删除对应变量或取消外部访问、可见权限。需检查业务引用和所有关联通道 |
| `ORPHAN_HMI_VARIABLE` | 非系统实时库变量已脱离设备通道，依据引用扫描区分可清理项与本地使用的变量 |
| `CONFLICT_HMI_DRIFT` | 现场通道与实时库身份无法核实、路径有歧义，或缺少有效配对信息。仅有台账历史记录过期时按现场值重新计算 |

### 4.4 SQLite 映射台账（`engine/core/registry_db.py`）
表结构清晰、带 schema 版本号（`schema_version`）和事务支持：
- `project_bindings`：绑定配置（`binding_id`, `name`, `plc_platform`, `plc_project_path`, `plc_cpu`, `plc_filter_json`, `hmi_platform`, `hmi_project_path`, `hmi_device`, `sync_policy='option_a'`, `s7plus_direction_policy='native'`, `auto_watch_enabled`, `created_at`, `updated_at`）
- `tag_mappings`：持久映射台账（`binding_id`, `canonical_key`, `normalized_key`, `symbolic_path`, `hmi_channel_path`, `hmi_var_id`, `hmi_var_name`, `alias_locked`, `canonical_type`, `mcgs_kind`, `access`, `comment`, `db_bit_offset`, `member_order`, `content_hash`, `last_synced_at`, `status`）
- `block_cache`：博图/PLC 块级增量缓存元数据（`binding_id`, `collection`, `block_name`, `modified_utc`, `xml_rel_path`, `xml_sha256`, `updated_at`）
- `sync_runs`：每次同步/Diff 运行记录（`run_id`, `binding_id`, `trigger`, `policy`, `status`, `summary_json`, `plan_json`, `backup_id`, `started_at`, `finished_at`, `error_message`）
- `backups`：同步前快照元数据（`backup_id`, `binding_id`, `source_path`, `backup_path`, `source_sha256`, `bak_path`, `created_at`, `restored_at`）

### 4.5 `TiaOpennessCollector.exe` 规格（`collectors/TiaOpennessCollector/`）
- 目标框架：`net48`（`x64` / `AnyCPU` 匹配 64 位 TIA Portal 进程），**禁止引入外部 NuGet 包**（可用 `.NET 4.8` 内置 `System.Web.Extensions` `JavaScriptSerializer` 或 `System.Runtime.Serialization.Json.DataContractJsonSerializer` 处理 JSON）。
- **动态程序集加载**。采集器从 Openness 注册信息和本机安装目录解析 `PublicAPI/<版本>/net48` 下的程序集，通过 `AppDomain.CurrentDomain.AssemblyResolve` 加载，兼容模块化和单体程序集。厂商 DLL 不复制到输出目录。
- **CLI 子命令**（全部输出结构化 JSON 到 stdout，日志打到 stderr）：
  1. `list-sessions`：列出当前正在运行的 TIA Portal 进程（PID、版本、已打开工程路径、只读状态），无运行实例时返回空列表且 exit code 0。
  2. `inspect --project <apXX路径> [--attach]`：附着已打开该工程的 TIA 实例（或只读无头打开隔离副本），枚举 CPU 列表及每个 CPU 下的 DB、TagTable、UDT 清单与 `ModifiedDate`（毫秒级探测，不导出 XML）。
  3. `export --project <apXX路径> --out-dir <raw_root> [--cpu <名>] [--attach] [--cache-index <cache.json>] [--force-full]`：
     - 严格只读（不编译、不修改、不保存 TIA 工程）；
     - 对比各 DB / TagTable / UDT 的 `ModifiedDate` 与 `--cache-index`，**仅对新增/时间戳变化的块调用 `Export()`**，未变化且本地缓存 XML 完整的块直接复用，已删除的块清理过期缓存 XML；
     - 输出目录结构严格对齐 `tia_manifest_model.py`：`db/`, `tag_tables/`, `types/`, `technology/` 以及 `tag_attributes.json`（PLC Tag 外部权限侧车）和 `collector_receipt.json`（含 `exported_count`, `reused_count`, `removed_count`, `elapsed_ms`, `project_before/after` 稳定性检查）。
- **安全红线**：若用户未显式传 `--allow-headless-open`，默认优先 `--attach` 附着；若以无头方式打开，**必须先检查是否为隔离副本或显式只读打开 `Open(path, OpenMode.Primary)` 后立刻释放，绝不调用 `Save()`**。

### 4.6 同步中台本地 IPC（`engine/server.py`）
使用 Python stdlib `http.server.ThreadingHTTPServer` 监听 `127.0.0.1:<port>`（默认 `18765`，可配）：
- `GET /api/health`
- `GET /api/bindings`、`POST /api/bindings`、`DELETE /api/bindings/{id}`
- `POST /api/bindings/{id}/scan`（触发增量采集 + 三方 Diff，返回 `SyncPlan`）
- `POST /api/bindings/{id}/apply`（执行指定 `run_id` 的安全自动项或用户勾选确认项）
- `GET /api/bindings/{id}/runs`（同步历史与 Diff 明细）
- `POST /api/bindings/{id}/watch/start`、`POST /api/bindings/{id}/watch/stop`
- `GET /api/bindings/{id}/backups`、`POST /api/bindings/{id}/rollback/{backup_id}`

---

## 5. 统一扫描与提交

手动扫描和监听触发共用一条处理流程。

1. 获取稳定的 PLC 快照，解析类型、注释与外部访问权限。未保存的博图工程不能提供稳定导出。
2. 读取实际驱动、设备通道和实时库目录。对变更候选扫描相关设备绑定和业务引用。
3. 按第 4.3 节计算差异，按第 6.8 节分类。只读驱动可以查看和导出差异。
4. 对已选项目做写入前核验，检查目标工程、会话、版本、名称、业务引用和备份。每次提交创建一个独立回滚点。在线混合操作可能涉及多次原厂保存。
5. 按驱动能力执行。在线 Stu 校验原厂 F4 与保存回执，工程落盘后独立核对设备通道和实时库变量。写入结果不明时禁止自动重放。
6. 核验通过后更新台账。若 Stu 原厂保存重新分配变量 ID，则按回读结果刷新幸存映射。

## 6. 跨模块接口契约

### 6.1 `TiaOpennessCollector.exe` CLI 与 JSON 契约

示例中的工程路径、时间、进程、设备和数量均为演示数据。调用时请传入本地实际路径，替换示例中的 `<工程目录>`、`<缓存目录>` 和 `<驱动目录>`。

所有命令退出码：`0` 成功；非 `0` 失败（失败时 stdout 仍尽量输出合法 JSON `{"ok": false, "error_code": "...", "error": "..."}`，诊断日志写 stderr）。

1. **`TiaOpennessCollector.exe list-sessions`**
   ```json
   {
     "ok": true,
     "schema": "tia-openness-collector/v1",
     "command": "list-sessions",
     "openness_version": "V21",
     "sessions": [
       {
         "process_id": 12345,
         "tia_major_version": 21,
         "project_path": "<工程目录>\\PLC\\Demo.ap21",
         "is_modified": false,
         "project_last_modified_utc": "2025-01-01T08:52:00Z"
       }
     ]
   }
   ```

2. **`TiaOpennessCollector.exe inspect --project <apXX路径> [--attach] [--allow-headless-open]`**
   ```json
   {
     "ok": true,
     "schema": "tia-openness-collector/v1",
     "command": "inspect",
     "access_mode": "attach",
     "project": {
       "path": "<工程目录>\\PLC\\Demo.ap21",
       "tia_major_version": 21,
       "process_id": 12345,
       "is_modified": false,
       "saved_last_modified_utc": "2025-01-01T08:52:00Z"
     },
     "cpus": [
       {
         "name": "PLC_1",
         "db_inventory": [{"name": "DB_工艺", "number": 10, "kind": "GlobalDB", "modified_utc": "2025-01-01T08:50:00Z"}],
         "tag_table_inventory": [{"name": "默认变量表", "modified_utc": "2025-01-01T08:50:00Z"}],
         "udt_inventory": [{"name": "UDT_温区", "modified_utc": "2025-01-01T08:50:00Z"}]
       }
     ],
     "elapsed_ms": 185
   }
   ```

3. **`TiaOpennessCollector.exe export --project <apXX路径> --out-dir <raw_root> [--cpu <名>] [--attach] [--allow-headless-open] [--cache-index <cache.json>] [--force-full]`**
   - 目录产物（严格兼容 `tia_manifest_model.py`）：
     - `<raw_root>/db/*.xml`
     - `<raw_root>/tag_tables/*.xml`
     - `<raw_root>/types/*.xml`
     - `<raw_root>/technology/`（含可选 `typed_inventory.json`）
     - `<raw_root>/tag_attributes.json`（按变量表名映射 `{"表名": {"变量名": {"ExternalAccessible": true, "ExternalVisible": true, "ExternalWritable": true}}}`）
     - `<raw_root>/collector_receipt.json`（与 stdout JSON 内容一致）
   - stdout JSON：
     ```json
     {
       "ok": true,
       "schema": "tia-openness-collector/v1",
       "command": "export",
       "access_mode": "attach",
       "cpu_name": "PLC_1",
       "raw_root": "<缓存目录>\\raw_cache",
       "exported_count": 2,
       "reused_count": 34,
       "removed_count": 0,
       "elapsed_ms": 1420,
       "project": {
         "path": "<工程目录>\\PLC\\Demo.ap21",
         "tia_major_version": 21,
         "process_id": 12345,
         "saved_last_modified_utc": "2025-01-01T08:52:00Z"
       },
       "capture": {
         "saved_revision_stable": true,
         "db_inventory": ["DB_工艺"],
         "tag_table_inventory": ["默认变量表"],
         "udt_inventory": ["UDT_温区"]
       },
       "cache_index": {
         "db/DB_工艺.xml": {"collection": "db", "name": "DB_工艺", "modified_utc": "2025-01-01T08:50:00Z", "sha256": "..."}
       }
     }
     ```

### 6.2 本地 HTTP IPC 契约

默认监听 `http://127.0.0.1:18765`，所有请求与响应均使用 `Content-Type: application/json; charset=utf-8`。统一外层响应均含 `"ok": true|false`（错误时含 `"error"` 字符串）。

| 方法与路径 | 说明 | 请求体 / 响应关键字段 |
| --- | --- | --- |
| `GET /api/health` | 健康检查与版本信息 | `{"ok": true, "service": "PlcMcgsSync.Engine", "version": "0.1.0", "active_watchers": ["b1"]}` |
| `GET /api/bindings` | 列出全部工程绑定 | `{"ok": true, "bindings": [BindingObj]}` |
| `POST /api/bindings` | 新建或更新工程绑定 | 请求：`name`, `plc_platform` (`tia_portal`/`inovance_ifa`/`tabular_plc`/`codesys_plcopen`), `plc_project_path`, `plc_cpu`, `plc_filter` (`{}`), `hmi_platform` (`mcgs_stu`/`mcgs_pro`), `hmi_project_path`, `hmi_device`, `sync_policy` (`option_a`/`option_b`), `s7plus_direction_policy` (`native`/`tia`), `auto_watch_enabled`；响应：`{"ok": true, "binding": BindingObj}` |
| `DELETE /api/bindings/{id}` | 删除绑定（停止监听） | `{"ok": true, "deleted_id": "{id}"}` |
| `POST /api/bindings/{id}/scan` | 触发采集 + 三方 Diff | 请求可选：`{"trigger": "manual", "raw_root": "...", "force_full": false, "auto_execute_safe": false}`；响应：`{"ok": true, "run_id": "...", "plan": SyncPlanObj, "auto_applied_result": null|{...}}` |
| `POST /api/bindings/{id}/apply` | 执行已生成计划中的勾选项 | 请求：`{"run_id": "...", "item_ids": ["..."], "rename_modes": {"item_id": "keep_hmi_alias|cascade_rename"}, "dry_run": false}`；响应：`{"ok": true, "run_id": "...", "status": "applied|dry_run|partial", "applied_count": 3, "skipped_count": 0, "backup_id": "...", "details": [...]}` |
| `GET /api/bindings/{id}/runs` | 同步与 Diff 历史（含待确认事件） | `{"ok": true, "runs": [RunSummaryObj]}` |
| `GET /api/events?since_id=0` | 供托盘 UI 轮询通知/待确认弹窗事件 | `{"ok": true, "events": [{"id": 1, "binding_id": "...", "run_id": "...", "kind": "auto_synced|confirm_required|watch_error", "title": "...", "message": "...", "created_at": "..."}]}` |
| `POST /api/bindings/{id}/watch/start` | 开启后台低开销监听 | `{"ok": true, "binding_id": "{id}", "watching": true}` |
| `POST /api/bindings/{id}/watch/stop` | 停止后台监听 | `{"ok": true, "binding_id": "{id}", "watching": false}` |
| `GET /api/bindings/{id}/backups` | 列出可回滚快照 | `{"ok": true, "backups": [BackupObj]}` |
| `POST /api/bindings/{id}/rollback/{backup_id}` | 执行一键原子回滚 | `{"ok": true, "backup_id": "...", "restored_path": "...", "sha256": "..."}` |

`SyncPlanObj` 核心结构（供桌面 Diff 审核表直接渲染）：
```json
{
  "run_id": "run_...",
  "binding_id": "bind_...",
  "policy": "option_a",
  "generated_at": "2025-01-02T04:40:00Z",
  "summary": {
    "total_items": 5,
    "auto_apply_count": 2,
    "require_confirm_count": 3,
    "by_action": {"ADD": 2, "RENAME_CANDIDATE": 1, "UPDATE_TYPE": 1, "DELETE": 1}
  },
  "items": [
    {
      "item_id": "diff_001",
      "action": "ADD|UPDATE_METADATA|UPDATE_ACCESS|RENAME_CANDIDATE|UPDATE_TYPE|DELETE|VISIBILITY_REVOKED|ORPHAN_HMI_VARIABLE|CONFLICT_HMI_DRIFT",
      "execution_tier": "auto_apply|require_confirm",
      "canonical_key": "tia::DB_工艺.温度设定",
      "symbolic_path": "DB_工艺.温度设定",
      "old_symbolic_path": null,
      "hmi_var_name": "设备0_PLC_Blocks_DB_工艺_温度设定",
      "alias_locked": false,
      "old_type": null,
      "new_type": "Float32",
      "old_comment": "",
      "new_comment": "一区设定温度",
      "confidence": 1.0,
      "requires_reference_check": false,
      "hmi_references": [],
      "reason": "PLC新增合规变量"
    }
  ]
}
```

### 6.3 MCGS 驱动注册表、工程设备探测与兼容性检查

1. **`BindingConfig` 向后兼容新增字段**：
   - `hmi_driver: str = "auto"`（`POST /api/bindings` 可省略，默认 `"auto"`；响应中始终返回）。
   - 标准 `driver_id` 枚举：`"auto"`、`"siemens_s7plus"`、`"inovance_freetag"`、`"siemens_s7_tcp"`、`"siemens_smart200"`、`"modbus_tcp"`、`"mitsubishi_mc"`、`"xinje_plc"`、`"codesys_opcua"`、`"unknown"`。
2. **`GET /api/drivers`（可选查询参数 `?plc_platform=...&hmi_platform=...&hmi_driver=...&hmi_mode=...`）**：
   - 返回 `{"ok": true, "drivers": [DriverSpecObj], "compatibility": CompatibilityObj | null}`。
   - `DriverSpecObj` 字段：`driver_id`, `display_name`, `ui_patterns`, `addressing_mode` (`symbolic`/`absolute`/`hybrid`), `supported_hmi_platforms`, `compatible_plc_platforms`, `real_write_hmi_platforms`, `real_write_supported`（相对查询 `hmi_platform` 或总体）, `supports_s7plus_direction_policy`, `notes`。
   - `CompatibilityObj` 字段：`compatible` (`bool`), `severity` (`"ok"` | `"warning"` | `"error"`), `recommended_driver` (`str`), `resolved_driver` (`str`), `real_write_supported` (`bool`), `reason` (`str`)。
3. **`POST /api/hmi/inspect-devices`**（严格只读离线探测，不启动任何 MCGS GUI，拒绝符号链接及非 `.mcs`/`.mcp` 文件）：
   - 请求：`{"hmi_project_path": "...", "hmi_platform": "mcgs_stu|mcgs_pro|(可选)", "plc_platform": "tia_portal|...(可选)"}`
   - 响应：
     ```json
     {
       "ok": true,
       "hmi_project_path": "<工程目录>\\HMI\\Demo.MCS",
       "project_family": "Stu",
       "hmi_platform": "mcgs_stu",
       "project_sha256": "...",
       "device_count": 1,
       "devices": [
         {
           "device_row": "1",
           "device_name": "设备0",
           "driver_id": "siemens_s7plus",
           "driver_display_name": "西门子 S7Plus 符号驱动 (1200/1500)",
           "ui_module": "Siemens_S7plus_1200_1500_Tag.ui",
           "ui_path": "<驱动目录>\\Siemens_S7plus_1200_1500_Tag.ui",
           "addressing_mode": "symbolic",
           "channel_count": 10,
           "real_write_supported": true,
           "compatible": true,
           "compatibility_severity": "ok",
           "compatibility_reason": "..."
         }
       ]
     }
     ```
4. **兼容性检查**
   - 绑定时检查 PLC 平台、HMI 平台与驱动是否兼容。对兼容但 `real_write_supported == false` 的驱动，允许保存绑定、只读比对和导出变更表，禁止写入与回滚。
   - 扫描和写入前核对目标设备行的实际驱动模块。驱动被替换或与所选平台不兼容时中止操作。

### 6.4 PLC CPU 自动识别与「探测 CPU」接口契约

1. **`BindingConfig.plc_cpu` 允许留空（`""` 表示自动选择唯一 CPU）**：
   - 绑定保存时不再把空 `plc_cpu` 当作错误（对 `tia_portal` / `inovance_ifa` / `tabular_plc` / `codesys_plcopen` 均允许 `""`）。
   - 执行采集（`scan`）时：若 `binding.plc_cpu` 为空且源工程仅有 **1 台 CPU/控制器**，自动采用该唯一 CPU 名称，并在台账与扫描结果中记录 `resolved_cpu`（可选自动回写非真实受限绑定或保留在运行回执）；若存在 **2 台及以上 CPU** 且未指定 `plc_cpu`，明确报错并列出全部可选 CPU 名称提醒用户选择。
2. **`POST /api/plc/inspect-cpus`**（严格只读，绝不修改/保存 PLC 工程，不模拟鼠键）：
   - 请求：
     ```json
     {
       "plc_platform": "tia_portal",
       "plc_project_path": "<工程目录>\\PLC\\Demo.ap21",
       "allow_headless_open": false,
       "plc_filter": {}
     }
     ```
     默认 `allow_headless_open=false`。博图优先附着已打开的对应工程。未打开时可由用户明确允许无头探测隔离副本。汇川 iFA、表格和 CODESYS 的探测直接读取离线文件。
   - 响应：
     ```json
     {
       "ok": true,
       "plc_platform": "tia_portal",
       "plc_project_path": "<工程目录>\\PLC\\Demo.ap21",
       "access_mode": "attach|headless|offline",
       "cpu_count": 1,
       "recommended_cpu": "PLC_1",
       "cpus": [
         {
           "name": "PLC_1",
           "db_count": 12,
           "tag_table_count": 1,
           "udt_count": 5,
           "summary": "12 个 DB · 1 个变量表 · 5 个 UDT"
         }
       ],
       "elapsed_ms": 1820,
       "note": ""
     }
     ```

### 6.5 原厂命名、改名与通道清理

1. **生成实时库变量名**

   `engine/core/naming.py` 按 HMI 平台和驱动执行原厂命名规则。下表给出 `re.sub` 使用的正则表达式。将匹配项替换为 `_`，保留尾部下划线，并在结果前添加设备名称和一个下划线。

   | HMI 平台与驱动 | 输入 | 替换表达式 |
   | --- | --- | --- |
   | McgsStu S7Plus | 原厂通道路径，例如 `PLC.Blocks.DB_工艺.温度设定` | `[.\[\]"/]` |
   | McgsStu FreeTag | 带 `Application` 的完整 PLC 路径 | `[.\[\]]` |
   | McgsPro S7Plus | 原厂通道路径 | `[._\[\]]+` |

   Stu 逐字符替换，Pro 合并连续的分隔符。其他驱动按经过验证的格式处理。缺少实际写入能力时只提供只读比对。

   S7Plus 在线名称上限为 512 字节 UTF-16LE（256 个 UTF-16 单元）。Pro 只有在长名桥通过摘要核验后才使用该上限，旧版或无法核实的在线桥仍限制为 62 字节。超限时显示原因，保留原始名称。

   - **数据类型与通道绑定**
     - MCGS `ObjData` 原厂类型码：`kind=1` 开关/通讯状态、`kind=2` 数值（PLC `Int`/`DInt`/`Real`/`LReal` 等均映射为 `kind=2`，Stu 界面显示“浮点数”）、`kind=3` 字符串；
     - 兼容原厂新建但未 F4 的用户通道（`obj_id=0, bound_flag=0`，按 `hmi_name` 精确命中库对象，绝不把 `0` 误判为 `InputSTime`）与原厂自动创建的 `通讯状态` 通道（`obj_id=0xffffffff, bound_flag=-1`）。
   - **重名碰撞**。若两个不同变量的目标名称相同（不区分大小写），标记 `require_confirm` 和 `name_conflict`。处理冲突前禁止自动写入，不截断名称或追加哈希。
2. **改名与顺序**
   - 默认 `cascade_rename` 更新通道路径和实时数据库变量名。显式选择 `keep_hmi_alias` 或锁定别名时保留实时库名。
   - 在线 Stu 支持在同一会话中改名。对没有业务引用、类型大类相同且新名称符合原地命名要求的变量，仅移除旧通道，原地改名后重新绑定。保留原名时跳过改名步骤。原地改名标识符不能超过 64 个 UTF-16 单元，并须符合原厂字符规则。
   - 超出原地修改能力或跨类型大类时，若驱动支持，可通过重建变量并重新导入通道实现，行序和编号可能改变。只要同批含有实际删除，就要检查保存过程是否重排了 ID。
3. **删除变量与清理孤儿**
   - `DELETE`、`VISIBILITY_REVOKED` 和 `ORPHAN_HMI_VARIABLE` 执行前，核查 `WndDevice` 所有设备行中关联该变量的通道。
   - 同时移除目标变量和可核实的全部关联通道。若存在受保护或未知驱动上的关联，则阻止整项删除。
   - 保存后独立回读 12 表，检查 `WndDevice` 中每一条绑定与 `ObjData` 的对应关系，确保没有悬空通道或 ID 错位。

### 6.6 真实工程执行模式

| `BindingConfig.hmi_mode` | 选择与校验 |
| --- | --- |
| `auto`（默认） | 优先使用与目标工程匹配的已核验在线连接。Stu 自动发现编辑器，Pro 优先检测已配连接。没有匹配的连接时，只有工程已关闭且无锁才能走离线路径 |
| `online_stu`、`online_pro` | 要求目标编辑器已打开对应工程并通过连接校验 |
| `offline_mcs`、`offline_mcp` | 直接访问本地工程文件。文件被占用或存在 `.ldb` 锁时中止 |

读取旧的 `simulation` 绑定时迁移为 `auto`。重新启用监听前先检查目标工程和设备。仅支持对比的驱动返回 `execution_mode=read_only`，允许扫描和导出变更表。

HTTP 服务仅监听 `127.0.0.1`，拒绝不安全的工程路径和请求中的本机工具配置。使用 Stu 自动连接时，引擎通过 `turnkey prepare-online --family stu --pid <pid> --no-download` 和只读 `inspect` 核实原厂会话与工程路径。进程身份或工程变化会使缓存的连接失效。

博图扫描完成后，引擎使用通过摘要核验的本机驱动生成同源 `tia_tags_manifest.json` 和 `.aglink` 缓存。需要兼容旧驱动时，仅在隔离副本中使用 `.ap20` 别名读取 `.ap21` 版本。汇川导出结果按 XML 路径和摘要复用。

桌面端通过 `hmi_mode`、`execution_mode`、`real_write_supported`、`native_compile_verified` 和 `receipt` 显示配置模式、实际执行方式、写入能力和原厂编译结果。

### 6.7 采集与缓存

- 博图采集器 `TiaOpennessCollector.exe daemon` 在单个 STA 进程中处理 UTF-8 JSON Lines 请求。支持 `ping`、`list-sessions`、`inspect`、`export`、`disconnect` 和 `shutdown`。诊断信息写入 `stderr`。
- 按主版本、工程路径、PID 和进程启动时间核验已有连接。每次请求刷新块清单，失联时允许一次重连。无头副本不做连接复用。引擎关闭时发送 `shutdown`，不关闭或保存用户工程。
- Windows 监听优先使用 `ReadDirectoryChangesW`，异常时回退到元数据轮询。文件稳定后才触发导出，同步期间的连续保存合并为一次后续扫描。
- 对未变更的博图三文件指纹和 SimaticML 块复用缓存，保留未保存检测。S7Plus 按 `(manifest_sha256, aglink_cache_sha256, hmi_platform)` 校验并复用 `native_paths.json`。
- 离线扫描用纯 Python Jet 4 解码 `WndDevice` 和 `ObjData`。提交仍保留 ACE 事务、归档结构校验和 12 表独立回读。

### 6.8 自动同步、引用保护与台账更新

1. **自动执行条件**。方案 A 将满足设备能力、命名、权限和引用要求的常规变化归为 `auto_apply`。发生同名碰撞、引用信息缺失、匹配歧义或真实业务引用时，界面显示需要核对的原因。仅 `SecurityGroup`、`SecurityUser` 等非业务表受保护时，已完整检查的业务引用仍然有效。
2. **业务引用**。系统列出画面、脚本、策略、配方和存盘等引用位置。自动同步跳过有引用的删除项。在线 Stu 无法强制删除已引用对象，应先清理引用并重新扫描。离线手动提交仅允许经过明确选择、复查身份和设备绑定的操作。
3. **系统保护**。保护 `InputSTime`、`InputETime`、`InputUser1`、`InputUser2` 和设备通讯状态。无法安全清理受保护或未知设备上的关联通道时，禁止删除对应实时库变量。
4. **在线 Stu 执行**。常规增删改保持工程打开。删除先核实当前业务引擎能力，再按变量名和实时 ID 移除目标与关联通道。原厂 F4 编译零错误后才能提交保存。若保存导致 ID 重排，则须验证再次编译的结果、通道绑定和落盘目录。首次关联空白设备等特殊初始化需要显式授权。
5. **台账自愈**。已确认通道和实时库变量对应同一个 PLC 路径时，使用实时名称、ID、类型、读写权限和注释更新映射。触摸屏已手工删除、PLC 仍保留的变量按新增处理。双方都已不存在的旧映射可归档。对已核实的存量项目，可用 `adopt-baseline` 刷新基线。
6. **备份与回读**。写入前校验原件和已有 `.bak`，生成带 SHA-256 的独立快照。提交后核对设备通道与实时库 ID，防止悬空或错位。未核验原厂 F4 的离线操作返回 `native_compile_verified=false`。回滚须校验当前工程与已发布版本的对应关系。
7. **交互**。托盘和状态栏通知变更结果，用户在差异审核页选择需手工提交的项目。移除绑定和一键回滚保留独立确认。
