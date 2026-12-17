# 昆仑通态变量同步助手

[![GNU AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](../LICENSE)
[GitHub 仓库](https://github.com/SuperWater925/mcgs-var-sync-assistant) · [发行页](https://github.com/SuperWater925/mcgs-var-sync-assistant/releases) · [使用手册](../README.md)

## Windows x64 开箱即用绿色版

**完整解压，双击 `启动-昆仑通态变量同步助手.cmd`。免装 Python，免装 .NET 8，内置自研桥接。** 日常使用只需绿色版 ZIP 和 Windows 自带的 PowerShell 5.1，无需另下源码或安装开发工具。

| 发布文件 | 用途 |
| --- | --- |
| `mcgs-var-sync-assistant-v0.1.4-win-x64-portable.zip` | 绿色版。含自包含桌面端、采集器、嵌入式 Python 3.14.7、同步引擎、Stu v2 和 Pro 长名桥接、运行资料及校验工具 |
| `mcgs-var-sync-assistant-v0.1.4-source.zip` | 给开发者的源码、测试和构建工具。含自研桥接源码，需另备发布资产 |
| `SHA256SUMS.txt` | 两个 ZIP 的 SHA-256。请从可信发布渠道获取 |

**核对版本时请分开看三处。** ZIP 文件名和绿色版桥接目录内 `turnkey-location.json`、`bundle/bundle.json` 的 `release` 对应整包发行版 `v0.1.4`。桌面端和博图采集器的 PE 产品版本为 `0.1.3`，文件版本和托管程序集版本均为 `0.1.3.0`。桌面「诊断信息」按程序集显示桌面版本，另列引擎接口版本 `0.1.0`，对应 `GET /api/health` 的 `version`。

本项目与 `bridges/mcgs-engineering/` 的自研代码采用 [GNU AGPL-3.0](../LICENSE)。运行时许可见[第三方说明](../THIRD_PARTY_NOTICES.md)。包中无用户工程、台账或西门子、昆仑通态的原厂安装介质、DLL、CHM、驱动或运行时。采集博图、读写组态工程和连接设备仍需[相应厂商软件、授权和本机组件](../README.md#运行环境与桥接组件)。

**从旧版升级。** 请解压到新目录，保留旧目录中的台账和备份。先等旧版任务结束，再退出旧版桌面端，运行旧目录里的 `停止-昆仑通态变量同步助手.cmd`。从新版目录双击启动脚本。若端口仍由另一目录的服务占用，启动器会提示核对服务路径，避免把新窗口接到旧引擎上。

**沿用台账时请先重新扫描。** 核对工程、设备和监控设置，点「仅对比查看」刷新 S7Plus 原生路径缓存。涉及删除、改名或解绑的旧计划若缺少当前版本要求的完整扫描和通道归属证据，预检和提交都会中止。请在新对比结果中重新选择。

## 收到 ZIP 后

在下载目录用 Windows PowerShell 5.1 或 PowerShell 7 核对下载文件的摘要与文件名。确认来源可信、校验成功后，如 Windows 标记了来自网络的文件，可在 ZIP 属性中选择「解除锁定」。

```powershell
Get-Content -LiteralPath .\SHA256SUMS.txt
Get-FileHash -Path .\mcgs-var-sync-assistant-v0.1.4-*.zip -Algorithm SHA256 |
    Select-Object Hash, Path | Format-List
```

在 Windows 文件资源管理器中右键单击绿色版 ZIP，选择「全部解压缩」，将内容解压到可写的新目录。目录名可以包含中文和空格。**只解压一次。请勿解压、移动或删除 `pro-source-pack.zip`**，程序会直接读取这个内包。

**遇到 `0x80010135`（路径太长）时**，请从发行页重新下载同一版本最新的 ZIP 和 `SHA256SUMS.txt`，核对摘要后换用较浅的新目录，例如 `D:\工具\变量同步`。Windows 解压时还会计入目标目录和分隔符。请勿跳过报错的文件或覆盖解压不完整的旧目录。

**首次启动前使用严格校验。** 已从可信渠道核对外层 ZIP 摘要后，可在解压根目录运行以下命令。`-Strict` 会拒绝含台账、日志等运行数据的目录。日常复查可省略此选项，允许保留指定位置的运行数据。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Verify-Bundle.ps1 -Strict
```

**独立复核时**，请在另一份已核验的同版源码根目录执行下列命令，将 `-BundleRoot` 指向待验目录。保留可信源码的配套清单和辅助脚本。若另有可信构建回执，可追加 `-ManifestSha256` 并传入回执中的 `manifestSha256`。请勿从待验目录取脚本或计算期望摘要来证明该目录的来源。

```powershell
.\packaging\Verify-Bundle.ps1 -BundleRoot 'D:\工具\变量同步' -Strict -Json
```

| 双击根目录文件 | 用途 |
| --- | --- |
| `环境体检-Doctor.cmd` | 查看内置运行时、桥接、厂商软件及端口状态。窗口停留供查看 |
| `启动-昆仑通态变量同步助手.cmd` | 启动引擎并打开桌面端。核对服务实例、程序目录及台账后复用 |
| `安装桌面快捷方式.cmd` | 为当前用户创建桌面快捷方式。登录时自动启动需单独设置 |
| `停止-昆仑通态变量同步助手.cmd` | 停止本目录启动脚本登记的默认端口引擎。请先等任务完成，再从托盘退出桌面端 |

也可直接双击 `app\PlcMcgsSync.App\bin\Release\net8.0-windows\PlcMcgsSync.App.exe`。请保留整包目录结构。桌面端自行启动的服务不生成启动脚本的 PID 记录，退出桌面端后仍可复用。若要用停止 CMD 管理服务，请从启动 CMD 或本工具安装的快捷方式启动。

`Verify-Bundle.ps1` 按 `bundle-manifest.json` 检查文件长度和 SHA-256，并核对必需模块、`LICENSE` 和 `THIRD_PARTY_NOTICES.md`。缺件、空的引擎模块、摘要不符、未声明的发布文件、重复记录或链接均会失败。加 `-Json` 可获得结构化结果。

默认服务地址为 `127.0.0.1:18765`。命令行启动可用 `-Minimized` 直接进入托盘，或用 `-EngineOnly` 仅启动引擎。使用自定义端口时，停止命令要传入同一端口。显式传入的 `-DbPath` 必须与实际台账一致。旧服务缺少 `code_root` 等身份信息时，请先核对旧目录或使用独立端口。以下命令只预览参数，不连接端口、不启动进程。

```powershell
.\scripts\Start-PlcMcgsSync.ps1 -DryRun -Port 18766 -Minimized
```

### 首次启动或托盘还原后显示「未连接」

1. **检查文件。** 未指定解释器时，桌面端依次查找 `runtime\python\python.exe`、项目内的 `.venv` 或 `venv` 和系统 PATH 中的 Python。若解压不完整，请重新解压整个绿色包。
2. **点「重新连接」。** 桌面端首次打开、以托盘模式启动和点击「重新连接」共用同一套检查。仅当本地端口拒绝连接且未指定服务 URL 时，桌面端才尝试后台启动服务。单次健康检查限时 15 秒，冷启动等待期为 60 秒，期间会重试连接。响应慢或返回 HTTP 错误时不会另起一份引擎。
3. **查看「诊断信息」。** 若桌面端启动的服务提前退出，可查看退出码和标准错误输出末尾的内容。若从 CMD 启动时出错，请查看控制台提示及 `engine\state\engine.18765.err.log`。使用其他端口时请替换文件名中的端口号。

桌面端和启动脚本都使用 `-B -X utf8 -m engine.cli serve` 启动 Python，启用 UTF-8 以兼容中文路径和日志。启动脚本识别 `serve` 前后的 `--db`、`--db-path` 和 `--collector`。例如 `engine.cli --db X serve --port N` 与 `engine.cli serve --port N --db X` 均可核验。遇到无法识别的额外参数时，脚本会说明原因并拒绝复用。

**无法确认监听进程时，启动脚本会中止。** 脚本先查 `Get-NetTCPConnection`，查不到时再用 `netstat -ano`。两种查询均不可用、找不到唯一监听 PID 或 PID 与健康响应不一致时，即使健康检查成功也不会启动桌面端。已有服务保持运行。若核验失败的是脚本本次新建的进程，脚本只回收该子进程。请先恢复系统监听查询能力，再重试。

若使用过程中服务实例发生变化，请关闭旧表单，点「重新连接」并再次核对工程和台账。桌面端暂停自动重连，也不会自动重交旧请求。提交结果不明时，请先刷新「同步记录与恢复」。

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
2. **区分两种设置。** 「写入方式」默认「自动模式」（`auto`）。Stu 和 Pro 均可自动发现已打开的目标工程。工程未打开且能独占访问时，可离线备份、写入并回读工程表。「同步方式」设为「自动同步」时，「立即同步」和自动监控都可能执行符合条件的零引用删除。首次使用建议选「手动确认」。
3. **先对比再写入。** 点「仅对比查看」，在「变量对比」核对名称、类型、注释和画面使用情况。确认所选行后依次点「写入前检查」「同步已选变量」。任务在后台处理，进度见「最近活动」。如遇超时，请先核对「同步记录与恢复」和「诊断信息」，不要连续提交。只读驱动可对比并导出结果。

### 本版同步范围

- **多台 PLC 和多个设备。** S7Plus 仅在唯一匹配时互认 CPU 短名和限定名。跨站同名 CPU 请选「站点名/CPU 名」。即使只填短名或留空，站点不符时也会拒绝匹配。McgsPro 改绑时要求原通道和新通道同属目标根，回读时核对其他 CPU 的通道槽未变。
- **改名与旧导出回放。** 博图变量表改名后，若同一 CPU 和软件单元内仍有可能对应的成员，McgsStu 会保留整组共享通道。回放汇川旧版成对导出的 JSON 和 XML 时，若缺少程序实例证据，保留相关通道和共享变量 ID，交由人工核对。
- **McgsPro 兼容性。** 支持 Pro 13.0 实时库的变长字符串向量。遇到 12 字节空名 `TLV 10` 时，在唯一有效根和缓存身份一致的前提下推断 CPU，保留原始载荷。查找设备先读隔离副本，文件锁阻止读取时再查询在线目录。
- **名称和路径。** 生成库名时将连字符等不适用的标点转换为下划线。博图不同软件单元或文件夹中的同名符号须分别核对。层级证据不足时会报告冲突，不能仅凭名称和类型推断改名。
- **采集和对比。** 博图已打开工程和后台副本都要确认已保存且导出完整，才能更新正式缓存。汇川和 PLCopen 按控制器核对程序声明与实例。切换汇川读取方式或接口地址后，桌面端清除旧导出目录。在线读取由服务进程所有者[配置 OpenAPI 工具](../README.md#汇川-openapi-工具配置)。
- **审核清理范围。** 核对全部关联通道和本次获批解绑路径。旧记录中的点号可能属于设备名，桌面端保留有歧义的引用，不默认选中相应的删除项。McgsStu 共享变量仍有有效通道、绑定清单不全或任一路径归属不明时，禁止整组删除。
- **注释与库名。** 多语言注释优先选用非空简体中文，其次为其他中文、美国英语和其余语言。未提供注释时保留已有内容，明确的空注释可能清空原文。新库名按 `<设备名>_<原厂通道路径>` 生成，保留标签表或 DB 层级。当前 Stu 及已核验长名能力的 Pro S7Plus 在线桥创建变量时支持 512 字节 UTF-16LE（256 个 UTF-16 单元），不截断或附加哈希。详见[注释同步说明](../README.md#注释如何同步)和[原厂库名示例](../README.md#如何核对原厂库名)。
- **McgsStu v2 在线增删改。** 先核对系统变量、状态槽和业务引用。保持原变量身份时可单独改绑选中通道。原地改名须符合原厂标识符规则和 256 个 UTF-16 单元的长度限制。类型大类变化或重建可能改变行位置和 ID。详见[在线增删改](../README.md#mcgsstu-v2-在线增删改不关闭工程)。
- **检查保存结果。** 删除后先做原厂 F4。保存时先写 `ObjData`，若发生编号重排，再次执行 F4 刷新 `ch.obj_id`，核对绑定后写 `WndDevice`。回读在线目录和磁盘上的工程表，通过核验后同步更新 SQLite 中保留变量的 ID。混合批次先完成实际删除，后续原地改名沿用重排后的行位置和 ID。各阶段分别保存，若中途失败，请核对原请求和备份，切勿直接重放。

### S7Plus 离线预检

v0.1.4 改进了 McgsPro 精简缓存中 UDT 实例和数组成员的识别。数据块移入多层分组后，助手核对完整目录、成员布局和缓存来源。无法确认整块归属时，请重新扫描并核对工程，不要手工删去路径中的分组名称。

在绿色版根目录用 PowerShell 预检授权副本。请替换示例路径和设备名，确认本机已安装匹配的驱动及数据库访问组件。设备名有重复时请填写完整父子路径。`--import-all` 选择全部数据路径，`--dry-run` 只生成预检资料，不写输出工程。

```powershell
.\runtime\python\python.exe -B -X utf8 .\bridges\mcgs-engineering\scripts\sync_plc_to_hmi_offline.py `
    --driver siemens-s7plus --tia-project '.\示例\控制器.ap21' `
    --hmi '.\示例\触摸屏.MCP' --device-name '设备1' --import-all --dry-run
```

从博图工程生成缓存时，命令行使用配套的 G2 探针。对 V21 及更高版本，只有驱动返回 `0xFFFA0075` 且没有根节点和输出时，才尝试在隔离副本上使用 `.ap20` 别名。超时或已有部分输出时不重试。已有同一工程快照的缓存回执可通过 `--cache-receipt` 指定，复用前仍核对来源和摘要。

预检成功时，查看报告中的 `preflight_only` 或 `no_changes` 及 `mcs_written=false`。桥接调用 PowerShell 脚本时使用 `-NoProfile -ExecutionPolicy Bypass`，仅作用于相应子进程，不更改系统执行策略。

### 如何复用连接和缓存

**博图工程选择。** 支持 V14 SP1 / V15 / V15.1 / V16–V21，对应 `.ap14` / `.ap15` / `.ap15_1` / `.ap16`–`.ap21`。版本路由已做离线验证，实际采集需安装相应的 Openness。查找 CPU 遇到权限不足时，请以普通权限打开博图，或以管理员身份启动助手。若博图打开了其他工程，按提示中的完整路径核对同名副本。只读查找允许刚打开工程时的时间戳更新，导出仍检查工程版本。

**McgsPro 在线自动发现。** 文件锁阻止副本读取时，先使用预设连接，否则按路径、进程号和启动时间匹配在线实例。多个实例同时打开同一工程时，请核对目标，避免误选。

首次博图查找或导出会按需启动常驻采集器 `daemon`，同一工程可复用连接。请保留配套采集器和配置文件，首次连接仍须核对 Openness 授权。Stu 客户端和 S7Plus G2 符号转换复用各自的常驻 Worker，减少重复启动开销。Stu 请求串行执行，工作进程超时或通信失败后不自动重放写入。Jet 直读在校验后的副本中读取设备与实时库，按需扩展到引用检查。写入前仍核对完整前像。XML、解析结果与 S7Plus 符号缓存按来源和指纹复用，缓存与台账不随包分发。

### 如何读体检结果

| 等级 | 处理建议 |
| --- | --- |
| OK | 该项本机检查通过。Openness 组成员资格和 EXE 哈希均不能代替博图应用访问授权。 |
| WARN | 某个平台未就绪、整合包未确认或端口有监听。按实际使用的功能处理。体检不会为判断端口用途主动建立连接。 |
| FAIL | 核心依赖或程序缺失、损坏。按给出的中文建议修复后重查。 |

出现 FAIL 时退出码为 1，仅有 OK 或 WARN 时为 0。体检只读核对磁盘和本机环境，写入前仍须确认当前会话实际加载的引擎及其能力。

- **运行时。** 绿色版应识别到 `runtime\python\python.exe`、内存 SQLite 查询、自包含 .NET 8 桌面运行时和内置 Stu / Pro 业务组件。轻量包则需本机 Python 3.11+、.NET 8 Windows Desktop Runtime 和配套桥接目录。WindowsApps 商店别名不能代替 Python 解释器。
- **找不到解析脚本。** 检查显式配置或 `MCGS_ENGINEERING_ROOT`。默认使用包内 `bridges/mcgs-engineering/`，其中 `turnkey-location.json` 按相对路径指向 `bundle/`。如果文件缺失或损坏，请完整重新解压。
- **原厂条件。** 体检另查 .NET Framework 4.8、采集器、已安装的 PublicAPI、Openness 本地组、McgsStu / McgsPro / iFA Evolution 目录与 18765 端口的监听表，不连接博图或已运行的服务。使用前请核对相应授权、驱动和数据库访问组件。
- **Pro ABI 和模板。** 绿色版提供匹配的 ABI 参考资料和运行文件。源码包独立构建时，须按[桥接构建说明](https://github.com/SuperWater925/mcgs-var-sync-assistant/blob/main/bridges/mcgs-engineering/README.md)另备资料。新建工程和部分离线测试需要的 `blank-project*.json` 模板不随包分发。

用以下命令查看体检 JSON 或将报告保存到包目录外。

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

以下工具仅随源码提供。按[从源码构建](../README.md#从源码构建)准备标准 Release 输出，在源码根目录执行。两种模式都核验本次构建的引擎源文件和两份协议说明，并将 `packaging/launchers/` 下四个 CMD 复制到包根目录。两种模式都不会重编采集器。摘要不符或采集器目录混入 Siemens DLL 时停止。

### 正式绿色版

构建机使用 PowerShell、Python 3.11+、.NET SDK 和配套的 x64 .NET 8.0+ 桌面运行时。准备独立的只读资产目录，通过 `-BridgeStagingDir` 指定。下面以系统临时目录中的 `PlcMcgsSync-OOB` 为例，路径可替换。

```powershell
$assets = Join-Path $env:TEMP 'PlcMcgsSync-OOB'
$out = '.\dist\mcgs-var-sync-assistant-v0.1.4-win-x64-portable'
$receipt = .\packaging\Build-PortableBundle.ps1 -Standalone -BridgeStagingDir $assets -OutDir $out -Zip
.\packaging\Verify-Bundle.ps1 -BundleRoot $out -Strict -ManifestSha256 $receipt.manifestSha256
pwsh -NoProfile -File .\packaging\Test-StandaloneBundle.ps1 -ZipPath "$out.zip"
```

| 资产目录下的路径 | 本版需要的输入 |
| --- | --- |
| `runtime/python/` | Python 3.14.7 嵌入式发行版、Capstone 5.0.9、Pillow 13.0.0 及各自许可证。包内 `python3*._pth` 使用相对路径加载项目根目录与桥接脚本 |
| `bundle/engine/` | 自研共享桥和 Stu / Pro 业务组件，含业务引擎、传输组件和各自的清单。请保持文件内容不变 |
| `pro-assets/` | `abi-adapter/catalogs/` 中的 `reference.json.gz`、`source-addresses.json` 和可选的 `build-modules.json`，以及 `delivery/source/` 中的 `source-and-dependency-manifest.json` 和 `artifacts/` 下的配套文件 |

本版暂存区还可使用已核验的 `pro-source-pack.zip` 和 `pro-source-public.json` 代替 `artifacts/`。两者必须同时放在 `pro-assets/delivery/source/`，原样复制并逐项核验，禁止混入原始资料或再次脱敏。若暂存区提供 `bundle/bundle.json`，其 `release` 须为 `v0.1.4`。本版沿用 v0.1.3 的传输桥、Stu 业务 DLL 和清单。Pro 业务 DLL、源码内包和配套清单须成套更新。

绿色版在独立目录中离线发布 `win-x64` 自包含桌面端，不覆盖工作区的 `bin/Release/`。构建器合并仓内桥接文件与配套资产，生成 `bundle/bundle.json` 和 `turnkey-location.json`。暂存区中与仓库同名的 Pro 清单须逐字节一致。请勿把生成的 `turnkey-location.json` 放入暂存区。外部发布资产和生成的 ZIP 不进入源码仓库。

**Pro 校验内包。** 使用原始资料时，构建器按 `source-and-dependency-manifest.json` 将仓内 `sources/` 源码与外部 `artifacts/` 资料写入 `bridges/mcgs-engineering/assets/pro-native-bridge/delivery/source/pro-source-pack.zip`。本版共 339 个成员，包含 178 份源码和 161 份配套文件。路径使用正斜杠，以 `sources/` 或 `artifacts/` 开头。内包采用 STORE，固定顺序和时间，不含目录条目。外层保留同级清单和 ABI 目录文件，省去这两棵深层文件树。

从原始资料生成内包时，构建器核对原始清单并清空静态资料中的本机帮助文件路径。若发生脱敏，`pro-source-public.json` 记录原始和发布摘要，原始清单保持不变。复用已脱敏的内包时，只核验并复制原件。外层相对路径上限为 120 个字符，本版允许清单中的最长相对路径为 109 个字符。

`Test-StandaloneBundle.ps1` 用 Windows PowerShell 5.1 的 `Expand-Archive` 解压至含中文和空格、长度至少 109 个字符的目录，再用空白用户目录、最小 PATH 和内置组件检查只读扫描。在线写入能力还需在实际编辑器中协商。

### 轻量包

不传 `-Standalone` 时仅复制配套文件，适合开发和快速回归。桌面端从 `app/PlcMcgsSync.App/bin/Release/` 内找到已生成的 .NET 8.0+ 桌面目标，取 EXE、DLL、`deps.json` 和 `runtimeconfig.json`。需另备系统 Python、.NET 8 Windows Desktop Runtime 和匹配的桥接组件。

```powershell
.\packaging\Build-PortableBundle.ps1 -OutDir .\dist\light -Zip
.\packaging\Verify-Bundle.ps1 -BundleRoot .\dist\light -Strict
```

默认输出到 `%TEMP%\PlcMcgsSync-Portable`，`-Zip` 在同级生成同名 ZIP 并报告摘要。使用 `-Force` 可替换通过完整性检查的旧包。含运行数据的目录请保留，改用新的输出位置。更新已有压缩包时请再次指定 `-Zip`。

### 引擎源码清单与桥接发布认证

`Portable-Requirements.psd1` 固定 71 个引擎文件，并列出关键模块、运行时、许可文件和 Pro 内包摘要。`Portable-AllowList.json` 分组限定自研源码、第三方组件、运行时和暂存桥接文件。新增文件或升级组件时先复核相应清单，构建器会拒绝未声明的文件。校验时即使文件和动态清单同时漏项，也会检测到与固定清单的差异。桌面程序的行为由 SelfTest 与 UiCheck 检验。

绿色版发布认证核对 `turnkey-location.json` 和 `bundle/bundle.json` 的 `release` 均为 `v0.1.4`，并调用 `turnkey_bundle.verify_complete(bundle_root, strict_release=True)`。外部目录的默认兼容读取不能代替发布认证。PowerShell 的 `-Strict` 另行控制运行数据检查。

- **引擎文件。** 轻量包和绿色版的 71 个引擎文件（70 个 Python 文件与 `G2SymbolProbe.cs`）均须存在且非空。即使同步修改了外层清单，`-Strict` 也必须拒绝零字节的 `engine/__init__.py`，服务从这个模块读取接口版本。
- **桥接初始化。** 发布时须有独立的源码索引和 Stu C# 编译输入，逐项核对源码集合与摘要。`bridges/mcgs-engineering/` 下的关键模块（含 `scripts/native/s7plus_aglink.py`）和初始化脚本 `assets/pro-native-bridge/portable-bridge/materialize.py` 都必须存在且非空。Python 的 `verify_delivery` 还会核对该脚本在允许清单和源码索引中的记录、长度与摘要。
- **组件与协议。** PowerShell 严格校验与 Python 发布认证都区分桥接组件字段名的大小写，并拒绝重复键。传输清单的长度字段为 `bytes`，不能换成 `Bytes` 或同时提供两种拼写。Pro 业务清单用 `size`，Stu DLL 的长度由外层文件清单记录。组件和来源的 SHA-256 必须由 64 个小写十六进制字符组成，且与实物摘要一致。传输层 `portable-bridge-manifest.json` 中的 `identity`（含 GUID）须与 `contract.json` 一致。
- **校验顺序。** `Verify-Bundle.ps1` 先完成逐文件校验，再按固定摘要核对校验器自身配套的辅助文件，最后加载辅助脚本。独立验包时以外部校验器所在目录为准。维护 `Portable-Requirements.psd1`、`Portable-Inventory.ps1`、`Portable-AllowList.ps1` 或 `Portable-AllowList.json` 后，请复核变更并同步更新 `Verify-Bundle.ps1` 中的固定摘要。

### 双版本无头回归

在独立源码目录执行 `pwsh.exe -NoProfile -NonInteractive -File .\scripts\Verify-All.ps1 -IncludePackaging`。其中采集器检查对独立进程执行 `ready → ping → shutdown`，核对零附着和退出码。采集器的 PoolChecks、打包 Python 套件和正式绿色版检验需另行运行。

本版[离线回归](../README.md#发行与无头验收)按测试条件分别统计。同一套件采用不同夹具或不同 PowerShell 宿主时，结果分别列出，不重复计数。

- 主套件共 1,326 项，1,285 项通过，41 项跳过。
- 桥接套件共 798 项。无模板时通过 694 项、跳过 104 项。仅提供两个 JSON 空白模板时通过 797 项、跳过 1 项。另提供合成的 McgsStu 工程时通过 798 项、跳过 0 项。
- 打包与启动器 Python 测试在 PowerShell 7 和 Windows PowerShell 5.1 下各通过 51 / 51 项，其中打包 27 项、启动器 24 项。
- SelfTest 通过 3,515 项检查，含 412 次模拟 HTTP 交互。UiCheck 通过 471 项检查，覆盖 174 条 XAML 文案。PoolChecks 通过 1,154 项离线断言。

以下命令分别在两种 PowerShell 宿主中检查轻量包。

```powershell
pwsh.exe -NoProfile -NonInteractive -File .\packaging\Test-PortableBundle.ps1
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\packaging\Test-PortableBundle.ps1
```

在源码根目录运行 `python -B -X utf8 -m unittest discover -s packaging -v` 可单独回归打包和启动器。将环境变量 `PLCMCGSSYNC_TEST_POWERSHELL` 指向 `pwsh.exe` 或 `powershell.exe` 的完整路径，可分别核对两种宿主的命令行识别。

`Test-StandaloneBundle.ps1` 仅用于本机可信构建。脚本在解压副本中模拟删光 Stu C# 源文件、漏掉桥接索引、写错长度或 GUID 和替换辅助脚本等情况。即使重新生成外层清单，两种宿主下的外部校验器也应拒绝大小写错用、重复键、大写组件摘要、零字节 `engine/__init__.py`，以及缺失或空的桥接初始化脚本。副本恢复后再用内置 Python 验证实例请求头和接口响应。

轻量包自检在隔离临时目录验证体检报告、打包和覆盖、解压、允许清单、同长度改动识别、启动预览与便携目录体检。解压后逐个核对桌面端文件与本次 Release 输出的 SHA-256。

用 `.\packaging\Test-RequiredFiles.ps1` 逐项模拟 71 个引擎文件缺失、清单漏登和文件置空。加 `-ZipPath` 并指定绿色版 ZIP 时，脚本还会读取包内实物，核对运行依赖、许可证和 Pro 内包。

启动预览只选空闲的非默认端口（优先 18766），不访问 18765 服务。分别用 `-Minimized` 和 `-EngineOnly` 执行 `-DryRun`，核对托盘模式的端口透传及仅引擎模式的命令。

自检还会创建两种隔离链接，回读并确认只有登录链接含 `-Minimized`，验证旧版链接升级、冲突保护、重复安装和卸载。结束时清除本轮临时目录，复核源采集器和桌面 DLL 哈希。自检不打开应用，不接入在线工程。启动预览只验证参数传递，桌面端实际托盘行为需在允许操作界面时另行核验。
