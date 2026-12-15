# 西门子 S7Plus 标签同步至 McgsStu 和 McgsPro

本页适用于设备驱动 `Siemens_S7plus_1200_1500_Tag.ui`。工作前核对目标工程、设备驱动与 PLC 符号来源。两款产品均支持在线导入和离线生成副本。下文实测结果仅适用于列出的构建及样本，参见 [Pro 双路验收记录](#pro-双路验收记录)。汇川项目沿用 [FreeTag 同步入口](plc-freetag-sync.md)。

| 范围 | McgsStu | McgsPro |
| --- | --- | --- |
| 在线目标 | `.MCS` 与 Stu 连接回执 | `.MCP` 与 Pro scope，核对完整设备路径和驱动 UID |
| 设备与通道 | `CDeviceDllTag` / `stChlInfoTag` | `CDevDll` / `SChlInfo`，与 Pro 实时库的对象 ID、名称及类型联查 |
| 大批量保存 | 内存导入，`compile` 通过后保存并回读 | 内存导入并回读，设备、数据及根保存后，单独执行 `project-check-original-root85` 并回读 |
| 已见实时库 | ObjData 16.0 | ObjData 12.0 / 13.0 |

## 选择符号来源

- `--aglink-cache` 接收归属和兼容性已核验的原厂 `.aglink` 符号缓存。核对该缓存对应的 TIA 工程、CPU、驱动及符号树覆盖。有来源缺口时先补齐证据。
- `--tia-project` 接收已保存、关闭的 TIA 工程副本内的原始工程文件，扩展名为 `.ap` 加版本数字。副本须保留 `System` 等同目录工程结构。也可让命令从取证资料中选择只读快照。
- 对 `.zap*` 归档，先用相应版本的 TIA Portal 恢复到独立目录，再选择与驱动兼容的 AP 读取或只读 Openness 导出流程。
- `--cache-out` 可将符号缓存另存为已有目录下的新 `.aglink` 文件。缓存可能包含项目符号，放在本次验收目录。

| 已取得的驱动证据 | 边界 |
| --- | --- |
| McgsStu 3.5.3.9198 SP1 设备只读目录 | 识别到根级 `CDeviceDllTag` 与已加载的 G2 定制 S7Plus 模块，目录回读一致。 |
| 库存 UI 8.0.0.21 与定制 UI 8.0.0.25，配套 AGLink 6.0.1.0 | 静态识别到 AP18 分支。直接读取能力以具体工程和原厂回执为准。 |
| G2 目录标称 8.1.0.27，实际 UI 文件版本 8.0.1.27，配套 AGLink 6.1.0.5 | 静态识别到 AP20 分支。在已保存 AP21 副本上，原生读取返回 `0xFFFA0075`（`AGL40_SYMBOLIC_PROJECT_FILE_UNSUPPORTED_EXTENSION`），符号根为空。原工程扩展名保持原样。本构建已验证的 V21 接入使用隔离目录中逐字节相同的 `.ap20` 别名和对应 PLF、IDX。只在实际解析得到非空唯一 PLC 根、来源工程键与设备一致且计划有选中通道时放行。可同时用 Openness 只读清单核对来源和权限。 |

TIA Openness 清单提供可审计的 PLC 标签、DB 成员、数据类型和访问权限。在线分支使用驱动的原厂输入，清单用于离线供数和覆盖对照。

## Stu G2 的原厂方向口径

在 McgsStu 3.5.3.9198 SP1 搭配已取证的 G2 驱动（UI 文件版本 8.0.1.27，目录标称 8.1.0.27）时，原厂通道导出统一返回 `rw_dir=2`（读写）。原厂使用持久字段 `stChlInfoTag +0x30`，冷开会把归档中写入的其他方向重建为 `2`。本次 7,329 通道中有 5,123 项从归档的 `0`（只读）回到 `2`，其余 2,206 项保持 `2`。这一变化在冷开后、首次 F4 前已出现，F4 为零错误、零警告，前后方向一致。经确认采用此驱动行为时，方向验收以 `2` 为预期值，仍独立核对通道路径、类型、顺序、绑定和变量，其他构建按各自证据核验。

`rw_dir` 是 McgsStu 驱动通道的组态字段。TIA 的 `ExternalAccessible`、`ExternalVisible`、`ExternalWritable` 仍由 TIA 项目决定。采用原厂方向时，选点依旧排除明确禁止外部访问或外部可见的标签，PLC 侧权限按原值保留。本次 TIA 清单明确拒绝 DB17「配方数据」的 141 个叶节点，因此全量方案排除这些节点。F4 和冷开证据适用于编辑器与归档，实际 PLC 通信和写入权限另行验收。

## Stu 大批量工程保存与恢复

在 7,329 通道的在线试验中，Stu 已生成完整临时数据库，随后 `SaveRoot` 在原路径截断后、复制第一块数据前中止。目标文件当次为零字节。F4、保存回执、归档落盘与冷开验收分别记录。

- 批量落盘前，保存原件及 `.bak` 的独立副本和哈希，先用隔离实物副本验证原厂 F4、保存、文件回读及冷开。根据备份、回执和实际文件状态决定下一步。
- 保存中断后，保全失败现场及原厂临时数据库，核对同一次操作的来源、时间、哈希、归档表、目标设备和完整绑定。用原请求 ID 查询保存结果并检查设备、数据、工程脏标记，确认状态后再恢复。
- 原厂临时数据库完整且隔离冷开验证通过时，可在明确授权下将经核验的成品落到目标路径。先关闭目标文件的编辑器占用，在目标同卷创建并校验暂存副本，再原子置换。原始备份单独保留。记录正式文件回读及原厂重新打开的路径和干净状态。使用暂存件恢复时，保存回执记录采用的暂存件和实际置换结果。

## Stu 在线预检与执行

先在 Stu 中打开已授权的 MCS 隔离副本，获取匹配候选包的连接回执，核实工程身份和 Stu 内部活动目标。下面用原厂缓存和按同源 TIA 清单筛选的 `$Selection` 预检 G2，并在隔离副本执行。 [Stu 原生在线入口](stu-native-engineering.md)

```powershell
& .\run.ps1 sync-plc-online sync --driver siemens-s7plus --connection $Connection --project $Copy --device '设备0' --aglink-cache $Cache --tags-file $Selection --s7plus-direction-policy native --out-dir $Preflight --dry-run

& .\run.ps1 sync-plc-online sync --driver siemens-s7plus --connection $Connection --project $Copy --device '设备0' --aglink-cache $Cache --tags-file $Selection --s7plus-direction-policy native --batch-size 2000 --out-dir $Run
```

需要使用受支持 AP 副本时，传入 `--tia-project $TiaCopy` 作为符号来源。使用可核验的只读快照目录时，将 `MCGS_TIA_SNAPSHOT_ROOT` 设为包含 `snapshot_evidence.json` 的证据根，再传不带路径的 `--tia-project`。未设此变量时查找当前目录下的 `local-artifacts`。在线 `--import-all` 以原厂计划的合格叶子为范围。需要按 TIA 权限选点时，使用同源离线预检导出的逐项标签清单作为 `--tags-file`。也可用 `--path-prefix` 筛选。全量与筛选选项互斥。标签文件示例为 `[{"tag":"PLC.DB1.温度","var_name":"炉温"}]`，路径使用原厂符号树中的完整标签路径。未在标签文件指定方向时采用原厂计划方向。`--s7plus-direction-policy native` 可在核对当前设备、原厂回执和已取证的 G2 构建后，将清单中旧的 `rw_dir=0` 按冷开口径处理为 `2`，并记录调整结果。连接身份、选点、类型和绑定继续逐项核对。需要纳入已支持的 UDT 成员时显式加 `--include-udts`。批大小默认 2,000，可选 1 至 4,500，由每个批次应用，单设备累计容量须依据实际验收。

1. `capabilities` 确认本次引擎能力，`device-catalog` 和 `data-catalog` 获取目标设备、通道、原有绑定及变量前像。
2. `device-s7plus-plan` 获得完整选择集并检查已有通道和变量。全量也依计划逐项核对。使用 `--dry-run` 时到此结束。
3. `device-s7plus-import` 使用 `save=false` 把导入与主动保存分为两步。
4. 单独调用原厂 F4 `compile`。回执须同时满足 `native_compile_verified == true` 和 `errors == 0`，随后才进入用户已授权的保存与文件回读。大批量保存按前节先在隔离副本验收。若 F4 报错或缺少核验，保留原厂诊断并先核对工程和文件状态。
5. 保存完成后重读全部通道和变量，核对计划的完整标签路径、数据类型、方向、位置及变量绑定，同时对照既有通道和变量前像。

请求超时或结果不明时，按原请求 ID 和摘要用 `request-result` 查询，再核对目前的工程状态。保留阶段回执和读回结果。原厂自动存盘可能在请求结束后单独持久化脏模块，须独立核对实际 MCS 哈希和字段。已确认的首批占位通道及变量可用原失败回执、同一缓存、同一精确选择和新证据目录执行 `--resume-report`。恢复入口核对整个部分前像后提交新请求。保存后独立的验收应包括同进程关闭重开与 MCS 文件读取。模拟和现场通信分别取证。

## Pro 在线预检与执行

使用已配置 S7Plus G2 驱动的 MCP 隔离副本。`InstalledDriverAdd` 暂未开放向空工程添加该驱动。先确认根文档、设备和数据文档均已保存，保全文件与备份。使用[当前 Pro 桥](pro-native-engineering.md)的 `scope_config` 和 `scope_sha256`。`--scope-config` 可单独使用，省略 `--scope-sha256` 时从所选配置计算。也可用 `--connection $ProConnection` 代替这两个参数，回执须含这两个字段。`--project` 的后缀为 `.mcp` 时可省略 `--family pro`，仍需显式指定 `--driver siemens-s7plus`。每次 `--out-dir` 使用新的空目录。

```powershell
& .\run.ps1 sync-plc-online sync --family pro --driver siemens-s7plus --scope-config $Scope --scope-sha256 $ScopeSha --project $CopyMcp --device '设备0' --aglink-cache $Cache --tags-file $Selection --s7plus-direction-policy native --out-dir $Preflight --dry-run
```

核对基线、选择和计划后，在同一隔离副本执行。需要同进程关闭重开且已获准关闭当前工程时，可在执行命令末尾添加 `--close-reopen`。只做预检时不能添加该参数。

```powershell
& .\run.ps1 sync-plc-online sync --family pro --driver siemens-s7plus --scope-config $Scope --scope-sha256 $ScopeSha --project $CopyMcp --device '设备0' --aglink-cache $Cache --tags-file $Selection --s7plus-direction-policy native --batch-size 2000 --out-dir $Run
```

若已加载 G2 驱动前端，先在隔离副本做只读计划。新引擎核对工程、设备和数据文档的保存状态，检查前端归属与符号索引。只有 `apply_available=true` 才能按当前计划进入写入阶段。正式导入先在独立对象中核对现有配置和连续两次 STORE 结果，再由原厂释放并重新载入前端。检查 `host_location` 中的 `frontend_repeat_store_verified`、`frontend_reloaded`、`frontend_store_verified` 和配置哈希。单独记录 `frontend_cache_reencoded`。遇到保存差异、活动属性对话框或未确认的结果就停止，保留原始请求。

只有在明确选择先保存并释放空前端时，才对**已保存且零用户通道**的隔离副本追加 `--prepare-empty-g2 $CopyMcp`。`$CopyMcp` 必须是 `--project` 所指同一份 MCP 的绝对路径，不能使用符号链接或多硬链接。此选项会先保存副本，核对设备身份、配置和空通道状态，确认原厂前端已释放后，在同一条命令内继续计划和导入。它与 `--dry-run` 互斥。单独复核只读计划时用新输出目录，省略准备参数。失败后先查原请求和文件现状。

- 设备名须唯一匹配目标。同名叶设备用 `--device-path-file $Identity` 明确选择。该 JSON 恰含 `path` 和 `uid`，例如 `{"path":["设备0"],"uid":".\\Drivers\\Siemens_S7plus_1200_1500_Tag.ui"}`。按实际目录填写从根到叶的完整路径数组及原生 UID，不能套用示例路径。
- `--aglink-cache` 与 `--tia-project` 二选一。使用 AP 快照时，计划阶段派生并固定原厂缓存供导入复用。预检可能产生缓存及回执文件，不执行工程导入或保存。显式选择 `--import-all` 或使用 `--tags-file`、`--path-prefix` 筛选，先核对同源 TIA 权限与 CPU。`--include-udts` 默认关闭。`--s7plus-direction-policy native` 按 Pro 原生计划核对方向，避免把 Stu 的 G2 冷开结果套到 Pro。
- Pro 不使用 Stu 的 `--resume-report` 或 `--activate-candidate`。出现超时、部分执行或保存中断时保留现场，按原请求 ID 和队列摘要查询 `request-result`，复核实际工程再决定恢复步骤，不重放结果不明的写入。

### Pro 分阶段验收

1. 检查连接、工程身份、原生能力与文档状态。获取 `device-catalog` 和 `data-catalog` 前像，记录目标设备、现有通道、变量及其他设备。目录缺少通道类型时，用无来源的 `device-s7plus-plan` 只读探测，再提交含来源的计划。`--dry-run` 核对计划后结束。编排拒绝改绑既有通道。仅当 `changed=false` 且新增通道、新建变量、改绑均为零时返回 `no_changes`。仅更新缓存也须执行完整的保存与检查。
2. 有增量时用 `device-s7plus-import` 和 `save=false` 导入，先独立回读内存中的完整通道和变量。逐项核对标签路径、顺序、索引、类型、方向、别名、对象 ID 与绑定，检查已有记录和非目标设备保持一致。
3. 顺序执行 `device-tree-flush`、`data-flush`、`root-flush`。核设备保存和完整后像，核数据模块按脏状态保存并清脏，核批次 `root_save` 的原厂返回值、工程路径、文件大小和 SHA-256。保存和检查分开记证。
4. 在 `root_modified=0` 的已保存工程中单独执行 `project-check-original-root85`。要求当次原厂 worker 已进入并正常返回，`original_worker_return_int32=0`、`state_after.root_compile_valid_raw=1`、`native_check_passed=true`。当次诊断报告须归属明确、`error_warning_counts_known=true`、`all_error_warning_records_covered=true`、`error_count=0`。保留实际 `warning_count` 和警告明细。若原厂 worker 自行持久化，按其前后哈希复核文件。检查失败时副本可能已经落盘。
5. 再次全量回读，比较计划和原有记录。使用 `--close-reopen` 时，另核同进程正常关闭、关闭期间的独立快照、同一工程重开和当前文档身份，并重新获取全部通道与变量。文件内容、原厂检查、重开及业务比对分别留证。

## 原生子命令与 JSON 规格

Stu 和 Pro 共用下列驱动选项，分别使用各自的连接和工程身份校验。下面是 Stu 命令，Pro 使用 [scope 和原生队列](pro-native-engineering.md)。原厂 F4、保存及全量读回由对应家族的同步编排负责。

```powershell
& .\run.ps1 native-engineering --family stu --connection $Connection device-s7plus-plan --project $Copy --spec $Spec
& .\run.ps1 native-engineering --family stu --connection $Connection device-s7plus-import --project $Copy --spec $Spec
```

```json
{
  "device": "设备0",
  "cache_file": ".\\Isolated\\Work\\plc-symbols.aglink",
  "import_all": false,
  "tags": [{"tag": "PLC.DB1.温度", "var_name": "炉温"}]
}
```

| 字段 | 类型及默认值 |
| --- | --- |
| `device` | 设备名，默认 `"设备0"`。 |
| `project_file`、`cache_file` | 输入使用已存在文件的绝对路径，二选一。给出输入时同时选择全量或筛选。只探测设备的计划可省略输入和选择字段。 |
| `cache_out` | 已有目录下的新 `.aglink` 文件绝对路径，与输入分开。 |
| `import_all`、`include_udts` | 底层 `import_all` 默认 `true`，`include_udts` 默认 `false`。同步 CLI 需要显式选择 `--import-all` 或提供筛选。 |
| `path_prefixes` | 可选字符串数组，按原厂标签路径筛选。 |
| `tags` | 可选对象数组。每项填写精确 `tag`，可选 `var_name` 和 `rw_dir`。`rw_dir` 接受整数 `0`（只读）或 `2`（读写），可为支持归档收窄的设备表达新增通道的只读方向。已取证 G2 的原生冷开约定为 `2`。既有通道、设备类型和允许的方向按各自回执核对。 |
| `skip_existing_channels`、`auto_create_variables`、`bind_variables` | 布尔值，默认均为 `true`。 |
| `batch_size`、`save` | 仅 `device-s7plus-import` 接受。默认分别为 `2000` 和 `false`，客户端接受 1 至 4,500 的整数。Pro 样本采用每批 2,000，未测原厂容量上限。Pro 只允许 `save=false`，保存另行执行。 |

底层联调按家族区分检查时机。Stu 在主动保存前执行原厂 F4，Pro 先保存再以干净根执行 Root85。批次失败优先核对回执中的执行阶段和原请求，确认脏状态、通道及变量当前值。

## Pro 离线归档与验收边界

从稳定的 MCP 派生新副本，以 `MCGSVER` 和实际归档确认家族。选用同一 CPU、TIA 清单和原厂缓存来源，按 `WndDevice` 行、设备路径及 UID 核实唯一目标。当前样本中 `CDevDll` 的 `SChlInfo` 含四个 Unicode CString 和 17 字节固定字段，可能另有处理扩展。G2 私有表 `65534` 保存完整符号树的标量索引。Pro 的 ObjData 12.0 / 13.0 使用 Pro 对象记录，标量不追加 Stu 16.0 的尾部。按真实对象 ID、名称和类型核对绑定，方向依据驱动回读确定。

```powershell
& .\run.ps1 sync-plc-offline --driver siemens-s7plus --hmi $SourceMcp --out $NewMcp --work-dir $OfflineRun --tia-tags-manifest $Manifest --cache-receipt $CacheReceipt --import-all --s7plus-direction-policy tia
```

输出前后验证字节回环、逆向还原、旧通道及未知字段保留。提交后重新读取 MCP 并做全表比较，检查 `WndDevice.lbObjects`、`System/ObjData.lbContext` 的差异与计划一致。Pro 样本的 `SChlInfo` 未确认独立的 `rw_dir` 持久化字段。`tia` 保留权限筛选和方向计划，运行期读写能力须另行验证。

## Pro 双路验收记录

对同一份合成变量表，使用两个隔离的工程副本分别执行在线和离线路径。按设备逐项核对符号路径、类型、读写权限、通道与实时数据库的绑定。对每个副本单独记录保存、原厂检查与关闭重开结果。仅保留脱敏的汇总，不提交原始验收回执。

## Stu 离线路线与验收边界

离线路线由同一 CPU 的 TIA Openness 只读清单供数。`plc-export-tags` 负责导出，`sync-plc-offline` 从稳定的已保存 MCS 派生新副本，并保存补丁和独立读回证据。选择实际目标 `WndDevice` 行，提供与清单同源的原厂缓存生成回执。下面先按默认 TIA 权限策略预检，再另行示例使用原厂方向生成隔离副本。

```powershell
& .\run.ps1 sync-plc-offline --driver siemens-s7plus --tia-tags-manifest $Manifest --cache-receipt $CacheReceipt --device-row $DeviceRow --hmi $SourceMcs --work-dir $OfflinePreflight --import-all --s7plus-direction-policy tia --dry-run

& .\run.ps1 sync-plc-offline --driver siemens-s7plus --tia-tags-manifest $Manifest --cache-receipt $CacheReceipt --device-row $DeviceRow --hmi $SourceMcs --out $NewMcs --work-dir $OfflineRun --import-all --s7plus-direction-policy native
```

按已识别的驱动归档核验目标行、原始和输出字节回环、逆向还原及全表差异，保留未选通道、既有变量 ID、设备网络配置和未知域。离线文件证据与原厂证据分别记录。在各自隔离副本验收原厂打开、F4、保存、冷开及在线对应性。

全量指经过类型、来源和访问核验后合格的符号叶子。两种方向策略都排除明确禁止外部访问或外部可见的标签。

- `--s7plus-direction-policy tia` 是离线默认值，仅在 TIA 明确允许外部访问并写入、原厂通道支持读写且符号属于非物理输入时，为新增通道写入读写字段。其余合格符号按只读写入离线归档。该归档可保留逐项权限检查的结果。
- `--s7plus-direction-policy native` 为合格通道使用驱动实际导出的方向。对已取证并采纳其冷开行为的 G2，新增通道写入 `rw_dir=2`，使归档与原厂冷开一致。此选择只作用于 MCS 的方向字段。

容器、不可访问项、未确认数据类型及排除原因另行统计。PLC 路径完整保留。离线自动生成的 HMI 别名采用 62 字节 UTF-16LE 预算，超长或遇到大小写重名时会加 10 位十六进制摘要。此预算由导入器设定。数组与 UDT 深度、字符串长度与编码、64 位精度、读写方向、累计容量和实际通讯按样本分别取证。阶段二文档中的版本记录用于还原实验条件，当前工程是否可执行由驱动和宿主实际能力决定。
