# 昆仑通态变量同步助手

[![GNU AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](../LICENSE)
[GitHub 仓库](https://github.com/SuperWater925/mcgs-var-sync-assistant) · [v0.1.1 发行页](https://github.com/SuperWater925/mcgs-var-sync-assistant/releases/tag/v0.1.1) · [使用手册](../README.md)

## Windows x64 开箱即用绿色版

**完整解压，双击 `启动-昆仑通态变量同步助手.cmd`。免装 Python，免装 .NET 8，内置自研桥接。** 日常使用只需绿色版 ZIP 和 Windows 自带的 PowerShell 5.1，无需另下源码或安装开发工具。

| 发布文件 | 用途 |
| --- | --- |
| `mcgs-var-sync-assistant-v0.1.1-win-x64-portable.zip` | 绿色版。含自包含桌面端、采集器、嵌入式 Python 3.14.7、同步引擎、Stu v2 和 Pro 长名桥接、运行资料及校验工具 |
| `mcgs-var-sync-assistant-v0.1.1-source.zip` | 给开发者的源码、测试和构建工具。含自研桥接源码，需另备发布资产 |
| `SHA256SUMS.txt` | 两个 ZIP 的 SHA-256。请从可信发布渠道获取 |

本项目与 `bridges/mcgs-engineering/` 的自研代码采用 [GNU AGPL-3.0](../LICENSE)。运行时许可见[第三方说明](../THIRD_PARTY_NOTICES.md)。包中无用户工程、台账或西门子、昆仑通态的原厂安装介质、DLL、CHM、驱动或运行时。采集博图、读写组态工程和连接设备仍需[相应厂商软件、授权和本机组件](../README.md#运行环境与桥接组件)。

## 收到 ZIP 后

在下载目录用 Windows PowerShell 5.1 或 PowerShell 7 核对下载文件的摘要与文件名。确认来源可信、校验成功后，如 Windows 标记了来自网络的文件，可在 ZIP 属性中选择「解除锁定」。

```powershell
Get-Content -LiteralPath .\SHA256SUMS.txt
Get-FileHash -Path .\mcgs-var-sync-assistant-v0.1.1-*.zip -Algorithm SHA256 |
    Select-Object Hash, Path | Format-List
```

在 Windows 文件资源管理器中右键单击绿色版 ZIP，选择「全部解压缩」，将内容解压到可写的新目录。目录名可以包含中文和空格。**只解压一次。请勿解压、移动或删除 `pro-source-pack.zip`**，程序会直接读取这个内包。

**遇到 `0x80010135`（路径太长）时**，请从发行页重新下载同一版本最新的 ZIP 和 `SHA256SUMS.txt`，核对摘要后换用较浅的新目录，例如 `D:\工具\变量同步`。本版绿色包外层最长相对路径为 109 个字符，Windows 解压时还会计入目标目录和分隔符。请勿跳过报错的文件或覆盖解压不完整的旧目录。

在**解压根目录**先校验，再从下表选择操作。首次校验应早于启动，以免把运行后生成的台账误作额外文件。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Verify-Bundle.ps1
```

| 双击根目录文件 | 用途 |
| --- | --- |
| `环境体检-Doctor.cmd` | 查看内置运行时、桥接、厂商软件及端口状态。窗口停留供查看 |
| `启动-昆仑通态变量同步助手.cmd` | 启动引擎并打开桌面端。已有健康服务时复用 |
| `安装桌面快捷方式.cmd` | 为当前用户创建桌面快捷方式。登录时自动启动需单独设置 |
| `停止-昆仑通态变量同步助手.cmd` | 停止本目录启动脚本登记的默认端口引擎。请先等任务完成，再从托盘退出桌面端 |

也可直接双击 `app\PlcMcgsSync.App\bin\Release\net8.0-windows\PlcMcgsSync.App.exe`。请保留整包目录结构。桌面端自行启动的服务不生成启动脚本的 PID 记录，退出桌面端后仍可复用。若要用停止 CMD 管理服务，请从启动 CMD 或本工具安装的快捷方式启动。

`Verify-Bundle.ps1` 按 `bundle-manifest.json` 检查文件长度和 SHA-256，并核对必需模块、`LICENSE` 和 `THIRD_PARTY_NOTICES.md`。缺失、内容变化、清单外文件、重复记录或链接均会失败。加 `-Json` 可获得结构化结果。清单可检出内容变化，发布来源需另行核实。

默认服务地址为 `127.0.0.1:18765`。命令行启动可用 `-Minimized` 直接进入托盘，或用 `-EngineOnly` 仅启动引擎。使用自定义端口时，停止命令要传入同一端口。以下命令只预览参数，不连接端口、不启动进程。

```powershell
.\scripts\Start-PlcMcgsSync.ps1 -DryRun -Port 18766 -Minimized
```

### 首次启动或托盘还原后显示「未连接」

1. **检查文件。** 绿色版优先使用 `runtime\python\python.exe`。缺少该文件时才查找系统 PATH 中的 Python，跳过 WindowsApps 商店别名。若解压不完整，请重新解压整个绿色包。
2. **点「重新连接」。** 桌面端首次打开、以托盘模式启动和点击「重新连接」共用同一套检查。仅当本地端口拒绝连接时，桌面端才尝试后台启动服务，并等待约 15 秒。响应慢或返回 HTTP 错误时不会另起一份引擎。
3. **查看「诊断信息」。** 若桌面端启动的服务提前退出，可查看退出码和标准错误输出末尾的内容。若从 CMD 启动时出错，请查看控制台提示及 `engine\state\engine.18765.err.log`。使用其他端口时请替换文件名中的端口号。

桌面端和启动脚本都使用 `-B -X utf8 -m engine.cli serve` 启动 Python，启用 UTF-8 以兼容中文路径和日志。启动脚本核对监听进程时，若无法使用 `Get-NetTCPConnection`，会改查 `netstat -ano`。两种查询都不可用时，脚本会核对新进程是否仍在运行和本地服务是否健康。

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
2. **区分两种设置。** 「写入方式」默认「自动模式」（`auto`）。Stu 和 Pro 均可自动发现已打开的目标工程。工程未打开且能独占访问时，可离线备份、写入并回读 12 张表。「同步方式」设为「自动同步」时，「立即同步」和自动监控都可能执行符合条件的零引用删除。首次使用建议选「手动确认」。
3. **先对比再写入。** 点「仅对比查看」，在「变量对比」核对名称、类型、注释和画面使用情况。确认所选行后依次点「写入前检查」「同步已选变量」。任务在后台处理，进度见「最近活动」。如遇超时，请先核对「同步记录与恢复」和「诊断信息」，不要连续提交。只读驱动可对比并导出结果。

### 本版同步范围

- **注释与库名。** 多语言注释优先选用非空简体中文，其次为其他中文、美国英语和其余语言。未提供注释时保留已有内容，明确的空注释可能清空原文。新库名按 `<设备名>_<原厂通道路径>` 生成，保留标签表或 DB 层级。当前 Stu 及已核验长名能力的 Pro S7Plus 在线桥创建变量时支持 512 字节 UTF-16LE（256 个 UTF-16 单元），不截断或附加哈希。详见[注释同步说明](../README.md#注释如何同步)和[原厂库名示例](../README.md#如何核对原厂库名)。
- **McgsStu v2 零关闭在线增删改。** S7Plus 和 FreeTag 支持删除任意位置的用户变量，也可将无业务引用变量的改名、类型或权限变更与新增、删除、注释更新合并提交。单条通道绑定、类型大类不变且新库名符合原厂原地改名规则（最多 64 个字符）时，助手保留原实时库行位置和 ID，解除旧通道绑定、原地改名后再绑新通道。类型大类变化或新名不符合该规则时，需通过预检后重建，行位置与 ID 可能变化。仍有业务引用或跨设备绑定、涉及通讯状态或系统变量、证据不全时拒绝删除或替换。详见[在线增删改与限制](../README.md#mcgsstu-v2-在线增删改不关闭工程)。
- **检查保存结果。** 删除后先做原厂 F4。保存时先写 `ObjData`，若发生编号重排，再次执行 F4 刷新 `ch.obj_id`，核对绑定后写 `WndDevice`。回读在线目录和磁盘 12 张表，通过核验后同步更新 SQLite 中保留变量的 ID。混合批次先完成实际删除，后续原地改名沿用重排后的行位置和 ID。各阶段分别保存，若中途失败，请核对原请求和备份，切勿直接重放。

### 如何复用连接和缓存

**博图工程选择。** 支持 V14 SP1 / V15 / V15.1 / V16–V21，对应 `.ap14` / `.ap15` / `.ap15_1` / `.ap16`–`.ap21`。版本路由已做离线验证，实际采集需安装相应的 Openness。查找 CPU 遇到权限不足时，请以普通权限打开博图，或以管理员身份启动助手。若博图打开了其他工程，按提示中的完整路径核对同名副本。只读查找允许刚打开工程时的时间戳更新，导出仍检查工程版本。

**McgsPro 在线自动发现。** 当 `.MCP` 已被编辑器锁定，「查找设备」可在线只读查询设备目录。助手优先使用预设连接，否则按路径、进程号和启动时间匹配实例。多个实例同时打开同一工程时，请先保留一个再重试。

首次博图查找或导出会按需启动常驻采集器 `daemon`，同一工程可复用连接。请保留定版采集器和配置文件，首次连接仍须核对 Openness 授权。Stu 客户端和 S7Plus G2 符号转换复用各自的常驻 Worker，减少重复启动开销。Stu 请求串行执行，工作进程超时或通信失败后不自动重放写入。Jet 直读在校验后的副本中读取设备与实时库，按需扩展到引用检查。写入前仍核对完整前像。XML、解析结果与 S7Plus 符号缓存按来源和指纹复用，缓存与台账不随包分发。

源码目录执行 `.\scripts\Verify-All.ps1 -IncludePackaging` 时，采集器检查只对独立子进程执行 `ready → ping → shutdown`，核对零附着和退出码 0。本版包含 819 项 Python 测试，常规隔离环境下 778 项通过、41 项因外部条件跳过。Release SelfTest 覆盖 1,352 项断言，含内置 Python 选择、启动参数、重连与诊断。UiCheck 静态检查 167 处文案、窗口置顶与系统消息提醒两个开关、弹窗归属及非模态操作要求。整体验收不连接真实编辑器，不执行现场热删或实机 F4。

### 如何读体检结果

| 等级 | 处理建议 |
| --- | --- |
| OK | 该项本机检查通过。Openness 组成员资格和 EXE 哈希均不能代替博图应用访问授权。 |
| WARN | 某个平台未就绪、整合包未确认或端口有监听。按实际使用的功能处理。体检不会为判断端口用途主动建立连接。 |
| FAIL | 核心依赖或程序缺失、损坏。按给出的中文建议修复后重查。 |

出现 FAIL 时退出码为 1，仅有 OK 或 WARN 时为 0。体检只读核对磁盘和本机环境，写入前仍须确认当前会话实际加载的引擎及其能力。

- **运行时。** 绿色版应识别到 `runtime\python\python.exe`、内存 SQLite 查询、自包含 .NET 8 桌面运行时和内置 Stu / Pro 业务组件。轻量包则需本机 Python 3.11+、.NET 8 Windows Desktop Runtime 和配套桥接目录。WindowsApps 商店别名不能代替 Python 解释器。
- **找不到解析脚本。** 显式配置与 `MCGS_ENGINEERING_ROOT` 优先于内置桥接。默认使用包内 `bridges/mcgs-engineering/`，`turnkey-location.json` 通过相对路径指向 `bundle/`。若内置文件缺失或损坏，请完整重新解压。仅在无内置包时才查找本机安装和源码目录。解析脚本就绪不能证明在线写入可用。
- **原厂条件。** 体检另查 .NET Framework 4.8、采集器、V14 SP1 至 V21 PublicAPI、Openness 本地组、McgsStu / McgsPro / iFA Evolution 目录与 18765 端口的监听表，不连接博图或已运行的服务。使用前请核对相应授权、驱动和数据库访问组件。
- **Pro ABI 和模板。** 绿色版提供匹配的 ABI 参考资料和运行文件。源码包独立构建时，须按[桥接构建说明](https://github.com/SuperWater925/mcgs-var-sync-assistant/blob/v0.1.1/bridges/mcgs-engineering/README.md)另备资料。新建工程和部分离线测试需要的 `blank-project*.json` 模板不随包分发。

| 本版配套文件 | SHA-256 |
| --- | --- |
| 两种包 `TiaOpennessCollector.exe` | `7CED8714A4FA5D84D2463917631C480A457409B6DF5302C1CD2C2EEEF73F2CCF` |
| 两种包 `PlcMcgsSync.App.exe` | `FDEB2A6BBD24B2E63A3C66AF5589195513810EC68F40EC1B9B25F3FA79CD6BF6` |
| 标准 Release 与轻量包 `PlcMcgsSync.App.dll` | `65DAA9CB73BEB0935A684D2612834C3FB58669570B605DA8D7ADF9AD9C159E3F` |
| 自包含绿色版 `PlcMcgsSync.App.dll` | `51E2CBB43D793B07CE8C8FEFDB6EEAA37BD40FF81DDE5C3E28E0A56D3350C277` |
| 绿色版 `McgsStuBusinessEngine.dll` | `29a367732df11cf2ec843023c289e7d8ee16247f019e5cc69b79b2bf71584f8c` |
| 绿色版 `McgsEngineering.Portable.dll` | `e71adbb8104367a487e963ad05721738e10456dea0702f374c4647a6cab4ba83` |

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

以下工具仅随源码提供。按[从源码构建](../README.md#从源码构建)准备标准 Release 输出，在源码根目录执行。两种模式都核验[定版摘要](#如何读体检结果)、71 个引擎源文件和两份协议说明，并将 `packaging/launchers/` 下四个 CMD 复制到包根目录。两种模式都不会重编采集器。摘要不符或采集器目录混入 Siemens DLL 时停止。

### 正式绿色版

构建机使用 PowerShell 7、.NET SDK 和配套的 x64 .NET 8.0.21 桌面运行时。准备独立的只读资产目录，通过 `-BridgeStagingDir` 指定。下面以系统临时目录中的 `PlcMcgsSync-OOB` 为例，路径可替换。

```powershell
$assets = Join-Path $env:TEMP 'PlcMcgsSync-OOB'
$out = '.\dist\mcgs-var-sync-assistant-v0.1.1-win-x64-portable'
.\packaging\Build-PortableBundle.ps1 -Standalone -BridgeStagingDir $assets -OutDir $out -Zip
.\packaging\Verify-Bundle.ps1 -BundleRoot $out
pwsh -NoProfile -File .\packaging\Test-StandaloneBundle.ps1 -ZipPath "$out.zip"
```

| 资产目录下的路径 | 本版需要的输入 |
| --- | --- |
| `runtime/python/` | Python 3.14.7 嵌入式发行版、Capstone 5.0.9、Pillow 13.0.0 及各自许可证。包内 `python314._pth` 使用相对路径加载项目根目录与桥接脚本 |
| `bundle/engine/` | 自研共享桥和 Stu / Pro 业务组件，共 5 个二进制文件与 3 份原始清单。请保持文件内容不变 |
| `pro-assets/` | `abi-adapter/catalogs/` 中的 `reference.json.gz`、`source-addresses.json`，以及 `delivery/source/` 中的 `source-and-dependency-manifest.json` 和 `artifacts/` 下 161 份配套文件 |

绿色版在独立目录中离线发布 `win-x64` 自包含桌面端，不覆盖工作区的 `bin/Release/`。包内桌面目录共 465 个文件，含 4 个应用文件、459 个运行时文件和 2 份许可说明。构建器合并仓内 485 个桥接文件与配套资产，生成 `bundle/bundle.json` 和 `turnkey-location.json`。仓内已有的两份 Pro 清单与资产目录中的配套版本须一致。外部发布资产和生成的 ZIP 不进入源码仓库。

**Pro 校验内包。** 构建器按 `source-and-dependency-manifest.json` 将仓内 178 份 `sources/` 源码与外部 161 份 `artifacts/` 资料写入 `bridges/mcgs-engineering/assets/pro-native-bridge/delivery/source/pro-source-pack.zip`。共 339 个条目，路径使用正斜杠，以 `sources/` 或 `artifacts/` 开头。内包采用 STORE，固定顺序和时间，不含目录条目。外层保留同级清单和两份 ABI 目录文件，省去这两棵深层文件树。

构建器先按原始清单验证全部输入。绿色包清空一份静态说明中的本机帮助文件路径，其他 338 份内容保留原字节。原始清单及预编译 DLL 保持不变。生成的便携校验器按文件名和固定的公开 SHA-256 校验这份说明，并保留原始摘要供依赖关系解析。内包和校验器一同纳入桥接目录的定版摘要。

**路径与隔离验收。** 构建器和 `Verify-Bundle.ps1` 均拒绝外层相对路径超过 120 个字符的文件。`Test-StandaloneBundle.ps1` 用 Windows 自带工具将绿色包解压至含中文和空格的深目录，逐项检查完整路径不超过 230 个字符。测试隔离用户目录，从 `PATH` 移除系统 Python、PowerShell 7 和 .NET，用 Windows PowerShell 5.1 体检、核对内置组件，并用内置 Python 验证 Pro 内包和 ABI 资料。随后在临时端口启动引擎，核对健康、驱动与只读扫描结果，再停止该实例并清理目录。该测试不启动桌面应用，不验证真实编辑器的在线写入。

### 轻量包

不传 `-Standalone` 时仅复制定版文件，适合开发和快速回归。桌面端从 `app/PlcMcgsSync.App/bin/Release/net8.0-windows/` 取 EXE、DLL、`deps.json` 和 `runtimeconfig.json`。需另备系统 Python、.NET 8 Windows Desktop Runtime 和匹配的桥接组件。

```powershell
.\packaging\Build-PortableBundle.ps1 -OutDir .\dist\light -Zip
.\packaging\Verify-Bundle.ps1 -BundleRoot .\dist\light
```

默认输出到 `%TEMP%\PlcMcgsSync-Portable`，`-Zip` 在同级生成同名 ZIP 并报告摘要。使用 `-Force` 可替换通过完整性检查的旧包。含运行数据的目录请保留，改用新的输出位置。更新已有压缩包时请再次指定 `-Zip`。

标准 Release 与包内的桌面端 EXE、DLL 都要核对定版哈希。DLL 还要检查 `EngineLauncher` 和内置 `runtime` 路径标记，以及「窗口置顶」、`Topmost`、`always_on_top`、「系统消息提醒」「弹出系统消息」、`system_notifications_enabled` 和 `ui-settings.json`。其他检查覆盖 CPU 和设备查找、驱动查询、执行状态标记，以及「识别已有变量」「仅对比查看」「立即同步」「同步记录与恢复」等中文文案。直接双击 EXE 的界面行为、实际窗口层叠、托盘交互和弹窗显示仍需另行验收。

### 引擎必需清单

构建器、便携自检、独立校验和体检共用 [Portable-Requirements.psd1](Portable-Requirements.psd1)。本版 `RequiredEngineModules` 共 71 项，含 70 份 Python 源文件和 `engine/adapters/hmi/G2SymbolProbe.cs`。`engine/bridge_paths.py` 负责查找内置或外部桥接和驱动目录。构建前逐项检查，缺失时列出路径并停止。构建器与独立校验脚本也会拦截未列入必需清单的引擎源码，即使其哈希与发行清单一致。新增依赖时请同步更新必需清单，再运行双版本自检。

| 本版能力 | 相关必需模块举例 |
| --- | --- |
| 注释与属性更新 | `comments.py`、`variable_comments.py`、`stu_comments.py`、`stu_comment_proof.py`、`mcgs_pro_comments.py`、`stu_updates.py` |
| Stu 在线删除、原地改名与回读 | `stu_inplace.py`、`stu_delete.py`、`stu_delete_capability.py`、`stu_delete_proof.py`、`stu_sync_receipts.py` |
| 目录检查、编号重排与失效映射识别 | `stu_catalog_guard.py`、`stu_reindex.py`、`stale_mappings.py` |
| 清洁关闭与文件等价核验 | `stu_lifecycle.py`、`stu_equivalence.py`、`jet_inventory.py` |
| 常驻进程与同步提速 | `tia_daemon.py`、`g2_daemon.py`、`stu_daemon.py`、`stu_python.py`、`stu_fast_sync.py`、`tool_runner.py`、`parallel_scan.py`、`sync_trace.py` |

`bundle-manifest.json` 的 `generatedUtc` 记录 UTC 打包时间，`fileCount` 与 `totalBytes` 统计被校验的文件，`files` 逐项记录相对路径、字节数与 SHA-256。清单计入校验脚本，排除清单自身。轻量包登记 92 个文件，绿色版登记 1,093 个文件，两个 ZIP 各另含一份清单。绿色版还按相对路径和逐文件摘要核对 `DesktopTree`、`PythonTree`、`BridgeTree` 三份目录摘要，分别覆盖 465、221、319 个文件。`pro-source-pack.zip` 在外层清单中计作一个文件。

### 双版本无头回归

```powershell
pwsh.exe -NoProfile -NonInteractive -File .\packaging\Test-PortableBundle.ps1
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\packaging\Test-PortableBundle.ps1
```

轻量包自检在隔离临时目录验证体检报告、打包和覆盖、解压、排除规则、同长度改动识别、启动预览与便携目录体检。解压后逐个核对四个桌面端文件与标准 Release 的 SHA-256，并复核两份 DLL 的接口和中文文案。

缺件回归逐一移除 71 个源文件，构建器应在生成目录或 ZIP 前拦截每个缺件（`MissingModulesRejected=71`）。即便同时从发行清单里删除对应记录，独立校验也应逐项发现遗漏（`ManifestOmissionsRejected=71`）。

启动预览只选空闲的非默认端口（优先 18766），不访问 18765 服务。分别用 `-Minimized` 和 `-EngineOnly` 执行 `-DryRun`，核对托盘模式的端口透传及仅引擎模式的命令。

自检还会创建两种隔离链接，回读并确认只有登录链接含 `-Minimized`，验证旧版链接升级、冲突保护、重复安装和卸载。结束时清除本轮临时目录，复核源采集器和桌面 DLL 哈希。自检不打开应用，不接入在线工程。启动预览只验证参数传递，桌面端实际托盘行为需在允许操作界面时另行核验。
