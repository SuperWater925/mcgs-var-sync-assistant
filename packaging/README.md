# 昆仑通态变量同步助手

[![GNU AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](../LICENSE)
[GitHub 仓库](https://github.com/SuperWater925/mcgs-var-sync-assistant) · [v0.1.0 发行页](https://github.com/SuperWater925/mcgs-var-sync-assistant/releases/tag/v0.1.0) · [使用手册](../README.md)

## Windows x64 便携发行包

本项目与 `bridges/mcgs-engineering/` 中的自研桥接源码采用 GNU AGPL-3.0。便携包附带[协议全文](../LICENSE)和[第三方说明](../THIRD_PARTY_NOTICES.md)。包中不附 Python、.NET、桥接组件、第三方运行时、用户工程或台账。发行包不包含西门子或昆仑通态的原厂安装介质、DLL 或 CHM。

| 发布文件 | 用途 |
| --- | --- |
| `mcgs-var-sync-assistant-v0.1.0-win-x64-portable.zip` | 桌面端、采集器、Python 引擎、启停与校验工具 |
| `mcgs-var-sync-assistant-v0.1.0-source.zip` | 完整源码，含桥接脚本、桥接组件源码、测试和构建工具。无本机桥接安装时需要此包 |
| `SHA256SUMS.txt` | 两个 ZIP 的 SHA-256。请从可信发布渠道获取 |

## 收到 ZIP 后

使用 PowerShell 7 或 Windows PowerShell 5.1。在下载目录执行以下命令，逐个核对摘要与文件名。校验成功后，将所需 ZIP 分别解压到用户可写的新目录，不要相互覆盖。

```powershell
Get-Content -LiteralPath .\SHA256SUMS.txt
Get-FileHash -Path .\mcgs-var-sync-assistant-v0.1.0-*.zip -Algorithm SHA256 |
    Select-Object Hash, Path | Format-List
```

安装 Python 3.11+（含 SQLite）、.NET 8 Windows Desktop Runtime 和 .NET Framework 4.8。没有本机桥接安装时，请在**同版源码根目录**执行以下命令，然后在同一 PowerShell 会话切换到便携包根目录。后续启动可在用户自己的启动脚本里设置这一变量。

```powershell
$env:MCGS_ENGINEERING_ROOT = (Resolve-Path -LiteralPath '.\bridges\mcgs-engineering').Path
```

在**便携包根目录**执行以下命令。首次校验应早于启动，以免把后续生成的台账误作额外文件。

```powershell
.\Verify-Bundle.ps1
.\packaging\Doctor.ps1
.\scripts\Start-PlcMcgsSync.ps1 -DryRun
```

1. **校验发行包。** `Verify-Bundle.ps1` 按 `bundle-manifest.json` 检查每个文件的长度与 SHA-256，并核对必需的引擎源文件、根目录 `LICENSE` 和 `THIRD_PARTY_NOTICES.md`。缺失、内容变化、清单外文件、重复记录或链接均会失败。加 `-Json` 可获得结构化结果。清单可检出内容变化，不能证明发布者身份。
2. **体检电脑。** `Doctor.ps1` 检查 Python 3.11+ 和内存 SQLite 查询、.NET 8 桌面运行时、.NET Framework 4.8、两端 Release 产物、技能和 Stu + Pro 整合包、V18 至 V21 PublicAPI、当前登录令牌的 Openness 本地组、McgsStu / McgsPro / iFA Evolution 路径以及 18765 端口。它只读本地文件、配置和 TCP 监听表，不连接博图或已运行的服务，也不执行安装或修复。
3. **预览启动。** `-DryRun` 显示健康检查地址与启动计划，不连接端口、不启动进程。准备好后执行 `.\scripts\Start-PlcMcgsSync.ps1`，只需引擎时加 `-EngineOnly`，直接进入托盘时加 `-Minimized`。引擎和桌面端共用 `-Port` 指定的端口，默认 18765。退出托盘后，使用 `.\scripts\Stop-PlcMcgsSync.ps1` 停止本目录启动的引擎。自定义端口时，停止命令也要传入同一端口。日常操作详见[根说明](../README.md)。

本机默认使用 `127.0.0.1:18765`，日常启动无需手填接口地址或额外授权参数。需要隔离预览时，可选用空闲端口，例如 18766。预期桌面参数为 `--port 18766 --minimized`。体检工具仍只读检查默认端口的监听状态。

```powershell
.\scripts\Start-PlcMcgsSync.ps1 -DryRun -Port 18766 -Minimized
```

### 窗口置顶与系统消息提醒

主窗口底栏与托盘右键菜单提供两个独立开关。修改任一开关后，两处的勾选状态同步更新。

| 底栏 | 托盘菜单 | 默认值 | 保存字段 |
| --- | --- | --- | --- |
| 窗口置顶 | 窗口置顶 | 关闭 | `always_on_top` |
| 系统消息提醒 | 弹出系统消息 | 开启 | `system_notifications_enabled` |

置顶后，主窗口保持在普通窗口前方。工程设置窗口和确认框归属主窗口，文件与文件夹选择框归属发起操作的窗口。关闭消息提醒只停用系统气泡，监控、同步和软件内状态显示照常运行。

两项选择保存在当前用户的 `%LOCALAPPDATA%\PlcMcgsSync\ui-settings.json`，重启后沿用。此文件不随便携包分发。

### 第一次绑定真实工程

1. **选工作副本。** 在「同步工程」点「＋ 添加工程」，用「查找 CPU」和「查找设备」核对 PLC、触摸屏、设备名称与驱动。单 CPU 可留空，多台时请明确选择。工程已有变量时，保存设置后可点「识别已有变量」。
2. **区分两种设置。** 「写入方式」默认「自动模式」（`auto`）。Stu 自动发现已打开的目标工程，Pro 使用已配置的匹配连接。工程未打开且能独占访问时，可离线备份、写入并回读 12 张表。「同步方式」设为「自动同步」时，「立即同步」和自动监控都可能执行符合条件的零引用删除。首次使用建议选「手动确认」。
3. **先对比再写入。** 点「仅对比查看」，在「变量对比」核对名称、类型、注释和画面使用情况。确认所选行后依次点「写入前检查」「同步已选变量」。任务在后台处理，进度见「最近活动」。如遇超时，请先核对「同步记录与恢复」和「诊断信息」，不要连续提交。只读驱动可对比并导出结果。

### 本版同步范围

- **注释与库名。** 多语言注释优先选用非空简体中文，其次为其他中文、美国英语和其余语言。未提供注释时保留已有内容，明确的空注释可能清空原文。新库名按 `<设备名>_<原厂通道路径>` 生成，保留标签表或 DB 层级。当前 Stu 及已核验长名能力的 Pro S7Plus 在线桥创建变量时支持 512 字节 UTF-16LE（256 个 UTF-16 单元），不截断或附加哈希。详见[注释同步说明](../README.md#注释如何同步)和[原厂库名示例](../README.md#如何核对原厂库名)。
- **McgsStu v2 零关闭在线增删改。** S7Plus 和 FreeTag 支持删除任意位置的用户变量，也可将无业务引用变量的改名、类型或权限变更与新增、删除、注释更新合并提交。单条通道绑定、类型大类不变且新库名符合原厂原地改名规则（最多 64 个字符）时，助手保留原实时库行位置和 ID，解除旧通道绑定、原地改名后再绑新通道。类型大类变化或新名不符合该规则时，需通过预检后重建，行位置与 ID 可能变化。仍有业务引用或跨设备绑定、涉及通讯状态或系统变量、证据不全时拒绝删除或替换。详见[在线增删改与限制](../README.md#mcgsstu-v2-在线增删改不关闭工程)。
- **检查保存结果。** 删除后先做原厂 F4。保存时先写 `ObjData`，若发生编号重排，再次执行 F4 刷新 `ch.obj_id`，核对绑定后写 `WndDevice`。回读在线目录和磁盘 12 张表，通过核验后同步更新 SQLite 中保留变量的 ID。混合批次先完成实际删除，后续原地改名沿用重排后的行位置和 ID。各阶段分别保存，若中途失败，请核对原请求和备份，切勿直接重放。

### 如何复用连接和缓存

首次博图查找或导出会按需启动常驻采集器 `daemon`，同一工程可复用连接。请保留定版采集器和配置文件，首次连接仍须核对 Openness 授权。Stu 客户端和 S7Plus G2 符号转换复用各自的常驻 Worker，减少重复启动开销。Stu 请求串行执行，工作进程超时或通信失败后不自动重放写入。Jet 直读在校验后的副本中读取设备与实时库，按需扩展到引用检查。写入前仍核对完整前像。XML、解析结果与 S7Plus 符号缓存按来源和指纹复用，缓存与台账不随包分发。

源码目录执行 `.\scripts\Verify-All.ps1 -IncludePackaging` 时，采集器检查只对独立子进程执行 `ready → ping → shutdown`，核对零附着和退出码 0。本版包含 777 项 Python 测试，报告将实际通过与按环境跳过的数量分列。Release SelfTest 覆盖 1,319 项断言，UiCheck 静态检查 167 处文案、窗口置顶与系统消息提醒两个开关、弹窗归属及非模态操作要求。整体验收不连接真实编辑器，不执行现场热删或实机 F4。

### 如何读体检结果

| 等级 | 处理建议 |
| --- | --- |
| OK | 该项本机检查通过。Openness 组成员资格和 EXE 哈希均不能代替博图应用访问授权。 |
| WARN | 某个平台未就绪、整合包未确认或端口有监听。按实际使用的功能处理。体检不会为判断端口用途主动建立连接。 |
| FAIL | 核心依赖或程序缺失、损坏。按给出的中文建议修复后重查。 |

出现 FAIL 时退出码为 1，仅有 OK 或 WARN 时为 0。体检只读核对磁盘和本机环境，写入前仍须确认当前会话实际加载的引擎及其能力。

- **找不到解析脚本。** 首先检查 `MCGS_ENGINEERING_ROOT`，再核对已有的本机安装和仓内 `bridges/mcgs-engineering/`。所选根目录应直接包含 `scripts/`。显式指定目录时不会自动改用其他版本。便携包内没有这棵源码树。
- **只有桥接源码。** 缺少外部整合包时体检会提醒。解析脚本就绪不能证明在线写入可用。工程操作需要自行准备获授权的软件、匹配的设备驱动和数据库访问组件。Stu 在线删除和替换要求已验证的 v2 引擎。使用已安装的 Codex 或 Gemini 桥接指针时，两端还须与当前发行版一致。
- **Pro ABI 和模板。** 在线适配所需的版本参考资料及运行文件、用于新建工程和部分离线测试的 `blank-project*.json` 模板都不随源码或便携包分发。请按[桥接构建说明](https://github.com/SuperWater925/mcgs-var-sync-assistant/blob/v0.1.0/bridges/mcgs-engineering/README.md)准备相应的本机材料。资料不完整时不要执行写入。

| 本版配套文件 | SHA-256 |
| --- | --- |
| 便携包 `TiaOpennessCollector.exe` | `9705BD959DE63CD783867ED2876080482764450B8A424AD67C3A993C9C74D09E` |
| 便携包 `PlcMcgsSync.App.exe` | `FA08383A34641469C4E59A8430AF971274E6B7160D12CAC7D44F07F98E30A9A3` |
| 便携包 `PlcMcgsSync.App.dll` | `60EBA3C3C91625FA80B8A59A7E64E0651CD8CE888C68E695978CCF85E6D92540` |
| 外部技能 `McgsStuBusinessEngine.dll` | `29a367732df11cf2ec843023c289e7d8ee16247f019e5cc69b79b2bf71584f8c` |
| 外部技能 `McgsEngineering.Portable.dll` | `e71adbb8104367a487e963ad05721738e10456dea0702f374c4647a6cab4ba83` |

```powershell
.\packaging\Doctor.ps1 -Json
.\packaging\Doctor.ps1 -ReportOut "$env:TEMP\PlcMcgsSync-doctor.json"
```

只有显式指定 `-ReportOut` 才会写报告。请放在包目录外。报告包含本机路径，转发前请核对。已有文件须为同格式 Doctor 报告才会被替换。

## 桌面快捷方式和登录启动

无参数时不创建链接。先看计划，再选择需要的操作。

```powershell
.\packaging\Install-Shortcuts.ps1 -DesktopShortcut -AutoStartTray -DryRun
.\packaging\Install-Shortcuts.ps1 -DesktopShortcut
.\packaging\Install-Shortcuts.ps1 -AutoStartTray
.\packaging\Install-Shortcuts.ps1 -Uninstall -AutoStartTray
.\packaging\Install-Shortcuts.ps1 -Uninstall
```

- 桌面链接为 `PlcMcgsSync.lnk`。当前用户 Startup 文件夹中的 `PlcMcgsSync-Tray.lnk` 用于登录时启动。两者均调用此目录的 `scripts\Start-PlcMcgsSync.ps1`。无需管理员权限，不写注册表。
- 桌面链接按默认方式打开主窗。登录启动链接隐藏 PowerShell 控制台，并将 `-Minimized` 传给脚本，脚本再将 `--port 18765 --minimized` 传给桌面端。需要支持这两项参数的新版桌面端。
- 在原位置升级后，对原登录链接执行 `-AutoStartTray -DryRun`。若预览为 `Update`，再执行 `-AutoStartTray` 可补上托盘参数。工具只升级标识、位置、目标和参数均符合旧版的链接，已手工改过参数的链接会被保留。
- `-Uninstall` 不指定类型时删除属于当前目录的两种链接。移动发行包前先卸载旧链接，再在新位置创建。程序数据不随链接删除。同名但归属不符时工具会保留原链接并报告冲突。
- `-TargetDir` 将两种链接都放在指定目录，可用于隔离验证。卸载时传入同一个目录。以下命令不会改真实桌面或启动文件夹。

```powershell
$testDir = Join-Path $env:TEMP ('PlcMcgsSync-links-' + [guid]::NewGuid().ToString('N'))
.\packaging\Install-Shortcuts.ps1 -DesktopShortcut -AutoStartTray -TargetDir $testDir
.\packaging\Install-Shortcuts.ps1 -Uninstall -TargetDir $testDir
[IO.Directory]::Delete($testDir, $false)
```

## 从源码构建发行包

以下工具仅随源码提供。按[从源码构建](../README.md#从源码构建)准备标准 Release 输出，在源码根目录执行。打包期间不要更新源码和 Release 文件。

```powershell
$out = '.\dist\mcgs-var-sync-assistant-v0.1.0-win-x64-portable'
.\packaging\Build-PortableBundle.ps1 -OutDir $out -Zip
.\packaging\Verify-Bundle.ps1 -BundleRoot $out
```

默认输出到 `%TEMP%\PlcMcgsSync-Portable`，`-Zip` 在同级生成同名 ZIP 并报告 ZIP 哈希。使用 `-Force` 可替换通过完整性检查的旧包。含运行数据的目录请保留，改用新的输出位置。为避免将旧 ZIP 误认为新包，更新已有压缩包时请再次指定 `-Zip`。

构建器只复制现有产物，不调用编译器。定版文件的 SHA-256 见[体检说明](#如何读体检结果)。本地重编产物可能与定版哈希不同，哈希不符或采集器目录混入 Siemens DLL 时会停止。发行包保留采集器及配置、WPF 运行文件、引擎 Python 源文件和 `G2SymbolProbe.cs` 探针源码、启停脚本、体检和快捷方式工具、独立校验脚本、必需清单、根说明、本说明、架构文档、AGPL-3.0 全文及第三方说明。桥接源码、构建与测试脚本、调试符号、缓存、工程快照、运行状态和数据库不入便携包。

### 桌面端取自哪个目录

构建器固定使用 `app/PlcMcgsSync.App/bin/Release/net8.0-windows/`，仅复制 `PlcMcgsSync.App.exe`、`PlcMcgsSync.App.dll`、`PlcMcgsSync.App.deps.json` 和 `PlcMcgsSync.App.runtimeconfig.json`。预检要求文件齐全、非空、目录及文件无重解析点，且配置匹配 .NET 8 桌面运行时。缺件会停止打包。构建器不会搜索 `bin/TrackR/`、Debug 或其他临时构建目录，也不会自动重编或切换版本。

标准 Release 与包内的桌面端 EXE、DLL 都要核对定版哈希。DLL 还要检查「窗口置顶」、`Topmost`、`always_on_top`、「系统消息提醒」「弹出系统消息」、`system_notifications_enabled` 和 `ui-settings.json`。其他检查覆盖 CPU 和设备查找、驱动查询、执行状态标记，以及「识别已有变量」「仅对比查看」「立即同步」「同步记录与恢复」等中文文案。静态检查通过后，实际窗口层叠、托盘交互和弹窗显示仍需另行验收。

### 引擎必需清单

构建器、便携自检、独立校验和体检共用 [Portable-Requirements.psd1](Portable-Requirements.psd1)。本版 `RequiredEngineModules` 共 71 项，含 70 份 Python 源文件和 `engine/adapters/hmi/G2SymbolProbe.cs`。新增的 `engine/bridge_paths.py` 负责查找外部桥接和驱动目录。构建前逐项检查，缺失时列出路径并停止。构建器与独立校验脚本也会拦截未列入必需清单的引擎源码，即使其哈希与发行清单一致。新增依赖时请同步更新必需清单，再运行双版本自检。

| 本版能力 | 相关必需模块举例 |
| --- | --- |
| 注释与属性更新 | `comments.py`、`variable_comments.py`、`stu_comments.py`、`stu_comment_proof.py`、`mcgs_pro_comments.py`、`stu_updates.py` |
| Stu 在线删除、原地改名与回读 | `stu_inplace.py`、`stu_delete.py`、`stu_delete_capability.py`、`stu_delete_proof.py`、`stu_sync_receipts.py` |
| 目录检查、编号重排与失效映射识别 | `stu_catalog_guard.py`、`stu_reindex.py`、`stale_mappings.py` |
| 清洁关闭与文件等价核验 | `stu_lifecycle.py`、`stu_equivalence.py`、`jet_inventory.py` |
| 常驻进程与同步提速 | `tia_daemon.py`、`g2_daemon.py`、`stu_daemon.py`、`stu_python.py`、`stu_fast_sync.py`、`tool_runner.py`、`parallel_scan.py`、`sync_trace.py` |

清单中的 `generatedUtc` 记录 UTC 打包时间，`fileCount` 与 `totalBytes` 统计被校验的文件，`files` 逐项记录相对路径、字节数与 SHA-256。校验脚本本身也在清单内。清单不计算自身，本版 `fileCount` 为 88，ZIP 内另有 `bundle-manifest.json`，合计 89 个文件。

### 双版本无头回归

```powershell
pwsh.exe -NoProfile -NonInteractive -File .\packaging\Test-PortableBundle.ps1
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\packaging\Test-PortableBundle.ps1
```

自检在隔离临时目录验证体检报告、打包和覆盖、解压、排除规则、同长度改动识别、启动预览与便携目录体检。解压后逐个核对四个桌面端文件与标准 Release 的 SHA-256，并复核两份 DLL 的接口和中文文案。

缺件回归逐一移除 71 个源文件，构建器应在生成目录或 ZIP 前拦截每个缺件（`MissingModulesRejected=71`）。即便同时从发行清单里删除对应记录，独立校验也应逐项发现遗漏（`ManifestOmissionsRejected=71`）。

启动预览只选空闲的非默认端口（优先 18766），不访问 18765 服务。分别用 `-Minimized` 和 `-EngineOnly` 执行 `-DryRun`，核对托盘模式的端口透传及仅引擎模式的命令。

自检还会创建两种隔离链接，回读并确认只有登录链接含 `-Minimized`，验证旧版链接升级、冲突保护、重复安装和卸载。结束时清除本轮临时目录，复核源采集器和桌面 DLL 哈希。自检不打开应用，不接入在线工程。启动预览只验证参数传递，桌面端实际托盘行为需在允许操作界面时另行核验。
