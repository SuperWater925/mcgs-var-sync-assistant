# 昆仑通态变量同步助手 · 同步引擎

本目录是 GitHub 仓库 `mcgs-var-sync-assistant` 的 Python 引擎。项目自研源码采用 **GNU AGPL-3.0**，协议全文见仓库根目录的 [LICENSE](../LICENSE)。引擎沿用 `PlcMcgsSync` 作为服务和程序集的内部标识。

## 运行条件与桥接目录

在仓库根目录运行命令。引擎使用 Python 3.11 或更高版本的标准库，无需安装第三方 pip 包。根据要使用的功能，在本机另行安装相应的 PLC、MCGS 工程软件、驱动和运行时。仓库不分发厂商安装包、DLL 或运行时。

引擎按以下顺序查找自研桥接代码。只有可信的本地目录才能用作桥接根目录。

1. 优先使用环境变量 `MCGS_ENGINEERING_ROOT` 指定的目录。
2. 未指定时优先复用已有的本机 `mcgs-engineering` 安装。
3. 在没有本机安装时，查找仓内 `bridges/mcgs-engineering`。

例如，在包含桥接代码的仓库中，可在启动引擎前为当前 PowerShell 会话指定目录。

```powershell
$env:MCGS_ENGINEERING_ROOT = (Resolve-Path -LiteralPath ./bridges/mcgs-engineering).Path
```

根目录应直接包含 `scripts/`。SimaticML 解析会加载其中的 `tia_manifest_model.py` 和 `plc_export_tia_tags.py`。在线操作还需要配套的本地构建产物和可验证的连接。引擎会校验摘要、设备驱动和操作能力。

## 启动与测试

```powershell
python -B -X utf8 -m unittest discover -s tests -v
python -B -X utf8 -m engine.cli serve --port 18765 --db engine/state/registry.sqlite3
```

常规测试使用仓库里的合成样本和桥接源码。未提供外部样本时，对应的实盘用例会跳过。运行实盘用例前，在独立 PowerShell 会话中设置 `$env:PLCMCGSSYNC_TEST_NATIVE = '1'`，并按下表提供已获授权的隔离副本。旧开关 `PLCMCGSSYNC_M4_REAL`、`PLCMCGSSYNC_TRACKM_REAL`、`PLCMCGSSYNC_TRACKU_REAL` 仍可启用实盘测试。每个样本键都需要加上 `PLCMCGSSYNC_TEST_` 前缀，例如 `PLCMCGSSYNC_TEST_STU_PROJECT`。

| 样本键 | 输入 |
| --- | --- |
| `STU_PROJECT`、`STU_BLANK_PROJECT`、`STU_INDEX_PROJECT` | 四点、零通道、删除后重排 ID 的三种 S7Plus 工程 |
| `R8_PROJECT`、`R8_REFERENCED`、`R8_ORPHAN` | 大型 S7Plus 工程及其中已被引用和无引用的变量名 |
| `FREETAG_PROJECT`、`IFA_PROJECT` | FreeTag 工程、带有 PLC 子目录及编译输出的 iFA 解决方案文件 |
| `FREETAG_VARIABLE`、`FREETAG_PEER`、`FREETAG_REFERENCED` | FreeTag 改名、联动删除、业务引用保护用例的变量全名 |
| `PRO_PROJECT`、`PRO_BLANK_PROJECT`、`PRO_TEMPLATE` | 已导入、空白、含触发器的 Pro 工程 |
| `TIA_PROJECT`、`TIA_SMALL_PROJECT`、`TIA_RAW` | 含 System 数据文件的两个 PLC 工程及采集器导出目录 |
| `TIA_MANIFEST`、`TIA_CACHE_RECEIPT`、`STU_CACHE` | 同源符号清单、缓存回执文件及隔离缓存目录 |
| `TIA_COLLECTOR` | 可选的已核验采集器，仅测试管道协议 |
| `STU_REPLAY_DIR`、`STU_FIELD_DIR`、`STU_EMPTY_CACHE`、`STU_LATER_CACHE` | 可选的目录回放包、末通道删除样本及两次符号快照 |
| `STU_BATCH_DIR`、`STU_BATCH_RUN` | 可选的混合批次回放包和包内运行 ID |

实盘断言依赖特定的工程结构、通道和变量数量。请按 [测试用例](../tests/) 准备专用副本。工程文件、台账、连接回执、缓存、日志和备份仅保留在本机，请勿随源代码发布。

服务仅监听 `127.0.0.1`。客户端可通过 `/api/health` 检查健康状态，按递增事件 ID 轮询 `/api/events?since_id=0`。HTTP 支持配置本机工程、设备行和命名规则。工具路径、外部接口地址和原厂连接只能由本机配置提供。

## 同步真实工程

**开启自动监听后，方案 A 可以直接写入真实工程，包括删除符合条件的变量。** 初次使用建议先在隔离副本上执行手工扫描并查看变更计划。

默认 `auto` 优先使用已核实进程身份和工程路径的在线连接。Stu 自动发现已打开的工程，Pro 使用已配置的连接。无匹配连接时，只有无锁且可独占访问的工程才能离线读写。可按平台指定 `online_stu`、`online_pro`、`offline_mcs` 或 `offline_mcp`。尚未支持写入的驱动只允许比对和导出变更表，`execution_mode` 为 `read_only`。

升级旧台账时，原先使用虚拟通道的绑定会切到 `auto`，相应的旧映射和旧备份归档，原监听暂停。核对真实工程和设备后再开启监听。服务重启会恢复已启用的监听。博图监听按文件元数据判断是否保存，待落盘稳定后触发扫描。

下例使用独立台账登记一组演示工程并生成计划。请将 `examples` 下的两个示例路径替换为已有工程副本，并核对设备名。扫描时引擎会核验设备驱动，为 S7Plus 缓存同源清单和 AGLink 符号，为 FreeTag 保留导出的 XML 摘要。

```powershell
$db = "engine/state/demo.sqlite3"
$plc = (Resolve-Path -LiteralPath ./examples/PLC/Demo.ap21).Path
$hmi = (Resolve-Path -LiteralPath ./examples/HMI/Demo.MCS).Path
python -m engine.cli binding-add --db $db --binding-id demo --name 演示工程 --plc-project $plc --hmi-project $hmi --device 设备0
python -m engine.cli scan demo --db $db
python -m engine.cli runs demo --db $db
python -m engine.cli backups demo --db $db
```

### 查看和提交变更

- 手工扫描默认只生成计划。方案 A 监听到保存后自动执行符合条件的变更。方案 B 由用户勾选提交。
- 引擎按 PLC 目标与当前设备通道、实时库变量比较。上次台账用于识别改名和保留别名锁。重新扫描、修改绑定或回滚会使旧计划失效。
- 用 `python -m engine.cli apply demo --db $db --run-id <运行编号> --item-ids diff_001 diff_002 --dry-run` 预览选中项。`applied_count` 表示可执行数量。移除 `--dry-run` 后会写入真实工程。省略 `--item-ids` 时只处理尚未执行的安全项。
- 变量名采用目标驱动的原厂格式，详见[架构规格第 6.5 节](../docs/ARCHITECTURE_AND_SPEC.md)。发生重名或超过当前桥接版本的写入上限时，引擎会说明原因，保留原始名称供核对。
- 默认 `cascade_rename` 同步修改通道和实时库名。别名已锁定或显式指定 `keep_hmi_alias` 时保留原名。在线 Stu 对符合条件的改名和同类修改复用原实时库变量。跨类型大类或超出原地改名能力时，重建的变量可能改变位置和 ID。
- 删除、撤销可见和清理孤儿变量会联动删除已核实的关联通道。系统变量、通讯状态以及受保护或未知设备的关联不可删除。发现画面或策略引用时不自动删除。Stu 在线删除不支持强制忽略业务引用，请先处理引用并重新扫描。
- 常规 Stu 在线增删改在当前会话中完成。仅空白设备首次关联等明确授权的初始化流程涉及关闭和重开。离线提交会核验 12 表，之后请在原厂编辑器中编译。只有核实原厂 F4 零错误才会返回 `native_compile_verified=true`。
- 使用 `python -m engine.cli rollback demo --db $db --backup-id <备份编号>` 回滚。引擎独立校验原件和同名 `.bak`，同卷暂存后逐文件原子置换，最后恢复主文件。多文件恢复中发生异常时执行补偿恢复。

## 接入采集器

未提供 `raw_root` 时，按 Release、Debug 顺序查找 `collectors/TiaOpennessCollector/bin/<配置>/net48/TiaOpennessCollector.exe`。也可通过 CLI 的 `--collector` 指定可信路径。默认只附着已打开的目标 TIA 工程。每次导出将上次的 `collector_receipt.json` 作为增量索引，`--force-full` 可跳过复用。

已有导出目录通过 `--raw-root` 只读加载。离线监听演练时可在 `plc_filter.raw_root` 配置该路径。还支持 `include_containers`、`exclude_containers`、`include_prefixes`、`exclude_prefixes`。即使 DB 的 XML 未变，UDT 或标签属性变化也会进入差异计算。
