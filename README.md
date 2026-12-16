# 昆仑通态变量同步助手

[![GNU AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[GitHub 仓库](https://github.com/SuperWater925/mcgs-var-sync-assistant) · [下载 v0.1.1](https://github.com/SuperWater925/mcgs-var-sync-assistant/releases/tag/v0.1.1) · [便携包说明](packaging/README.md) · [第三方说明](THIRD_PARTY_NOTICES.md)

在 Windows 上将 PLC 标签与触摸屏工程的设备通道和实时库逐项对照。先查看差异、画面引用和写入条件，再按目标工程提交可写项。WPF 桌面端、Python 引擎和 SQLite 台账都在本机运行，代码中的 `PlcMcgsSync` 是内部标识。

## 开箱即用绿色版 · Windows x64

**解压即用，双击 `启动-昆仑通态变量同步助手.cmd`。免装 Python，免装 .NET 8，内置 McgsStu 和 McgsPro 自研桥接。**

1. 从 [v0.1.1 发行页](https://github.com/SuperWater925/mcgs-var-sync-assistant/releases/tag/v0.1.1) 下载 `mcgs-var-sync-assistant-v0.1.1-win-x64-portable.zip` 和 `SHA256SUMS.txt`。日常使用只需要这一个 ZIP。
2. [核对 SHA-256](packaging/README.md#收到-zip-后)，在 Windows 文件资源管理器中右键单击绿色版 ZIP，选择「全部解压缩」，解压到可写的新目录。**只解压外层 ZIP，保留内置的 `pro-source-pack.zip` 原样。** 首次启动前可在解压目录运行 `.\Verify-Bundle.ps1` 检查文件完整性。
3. 双击启动器，也可以直接双击包内的 `PlcMcgsSync.App.exe`。请保留完整目录结构。使用博图、汇川或组态工程前，可先双击 `环境体检-Doctor.cmd` 检查[原厂软件、驱动和访问权限](#运行环境与桥接组件)。需要桌面入口时双击 `安装桌面快捷方式.cmd`。

绿色版可使用 Windows PowerShell 5.1。包内附带 Python 3.14.7、.NET 8.0.21 Windows Desktop Runtime 和自研桥接组件，无需另装 PowerShell 7 或下载源码包。开发者可另取 [源码](https://github.com/SuperWater925/mcgs-var-sync-assistant/tree/v0.1.1)，按[构建步骤](#从源码构建)生成轻量包或绿色版。

## 核心能力

- **查找设备并核对驱动。** 支持博图、汇川 iFA、通用表格和 PLCopen XML。使用前先看[驱动与读写范围](#驱动选择与三层兼容检查)。
- **审核一次全量对比。** 查看新增、改名、类型、读写权限、注释和清理项。可导出对比结果，向多个触摸屏分别提交。
- **保留写入证据。** 支持备份、回读和恢复。已核验的 McgsStu 在线组合支持保持工程打开，并对符合条件的变量原地改名、保留实时库行号和 ID。

**首次使用请先选工作副本，点「仅对比查看」。** 「立即同步」和自动监控可能直接修改工程。选用「自动同步」时，符合条件的零引用删除也可能自动执行。如需逐项把关，请选择「手动确认」。

## 从启动到第一次扫描

默认服务地址为 `127.0.0.1:18765`，台账为 `engine\state\registry.sqlite3`。直接打开桌面端、启动到托盘或点击「重新连接」时，助手先检查本地服务。已有健康服务就复用，连接被拒绝时优先用绿色包的 `runtime\python\python.exe` 启动引擎，中文路径也使用 UTF-8。

**若显示「未连接」**，请等待约 15 秒，再点「重新连接」。若服务启动后提前退出，在底栏「诊断信息」查看退出码和最近的错误输出。请确认已完整解压，并运行 `环境体检-Doctor.cmd` 检查内置组件。

1. 在「同步工程」点 **「＋ 添加工程」**，选择 PLC 工程、目录或变量表。点「查找 CPU」可查看清单，只有一台时可留空，多台时请明确选择。博图优先匹配已打开的工程，也可勾选「未打开工程时，允许在后台只读打开」。
2. 选择本机 McgsStu `.MCS` 或 McgsPro `.MCP`，点 **「查找设备」**。选中设备后核对设备名称和通信驱动。系统回填设备、驱动和设备行号。更换工程后请重新查找。
3. 「写入方式」可保留「自动模式」，再选「同步方式」并点「保存设置」。已有通道的可写工程先点「识别已有变量」，核对记录和跳过的数量，再点 **「仅对比查看」**。本次对比不会修改触摸屏工程。
4. 在「变量对比」中核对「修改内容」「触摸屏变量名」「画面使用情况」和详情。检查已勾选项，点 **「写入前检查」**，确认后再点「同步已选变量」。只读组合可用「导出对比结果」保存 CSV 或 Markdown。导出包含隐藏项和未勾选项。
5. 到「同步记录与恢复」核对处理结果和自动备份，再重新对比。多个触摸屏工程分别确认和恢复。

对比和同步在后台进行，进度见「最近活动」。任务进行时会暂时锁定相关选择，防止重复提交。若等待超时，先查看对应同步记录和诊断信息，确认实际写入状态，避免重复操作。

### 窗口置顶与系统消息提醒

主窗口底栏右侧有两个独立开关。右键单击托盘图标也能切换，两个入口的勾选状态会立即同步。

- **「窗口置顶」默认关闭。** 对照 PLC 变量或录屏时，勾选后主窗口会保持在普通窗口前方。取消勾选即可恢复正常层叠。工程设置窗口、移除与恢复确认框归属主窗口，文件和文件夹选择框归属发起操作的窗口，避免被置顶窗口遮住。
- **「系统消息提醒」默认开启。** 托盘菜单中叫「弹出系统消息」。关闭后不再弹出系统气泡，监控和同步照常运行，进度与异常仍可在「最近活动」和「同步记录与恢复」中查看。

两项设置按当前 Windows 用户保存在 `%LOCALAPPDATA%\PlcMcgsSync\ui-settings.json`。置顶使用 `always_on_top`，提醒使用 `system_notifications_enabled`。启动、激活主窗口或从托盘还原时会读取设置。若无法写入，当前进程仍会采用本次选择。

### 日常启停

关闭主窗口只会收回托盘。请等任务结束后再从托盘菜单退出桌面端。**需要一键启停引擎时，使用包根目录的启动和停止 CMD。** 停止脚本只处理本目录启动脚本登记的进程。直接从 EXE 启动的引擎没有脚本 PID 记录，退出桌面端后仍可供下次启动复用。

也可在包根目录或已完成构建的源码根目录按需运行以下 PowerShell 命令。

```powershell
# 环境体检、常规启动
.\packaging\Doctor.ps1
.\scripts\Start-PlcMcgsSync.ps1

# 预览参数和健康检查地址，不启动进程、不连接端口
.\scripts\Start-PlcMcgsSync.ps1 -DryRun -Port 18766 -Minimized

# 直接进入托盘，或仅启动默认端口的引擎
.\scripts\Start-PlcMcgsSync.ps1 -Minimized
.\scripts\Start-PlcMcgsSync.ps1 -EngineOnly

# 停止本目录启动的默认端口引擎
.\scripts\Stop-PlcMcgsSync.ps1

# 独立端口和台账，结束时使用相同端口
.\scripts\Start-PlcMcgsSync.ps1 -Port 18766 -DbPath .\engine\state\line2.sqlite3 -Minimized
.\scripts\Stop-PlcMcgsSync.ps1 -Port 18766
```

`-Port` 同时传给引擎和桌面端，`-Minimized` 传给桌面端。`-DbPath` 仅在新建引擎时生效，复用已有服务不会更换台账。停止脚本核对本目录的 PID、进程启动时间和命令行。登录启动与桌面快捷方式可用 `.\packaging\Install-Shortcuts.ps1 -DesktopShortcut -AutoStartTray -DryRun` 预览。

## 驱动选择与三层兼容检查

| PLC 来源 | 设备驱动 | McgsStu · MCS | McgsPro · MCP |
| --- | --- | --- | --- |
| 西门子博图 V14 SP1 / V15 / V15.1 / V16–V21，符号寻址 | S7Plus | 可写 | 可写 |
| 汇川 iFA Evolution，`.inoapp`、`.fasln` 或工程目录，可配置本机 OpenApi 9000 | FreeTag | 可写 | 自动匹配只读 |
| 通用 CSV、TSV、XLSX | 西门子 S7 TCP / S7-200 SMART、三菱 MC、信捷、Modbus TCP | 只读比对 | 只读比对 |
| CODESYS / PLCopen XML | CODESYS / OPC UA | 只读比对 | 只读比对 |

表中能力以工程内的实际设备和驱动匹配为前提。**驱动**决定能否写入，**执行模式**决定如何写入。手动指定在线或离线模式不会让只读驱动获得写权限。

1. **表单选型。** 桌面端先查本地兼容表，再向引擎查询驱动目录。绿色可写，琥珀色仅比对和导出，红色表示组合不兼容。
2. **保存绑定。** 引擎复核 PLC 来源、HMI 平台、驱动和执行模式，拦截不兼容配置。
3. **实际执行。** 扫描和提交时再次核对工程、设备行、名称与驱动。工程已变化、身份不明或设备不匹配时，先重新探测和扫描。

本机接口包括 `POST /api/plc/inspect-cpus`、`POST /api/hmi/inspect-devices` 和 `GET /api/drivers?plc_platform=tia_portal&hmi_platform=mcgs_stu&hmi_mode=auto`。驱动目录中的 `compatible` 表示组合兼容，`real_write_supported` 表示支持写入。命令行可用 `binding-add --hmi-driver` 指定目录中的驱动 ID。以下查询无需创建绑定。绿色版请把命令开头的 `python` 换成 `.\runtime\python\python.exe`。变量表样本仅随源码提供，请将样本和 HMI 路径替换为自己的工作副本。

```powershell
python -B -X utf8 -m engine.cli drivers --plc-platform tia_portal --hmi-platform mcgs_stu --hmi-mode auto
python -B -X utf8 -m engine.cli inspect-plc .\tests\fixtures\generic_plc\siemens.csv --plc-platform tabular_plc
python -B -X utf8 -m engine.cli inspect-hmi '.\工作副本\示例.MCS' --plc-platform tia_portal --hmi-platform mcgs_stu
```

## 方案 A · 一次全量对比，按目标合并提交

```text
PLC 当前标签 + 触摸屏当前设备通道、实时库与业务引用
                         ↓
    全量差异 → 审核变更表 → 勾选与预检 → 合并备份、写入
                                               ↓
                     重扫核对 ← 历史回执 ← 回读与检查
```

**对比以当前工程为准。** 助手直接对照 PLC 标签、触摸屏通道和实时库（`ObjData`）。能唯一确认绑定时，助手按触摸屏现状刷新台账中的变量 ID、名称、类型、读写方向和注释。仅台账旧值不同不会报冲突，PLC 和触摸屏之间的实际差异仍会列出。

**旧映射归档不会删除触摸屏变量。** 如果旧库名已不存在，也找不到对应的通道或路径，助手会归档未锁定且不受保护的旧映射。即使新变量复用了旧 ID，也不会仅凭 ID 认定它属于旧映射。只读模式不更新映射。在线 McgsStu 的设备窗口或实时库尚未保存时，助手会暂缓刷新和归档。

「自动模式」（`auto`）决定在线还是离线写入。「自动同步」（方案 A）决定哪些项可以直接执行。点「立即同步」或自动监控触发时，方案 A 执行已通过安全判定的项，其余留待确认。「手动确认」（方案 B）逐项确认。服务重启会恢复已启用的监控，升级已有台账后请复查工程路径、设备和监控状态。

| 变更 | 提交前检查 |
| --- | --- |
| 新增与注释 | 对照原厂完整通道路径和设备前缀审核库名，再核对注释。不区分大小写的重名会拦截相关项，解决冲突后重新扫描。 |
| 改名 | 默认同步改通道与库名。也可选择保留旧别名，别名已锁定时不能级联改库名。Stu 在线改名请核对预览中的「原地修改」或「重建变量」。离线级联改名遇到业务引用或引用证据不完整时会拦截。 |
| 删除、撤销可见性、孤儿清理 | 核对变量身份、关联通道与业务引用。不要仅凭「PLC 中已找不到」判断可删。遇到重名、受保护对象或证据不完整时，先排查再重新对比。 |

### 注释如何同步

博图等来源含多语言注释时，依次取非空的简体中文（`zh-CN`）、其他中文、美国英语（`en-US`），再按源文件顺序取其他语言。例如同一标签同时有中文和英文，实时库写入优先选中的一条，保留原有换行。比较前统一换行符并去除首尾空白。

若采集结果标明没有提供注释，保留已有注释。来源明确给出空注释时，可产生清空变更，请核对详情。已有变量的注释与 PLC 一致时无需重复写入。可写驱动支持将注释写入实时库，表格等只读组合只能对比和导出。

### McgsStu v2 在线增删改不关闭工程

McgsStu S7Plus 和汇川 FreeTag 可在已打开的工程中删除首行、中间行或末行的用户变量，也可清理撤销可见性的变量和孤儿变量。**无业务引用的变量可在线改名、改类型或改读写权限**，可以和删除、新增、注释更新一起勾选。助手会先预检整批，再分阶段执行，不关闭或重开工程。

1. **提交前先保存。** 若已在 McgsStu 手工修改工程，请按 Ctrl+S 保存，再点「仅对比查看」。助手核对当前会话、v2 引擎、变量名、原生 ID 和通道绑定。核验失败时停止提交，工程保持打开。
2. **确认删除和替换范围。** 同一设备共享变量的通道需要一并核对。仍有其他设备绑定、画面或策略引用，或者关联关系不明时，禁止删除或替换。四个系统变量 `InputSTime`、`InputETime`、`InputUser1`、`InputUser2` 和通讯状态通道及其绑定变量受保护。
3. **原地改名保序。** 变量仅绑定一条可核实的目标通道、实时库类型大类不变且新库名符合原厂规则时，助手解除旧通道绑定，在原实时库行改名，再把新通道绑定到同一变量。单独改名保留原行位置和原 ID，设备通道的排列位置可能改变。只改权限、同类改类型或保留原别名时，也可复用原变量。若多个变量互换名称，请勾选完整的改名批次。
4. **检查是否需要重建。** 原地改名的新库名限 1 至 64 个字符，首字符为字母（含汉字）或下划线，后续还可用十进制数字和组合标记，仅支持 Unicode 基本多文种平面字符。类型大类改变或新库名不符合原地改名规则时，须先通过驱动预检，再删除旧变量并重新导入，行位置与 ID 可能改变。不能借同批删除占用其他变量的名称。
5. **核对混合批次。** 若同批含实际删除或重建，助手先移除相关通道和变量并执行原厂 F4。保存时先写实时库 `ObjData`。若原厂重排编号，须再次通过 F4 刷新通道的 `ch.obj_id`，核对绑定后保存设备窗口 `WndDevice`。后续原地改名保留的是重排后的行位置和 ID。助手回读在线目录及磁盘 12 张表，按变量名、通道路径和类型核对新旧 ID 对应关系，再更新 SQLite 台账。保留变量编号可能改变，但通道须仍指向原变量。

**遇到中途失败请勿重复提交。** 解除旧绑定、改名和重新绑定会分阶段保存。若后续导入或回读失败，已保存的部分可能仍然生效。保留现场，先核对原请求、同步记录及备份。

### 如何核对原厂库名

三种可写组合都按 `<设备名>_<原厂通道路径>` 生成新库名。先取驱动中的完整路径，按下表转换路径部分，再加设备名。通道本身保留原路径。S7Plus 使用目标设备的根别名，默认是 `PLC`。已有或锁定的别名继续保留，改名按本次审核选择处理。

| 目标与驱动 | 路径转换 | 以设备0为例 |
| --- | --- | --- |
| McgsStu S7Plus | 点、左右方括号、双引号和斜杠各换成一个下划线，连续下划线保留 | `PLC.Blocks.数据块_1.Static_1` → `设备0_PLC_Blocks_数据块_1_Static_1` |
| McgsStu 汇川 FreeTag | 保留 `Application`，点和左右方括号各换成一个下划线 | `Application.GVL.轴[0].速度` → `设备0_Application_GVL_轴_0__速度` |
| McgsPro S7Plus | 连续的点、下划线和左右方括号合并为一个下划线，保留末尾下划线 | `PLC.Blocks.CM_DB.Motor[0].IO` → `设备0_PLC_Blocks_CM_DB_Motor_0_IO` |

全局表也保留层级。例如 `PLC.Tags.默认变量表.急停` 对应 `设备0_PLC_Tags_默认变量表_急停`。数组成员的 `[0].` 在 Stu 中生成 `_0__`，在 Pro S7Plus 中生成 `_0_`。请以原厂符号树核对 PLC 的具体类型，实时库的数值大类 `kind=2` 无法单独区分 `Int` 和 `Real`。

**长名称按全名审核。** 以上组合保留完整名称，不截断或附加哈希。当前 Stu 和通过长名校验的 Pro S7Plus 在线桥创建变量时允许最多 512 字节 UTF-16LE（256 个 UTF-16 单元）。Stu 原地改名另有限制，见[在线增删改](#mcgsstu-v2-在线增删改不关闭工程)。若 Pro 提示旧桥 62 字节限制，请核对实际加载的业务引擎和整合包版本，不要自行删除设备前缀或缩短名称。

### 如何确认写入结果

默认 `auto` 优先选择已打开且身份匹配的编辑器。Stu 和 Pro 都支持在线自动发现。McgsPro 优先使用已配置的连接，否则按工程完整路径、进程号和启动时间核对实例。即使 `.MCP` 被编辑器锁定，「查找设备」也可通过匹配实例的在线只读目录列出设备。如果多个实例打开同一工程，请先保留一个。工程未打开且可独占访问时走离线写入。遇到占用或无法核实工程身份时请停止提交并检查。桌面端在「写入方式 / 检查结果」中显示实际路径，接口回执可查看 `execution_mode`。

| 实际路径 | 应看到的证据 |
| --- | --- |
| `online_stu` / `online_stu_freetag` | 含删除或替换的回执应显示 `project_closed=false`、`project_reopened=false`、`zero_dangling_channels=true`、`survivor_ids_verified=true`。核对原厂 F4 的 `native_compile_verified=true` 和 `errors=0`，再确认 `committed=true`、`independent_readback=true` 和 `table_count=12`。 |
| `online_pro` | 核对本次原厂检查、保存和回读。Stu 的在线删除能力不适用于 Pro。 |
| `offline_mcs` / `offline_mcs_freetag` / `offline_mcp` | 独占检查、备份、写入和 12 表回读。请另行在原厂编辑器执行 F4，并在现场核验通信。 |
| `read_only` | 生成差异和导出变更表，保持 HMI 工程不变。 |

**Stu v2 保存后还要看通道编号。** 删除或替换的回执应有 `channel_obj_ids_verified=true`。当 `ids_reindexed=true` 时，请确认第二次原厂检查已执行且通过（`post_save_compile_ran=true`、`post_save_compile_verified=true`、`post_save_compile_errors=0`）。`reindexed_variable_count` 统计编号变化的变量，`refreshed_mapping_count` 统计随之更新的已有映射，二者不一定相等。

含改名的批次可核对 `inplace_rename_count`（原地改名数）、`reused_variable_count`（复用数）和 `rebuilt_variable_count`（重建数）。单项详情中 `replacement_method=rebind_in_place` 表示保留原库对象重新绑定，`delete_and_reimport` 表示重建。

需要恢复时，在「同步记录与恢复」中选中对应工程的备份快照，核对路径和时间后点击「恢复到此备份」。检查回执与台账的 SHA-256 一致，再重新对比。保留台账、备份和配套文件，直到工程验收结束。

## 运行环境与桥接组件

请自行安装获授权的软件和匹配的驱动。源码包和便携包都不提供西门子 TIA Portal、昆仑通态 McgsStu / McgsPro 的安装程序、原厂 DLL、CHM 帮助文件或运行时。

| 使用场景 | 本机条件 |
| --- | --- |
| 采集博图工程 | .NET Framework 4.8、目标版本的 TIA Portal 和 Openness PublicAPI、具备访问权限的账户。先保存工程并核对路径。 |
| 汇川工程 | 准备 iFA Evolution、相应的符号导出条件和 FreeTag 驱动。使用在线 OpenApi 时核对本机地址与端口。 |
| 触摸屏工程 | 对应的 McgsStu 或 McgsPro、工程实际使用的驱动、本机数据库访问组件（如 ACE）。在线操作还需已验证的桥接产物及与工程匹配的编辑器会话。 |

博图工程按扩展名选择对应的 Openness 版本。V14 SP1 使用 `.ap14`，V15 使用 `.ap15`，V15.1 使用 `.ap15_1`，V16–V21 依次使用 `.ap16`–`.ap21`。版本路由已通过离线测试，现场采集仍需匹配的原厂组件和授权。

- 查找 CPU 时，如博图打开了其他工程，提示会列出实际打开的完整路径。请核对同名副本，或勾选「未打开工程时，允许在后台只读打开」。
- 跨权限访问被拒绝时，请以普通权限打开博图，或右键选择「以管理员身份运行」启动助手。只读查找 CPU 时允许工程刚打开时的后台时间戳更新，导出仍会检查工程是否发生变化。

首次出现博图访问提示时，请确认采集器路径和来源。按[西门子 Openness 防火墙说明](https://docs.tia.siemens.cloud/r/en-us/v20/tia-portal-openness-api-for-automation-of-engineering-workflows/tia-portal-openness-api/general-functions/tia-portal-openness-firewall)，单次授权可选“是”，需要长期授权且权限允许时可手动选择一次“全部为是”。更换路径或重编可能要求重新授权。

**桥接目录。** 绿色版默认使用包内 `bridges/mcgs-engineering/`，其中 `turnkey-location.json` 按相对路径指向同目录下的 `bundle/`。整包可以一起移动，勿单独拷贝启动器、脚本或 DLL。内置 Stu v2 支持在线删除与替换，Pro 支持 512 字节长名。在线写入仍需核验业务引擎、清单、驱动和编辑器会话。

**已有环境。** 显式配置或 `MCGS_ENGINEERING_ROOT` 优先于内置桥接。未指定时，引擎先查包内整合包，再查本机安装（`$HOME\.codex\skills\mcgs-engineering`）和源码树。显式配置错误或检测到损坏的内置包时，请修复配置或完整重新解压。非标准驱动目录可用 `MCGS_STU_DRIVERS` 和 `MCGS_PRO_DRIVERS` 指定。

**McgsPro 运行资料。** 绿色版附带 ABI 参考资料。桥接程序从 `pro-source-pack.zip` 直接在内存中校验 178 份源码和 161 份配套文件，避免在磁盘创建过深的目录。绿色版外层文件的相对路径最长 109 个字符。若 Windows 提示 `0x80010135`，请按[解压说明](packaging/README.md#收到-zip-后)检查下载版本和目标路径。

从源码单独构建绿色版时，需按[桥接构建说明](https://github.com/SuperWater925/mcgs-var-sync-assistant/blob/v0.1.1/bridges/mcgs-engineering/README.md)另备 ABI 参考资料和 161 份配套文件。新建工程和部分离线测试还需本机准备 `blank-project*.json` 模板，两种 ZIP 均不提供空白工程导出。

## 连续扫描与缓存

- **博图常驻热附着。** 首次需要 CPU 探测或导出时，引擎按需启动 `TiaOpennessCollector.exe daemon`。同一引擎通过一条串行管道发出请求，命中同一个已打开工程时复用连接。首次附着仍需 Openness 权限。工程关闭或发生变化时须重新核实，扫描前请先保存工程。
- **Jet 直读。** 在工程副本上核对 SHA-256、平台和 12 张本地表。读取清单时优先读取 `System` 和 `WndDevice`，需要分析引用时再扩展读取。写入预检和提交仍使用完整基线，并保留备份与回读检查。
- **常驻工作进程。** Stu 客户端和 S7Plus G2 符号转换各自复用隔离的 Worker，减少重复启动开销。Stu 请求串行执行，写入前重新核对会话与工程状态。通信中断或超时后，先查原请求，写入不会因 Worker 重建而自动重放。
- **缓存复用。** 未变化的 XML 可复用，解析上下文和筛选条件一致时可复用解析结果。S7Plus 符号缓存还要核对工程、清单、平台和 AGLink 指纹。扫描回执里的 `reused_connection`、`connect_ms`、`collection_ms`、`xml_cache_hits`、`ir_cache_hit` 可用来区分连接、采集和解析耗时。

## 源码目录

| 目录 | 内容 |
| --- | --- |
| `app/` | .NET 8 桌面端、离线契约测试和静态界面检查 |
| `engine/` | Python 本地服务、PLC 与 HMI 适配器、差异、台账和恢复 |
| `collectors/TiaOpennessCollector/` | 西门子 Openness 采集器源码 |
| `bridges/mcgs-engineering/` | 自研桥接纯源码、接口说明、构建工具和测试 |
| `tests/` | Python 测试与合成夹具 |
| `scripts/`、`packaging/` | 日常启停、无头验收、环境体检及发行工具 |
| `docs/` | [架构、数据模型与接口](docs/ARCHITECTURE_AND_SPEC.md) |

## 从源码构建

在独立源码目录操作，避免覆盖本机已授权的采集器或正在使用的桌面端。从仓库根目录执行，先准备 Python 3.11+（含 SQLite）、.NET 10 SDK、.NET 8 Windows 桌面目标包和 .NET Framework 4.8 Targeting Pack。采集器在运行时查找对应的 Openness PublicAPI。直接运行标准 Release 或轻量包需要本机安装 .NET 8 Windows Desktop Runtime。

```powershell
# 桌面端、SelfTest、UiCheck
dotnet build .\app\PlcMcgsSync.slnx -c Release --no-incremental -warnaserror

# 仅在独立开发目录构建采集器
dotnet build .\collectors\TiaOpennessCollector\TiaOpennessCollector.csproj -c Release

# 引擎可直接使用 Python 标准库运行
python -B -X utf8 -m unittest discover -s tests -v
```

若 PublicAPI 安装位置不同，给采集器构建命令追加 `"-p:OpennessDir=$env:TIA_OPENNESS_DIR"`，变量须指向包含 `Siemens.Engineering.Base.dll` 和 `Siemens.Engineering.Step7.dll` 的本机目录。两个程序集均不应复制到 Release 输出。

桌面端产品版本含构建时的 Git 修订号。复现 v0.1.1 定版元数据时，在桌面端构建命令末尾追加 `-p:SourceRevisionId=f994e59eba53d5672319af026131fcde8143d690`。采集器不嵌入 Git 修订号。还需匹配源码、编译工具链和依赖，最终以 SHA-256 校验结果为准。

自研桥接组件单独构建，使用 PowerShell 7.3+、Python 3.11+、.NET Framework x86 编译器。Pro 生成器还需要 Capstone 5.x。具体步骤和依赖见[桥接源码说明](https://github.com/SuperWater925/mcgs-var-sync-assistant/tree/v0.1.1/bridges/mcgs-engineering)。

## 发行与无头验收

以下命令仅在源码根目录运行，默认生成用于快速验收的轻量包。构建正式绿色版需加 `-Standalone` 和 `-BridgeStagingDir`，详见[两种打包方式](packaging/README.md#从源码构建发行包)。打包器按 `packaging/Portable-Requirements.psd1` 核查 71 个引擎源文件（70 个 Python 文件和 `G2SymbolProbe.cs`）、桌面端 EXE 与 DLL、定版采集器，以及根目录的 `LICENSE` 和 `THIRD_PARTY_NOTICES.md`。正式验收和打包要求与[定版摘要](packaging/README.md#如何读体检结果)一致，摘要不符会停止。

```powershell
.\packaging\Test-PortableBundle.ps1
.\packaging\Build-PortableBundle.ps1 -Zip
.\scripts\Verify-All.ps1 -IncludePackaging
```

总验收也可单独运行 `.\scripts\Verify-All.ps1`。默认不编译。`-IncludePackaging` 加入只读体检、隔离打包和快捷方式回读。`-ReportOut` 可保存各检查项、跳过原因和清理证据。任一检查失败返回非零退出码。

- **采集器**核对定版 SHA-256 `7CED8714A4FA5D84D2463917631C480A457409B6DF5302C1CD2C2EEEF73F2CCF`，输出目录及子目录须无 `Siemens.*.dll`。独立启动常驻采集器，检查 `ready → ping → shutdown`、进程身份、零附着和退出码 0。验收不枚举博图会话。
- **引擎与桌面契约。** 本版包含 819 项 Python 测试。仅使用仓内源码和合成夹具时，预期通过 778 项，其余 41 项依赖外部工程、私有缓存或实物条件，按环境跳过。标准 Release 的 SelfTest 覆盖 1,352 项断言，含内置解释器选择、启动与重连、超时及提前退出诊断。UiCheck 静态检查 XAML、167 处文案、窗口置顶与系统消息提醒两个开关、弹窗归属和非模态操作要求。两者都不启动桌面界面。
- **真实 HTTP 链路**用独立临时端口和台账启动引擎，检查健康状态、驱动、CPU 和设备探测。使用仓库 `siemens.csv` 和临时生成的最小只读 MCS 数据建绑定，核对默认 `auto`、差异计划与历史回读，再停机清理。该流程不打开桌面端，不提交工程写入。

**现场验证。** 无头验收不连接真实编辑器，也不执行现场 PLC 通信。投用前请在授权副本上验证设备寻址、原厂 F4、保存和重开后的读数，以及独立备份恢复。引用扫描不完整时，不能仅凭“未找到引用”判断某变量可删除。

## 开源协议与参与

本项目与 `bridges/mcgs-engineering/` 自研桥接代码均以 **GNU AGPL-3.0**（SPDX `AGPL-3.0-only`）开源。参见[协议全文](LICENSE)、[第三方说明](THIRD_PARTY_NOTICES.md)、[贡献指南](https://github.com/SuperWater925/mcgs-var-sync-assistant/blob/v0.1.1/CONTRIBUTING.md)与[安全问题反馈](https://github.com/SuperWater925/mcgs-var-sync-assistant/blob/v0.1.1/SECURITY.md)。
