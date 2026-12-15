# 昆仑通态变量同步助手 · TiaOpennessCollector

本采集器位于 GitHub 仓库 `mcgs-var-sync-assistant` 的 `collectors/TiaOpennessCollector/`，通过 TIA Portal Openness 读取已保存的 PLC 变量。一次性命令向标准输出写一个 UTF-8 JSON 对象，成功时退出码为 0，参数错误为 2，其他失败为 1。常驻模式每条消息占一行。两种模式均将诊断信息写到标准错误。

采集器源码采用 GNU Affero General Public License v3.0（GNU AGPL-3.0，SPDX `AGPL-3.0-only`）。完整条款见[仓库根目录的 LICENSE](../../LICENSE)。仓库不提供西门子软件或 PublicAPI 程序集。

## 构建

在 Windows 上准备 .NET SDK、.NET Framework 4.8 Targeting Pack 和 TIA Portal V21 的 net48 PublicAPI。在仓库根目录打开 PowerShell，切换到采集器目录。下文的相对路径都以该目录为起点，另有说明的除外。

```powershell
Set-Location -LiteralPath .\collectors\TiaOpennessCollector
dotnet build .\TiaOpennessCollector.csproj -c Release
$exe = '.\bin\Release\net48\TiaOpennessCollector.exe'
```

项目默认使用标准安装目录。若 PublicAPI 安装在其他位置，可将环境变量 `TIA_OPENNESS_DIR` 设为包含 `Siemens.Engineering.Base.dll` 和 `Siemens.Engineering.Step7.dll` 的目录，再显式传给构建命令。采集器不会把这两个程序集复制到输出目录。

```powershell
dotnet build .\TiaOpennessCollector.csproj -c Release "-p:OpennessDir=$env:TIA_OPENNESS_DIR"
```

## 采集已授权的工程

以下命令会枚举或连接 TIA Portal。请先确认允许访问相应会话，并将 `$projectPath`、`$cpuName`、`$rawRoot` 分别设置为工程文件完整路径、目标 CPU 名称和独立缓存目录。

```powershell
& $exe list-sessions
& $exe inspect --project $projectPath --attach
& $exe export --project $projectPath --cpu $cpuName --out-dir $rawRoot --attach --force-full
& $exe export --project $projectPath --cpu $cpuName --out-dir $rawRoot --cache-index "$rawRoot\collector_receipt.json"
```

- `$projectPath` 为完整的 .ap18 至 .ap21 文件路径。默认只附着匹配该路径的会话。多台 CPU 时用 `--cpu` 指定软件名称。枚举进程时需要附着才能查询工程修改状态，若权限不足，无法读取的字段返回 null。
- 显式指定 `--allow-headless-open` 时仍优先附着。找不到匹配工程才将工程所在目录完整复制到 exe 旁的独立 `.snapshots` 子目录。只打开工作副本，结束时关闭并清理副本。需保证有写入工作副本的空间和权限。Openness 首次连接或可执行文件改变后可能需要交互授权。
- 采集器不编译、不修改、不保存工程。未保存的工程可 inspect，export 会拒绝。采集前后校验原路径的工程和 PEData 文件元数据，以及博图返回的修改状态与保存时间。异常时不会把不稳定的结果作为成功回执发布。
- `$rawRoot` 是独立于工程的专用缓存目录。接受完整回执或裸 `cache_index` 对象，默认读取输出目录上次的回执。完整回执还会核对工程和 CPU。无可靠时间戳、缺文件、SHA-256 不一致都会重新导出。只移除有缓存记录的过期 XML，未知 XML 触发 `UNMANAGED_CACHE`。缓存写入时会暂存变化文件，最后发布回执。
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
| `export` | 必填 `project`、`out_dir`，可选 `cpu`、`cache_index`、`force_full`、`allow_headless_open` | 原回执及 `reused_connection`、`connect_ms`、`collection_ms`。磁盘回执保持 v1 格式 |
| `disconnect` | 可选 `project`，省略或空值表示全部 | `disconnected` 为已释放的连接数 |
| `shutdown` | 无 | 先释放全部连接，再响应并以 0 退出。关闭 stdin 也会释放并退出，不另发响应 |

解析或采集失败会返回 `ok=false`、`error_code` 和 `error`，下一行仍可继续。只复用与工程完整路径和博图主版本匹配的附着句柄。复用前核对 PID、进程启动时间和当前工程路径，更新保存修订信息。每次采集重新读取 CPU 和块清单，连接失效最多重新附着一次。用户工程不会被保存或关闭。授权使用的无头隔离副本只存在于当前请求期间。

## 无需打开工程的检查

以下验证只使用无效参数、不存在的工程路径和内存测试会话。不会调用博图枚举、附着或打开工程。

```powershell
dotnet build TiaOpennessCollector.csproj -c Release -warnaserror
pwsh -NoProfile -File .\DaemonSmokeTest.ps1
dotnet build .\PoolChecks\PoolChecks.csproj -c Release -warnaserror
.\PoolChecks\bin\Release\net48\PoolChecks.exe
```

重编后可执行文件指纹会变化。首次实际枚举或附着可能触发博图重新授权。请在允许交互时再运行下方涉及博图的验收。

## 使用授权工程副本验收

`SmokeTest.ps1` 要求 PowerShell 7.5 或更高版本。默认执行构建、会话枚举和非法参数检查。若已用自定义的 `OpennessDir` 构建，可加 `-SkipBuild`。只有传入 `-Project` 才会执行完整导出和缓存复用检查。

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

`.smoke/`、`.snapshots/`、`bin/`、`obj/`、用户指定的缓存目录和原始回执都可能包含私有工程文件、绝对路径或设备信息。请勿随源码提交。分享问题时，使用虚构工程名、相对路径和必要的错误代码，并移除现场文件与身份信息。
