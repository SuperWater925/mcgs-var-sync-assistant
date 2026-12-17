# 昆仑通态变量同步助手 · TiaOpennessCollector

本采集器位于 GitHub 仓库 `mcgs-var-sync-assistant` 的 `collectors/TiaOpennessCollector/`，通过 TIA Portal Openness 读取已保存的 PLC 变量。一次性命令向标准输出写一个 UTF-8 JSON 对象，成功时退出码为 0，参数错误为 2，其他失败为 1。常驻模式每条消息占一行。两种模式均将诊断信息写到标准错误。

采集器源码采用 GNU Affero General Public License v3.0（GNU AGPL-3.0，SPDX `AGPL-3.0-only`）。完整条款见[仓库根目录的 LICENSE](../../LICENSE)。仓库不提供西门子软件或 PublicAPI 程序集。

## 构建

在 Windows 上准备 .NET SDK 和 .NET Framework 4.8 Targeting Pack。编译和脱机验证无需安装博图。在仓库根目录打开 PowerShell，切换到采集器目录。下文的相对路径都以该目录为起点，另有说明的除外。

```powershell
Set-Location -LiteralPath .\collectors\TiaOpennessCollector
dotnet build .\TiaOpennessCollector.csproj -c Release
$exe = '.\bin\Release\net48\TiaOpennessCollector.exe'
```

实际采集时，程序会从 32 位及 64 位注册表、已安装产品目录和常规安装位置发现 PublicAPI。也可用 `TIA_OPENNESS_DIR` 覆盖搜索范围，多个目录用分号分隔，既可指向 Portal 安装目录，也可指向 PublicAPI 或程序集所在目录。只应指定可信安装目录。

采集器按程序集名称、完整四段版本和 PublicKeyToken 校验身份。V14 SP1 至 V20 使用单体 API，V14 SP1 对应 `14.0.1.0`，V15 和 V15.1 单独路由。V21 要求同目录的 Base 和 Step7 版本及令牌匹配，并核对 Step7 对 Base 的引用。首个候选加载失败时会尝试同版本的其他候选。能识别工程后缀的版本只有列入上述允许范围才会加载。

## 采集已授权的工程

以下命令会枚举或连接 TIA Portal。请先确认允许访问相应会话，并将 `$projectPath`、`$cpuName`、`$rawRoot` 分别设置为工程文件完整路径、目标 CPU 名称和独立缓存目录。

```powershell
& $exe list-sessions
& $exe inspect --project $projectPath --attach
& $exe export --project $projectPath --cpu $cpuName --out-dir $rawRoot --attach --force-full
& $exe export --project $projectPath --cpu $cpuName --out-dir $rawRoot --cache-index "$rawRoot\collector_receipt.json"
```

- 识别 `.ap`、`.als`、`.ams` 和 `.zap` 后接数字版本及可选次版本的工程，如 `.ap15_1`、`.als22`。保留 `tia_major_version` 和精确的 `tia_version_key`。默认仅附着到路径匹配的工程。无权访问的进程会在会话列表内单独报告 `TIA_ACCESS_DENIED`。
- CPU 可用软件名、站点名或 `站点名/软件名` 选择。若命中多台 CPU 则返回 `CPU_AMBIGUOUS`。inspect 和 export 均提供 `device_name`、`plc_name`、`cpu_name` 与 `qualified_name`。限定名由站点名和软件名用斜杠连接，站点名为空时沿用软件名。同名软件的 `cpu_name` 使用限定名。名称以双连字符开头时可使用 `--cpu=--示例`。
- `--allow-headless-open` 允许在未匹配到会话时复制工程到临时目录或本地应用数据目录，可用 `TIA_SNAPSHOT_DIR` 指定首选位置。归档只复制单文件，并调用 Openness 的 Retrieve 还原到隔离目录。只关闭并清理自建副本，首次连接可能需要交互授权。
- 采集器不编译、不修改、不保存原工程。inspect 可读取未保存工程。export 可用 `--allow-unsaved` 预览未保存内容。attach 和 headless 两种模式使用相同规则。只有 `project.is_modified` 明确为 false 且采集完整时才更新正式缓存。true 和 null 均为只读预览，禁用缓存复用。null 表示保存状态未知，此时 `capture.save_state_known` 为 false。`saved_revision_stable` 仅表示采集期间保存修订未变化。
- `$rawRoot` 为专用缓存目录。接受完整回执或裸 `cache_index`，默认读取上次回执。无可靠时间戳、缺文件或摘要不一致时重新导出。 `--force-full` 可重建损坏的索引，无法确认归属的旧 XML 保留在 `.recovered-*` 内。并发写入仍由独占文件锁保护。
- 只有明确匹配已知保护或不一致错误的 DB 才可记入 `skipped_blocks`。权限、导出接口、XML 或磁盘错误会使整个导出批次失败。目录读取失败记录到 `capture.catalog_errors`，每项含 `scope`、`path`、`code`、`reason`。存在跳过块、目录错误或 `capture.incomplete_reasons` 时，`capture.complete` 为 false。不要将部分清单用于判定 PLC 已删除变量。
- 仅完整且非预览的结果可更新正式缓存。预览与不完整结果各自保存在 `$rawRoot/.preview-<32 位小写十六进制标识>` 下，`removed_count` 为零。调用方应核验返回的 `raw_root` 是本次请求的目录或符合上述条件的直属子目录，再从该位置读取 `collector_receipt.json`、XML 和附属清单。旧正式回执及文件保持不变。预览目录可在使用完毕后清理。
- 不同软件单元内的同名表按单元区分，`cache_index` 含 `unit_name`、`source_name` 及与权限侧文件对应的 `name`。
- inspect 的 DB、标签表、UDT 清单及 export 的 `cache_index` 均用 `folder_path` 保存从父到子的分组名数组。顶层为 `[]`，软件单元名称单独保存在 `unit_name` 中。分组移动、改名或旧索引缺少该字段时，即使对象时间戳未变，也会重新导出对应条目。
- DB 使用 ModifiedDate，UDT 取 ModifiedDate 与 InterfaceModifiedDate 的较晚值，变量表支持 ModifiedTimeStamp。每次导出均从原生 API 重读 PLC 标签外部权限和工艺对象清单。工艺对象仅提供 typed_inventory.json，不能据此确认可用的 HMI 通道。

## 常驻模式 `daemon`

用管道启动 `bin\Release\net48\TiaOpennessCollector.exe daemon`。标准输入与输出采用 UTF-8 JSON Lines，主线程按到达顺序逐条处理并立即刷新输出。调用方应同时排空标准错误。启动只发现已安装的 PublicAPI 版本，不枚举或附着博图。下面是使用虚构进程号的就绪行示例。

```json
{"ok":true,"schema":"tia-openness-collector/v1","command":"daemon","event":"ready","pid":1234,"installed_versions":[21]}
```

每个请求携带 `id` 和 `command`，响应原样返回 `id`。布尔开关使用 JSON 的 `true` 和 `false`，默认关闭。

| command | 请求字段 | 响应 |
| --- | --- | --- |
| `ping` | 无 | 进程 `pid` 和 `attached_sessions`，每项含 `project`、`tia_major_version`、`process_id` |
| `list-sessions` | 无 | 同一次性命令。读取工程修改状态时可能申请附着授权 |
| `inspect` | 必填 `project`，可选 `allow_headless_open` | 原清单及 `reused_connection`、`connect_ms`、`inventory_ms` |
| `export` | 必填 `project`、`out_dir`，可选 `cpu`、`cache_index`、`force_full`、`allow_headless_open`、`allow_unsaved` | 原回执及 `reused_connection`、`connect_ms`、`collection_ms`。磁盘回执保持 v1 格式 |
| `disconnect` | 可选 `project`，省略或空值表示全部 | `disconnected` 为已释放的连接数 |
| `shutdown` | 无 | 先释放全部连接，再响应并以 0 退出。关闭 stdin 也会释放并退出，不另发响应 |

解析或采集失败会返回 `ok=false`、`error_code`、`error` 和 `open_projects` 数组，下一行仍可继续。错误码优先于路径文本。工程列表按绝对路径过滤、去重和排序，无可用路径时为 `[]`。只复用与工程完整路径和博图版本键匹配的附着句柄。复用前核对 PID、进程启动时间和当前工程路径，更新保存修订信息。每次采集重新读取 CPU 和块清单，连接失效最多重新附着一次。用户工程不会被保存或关闭。授权使用的无头隔离副本只存在于当前请求期间。

## 无需打开工程的检查

以下验证只使用无效参数、不存在的工程路径和模拟会话。先构建两个项目，`DaemonSmokeTest.ps1` 会调用 PoolChecks 的 `--folder-probe` 和 `--save-state-probe`，回读分组、缓存迁移及两种模式下的保存状态。不会调用博图枚举、附着或打开工程。

```powershell
dotnet build TiaOpennessCollector.csproj -c Release -warnaserror
dotnet build .\PoolChecks\PoolChecks.csproj -c Release -warnaserror
pwsh -NoProfile -File .\DaemonSmokeTest.ps1
.\PoolChecks\bin\Release\net48\PoolChecks.exe
```

重编后可执行文件指纹会变化。首次实际枚举或附着可能触发博图重新授权。请在允许交互时再运行下方涉及博图的验收。

## 使用授权工程副本验收

`SmokeTest.ps1` 要求 PowerShell 7 或更高版本。默认执行构建及纯脱机检查。已构建采集器和 PoolChecks 时可加 `-SkipBuild`。只有传入 `-Project` 才会执行完整导出和缓存复用检查。

```powershell
.\SmokeTest.ps1
.\SmokeTest.ps1 -Project $projectPath -Cpu $cpuName -ExerciseCache
```

指定工程后，脚本先复制工程目录，再让采集器使用隔离的副本。可选的 `-ExerciseCache` 在测试输出中模拟时间戳变化、XML 损坏、索引缺失和过期 XML。脚本清除临时工程，保留本次回执和缓存。检查结果保存在本目录的 `.smoke/` 子目录中。

## 独立核对导出清单

`VerifyManifest.py` 读取上一步生成的证据目录，默认调用随仓库提供的[清单解析模块](../../bridges/mcgs-engineering/scripts/tia_manifest_model.py)，不会启动 TIA Portal。仅执行会话枚举不会生成校验所需的导出文件。

脚本按以下顺序选择模块所在目录。

1. 命令行参数 `--scripts` 指定的目录。
2. 环境变量 `TIA_MANIFEST_SCRIPTS` 指定的目录。
3. 仓库内的 `bridges/mcgs-engineering/scripts/`。默认位置由校验脚本自身的位置确定，与启动目录无关。

前两项若传入相对路径，则相对于当前工作目录解析。显式指定的目录若缺少模块，脚本会报错退出。将 `$run` 设为带工程执行时打印的 `Evidence directory` 路径，`$scriptsDir` 设为外部模块的目录。

```powershell
python -B -X utf8 .\VerifyManifest.py $run
# 如需改用其他可信版本，可选择以下两种方式之一。
python -B -X utf8 .\VerifyManifest.py $run --scripts $scriptsDir
# 后续可直接使用当前会话的环境变量，并附加同步服务的解析检查。
$env:TIA_MANIFEST_SCRIPTS = $scriptsDir
python -B -X utf8 .\VerifyManifest.py $run --engine
```

基本校验会比对完整和增量导出索引、最终回执、工程版本、XML 文件集合及 SHA-256，并核对数据块、变量表、自定义类型清单和 PLC 标签权限。可选的 `--engine` 还需要仓库中的 `engine` 包及其运行依赖，会检查回执格式、两次解析的记录数与 XML 缓存命中数。

## 公开分享前

`.smoke/`、`bin/`、`obj/`、用户指定的缓存目录和原始回执都可能包含私有工程文件、绝对路径或设备信息。请勿随源码提交。分享问题时，使用虚构工程名、相对路径和必要的错误代码，并移除现场文件与身份信息。
