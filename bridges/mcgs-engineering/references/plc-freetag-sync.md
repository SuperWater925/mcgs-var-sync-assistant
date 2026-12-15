# 汇川 PLC 自动导出与 McgsStu FreeTag 自动同步（离线 + 在线）

本能力面向汇川 EVO521 / InoProShop / iFA Evolution 与昆仑通态 McgsStu `Inovance_EVOs_Ethernet_FreeTag` 驱动，提供从 PLC 符号导出到 HMI 设备通道与实时数据库自动同步的离线与在线双路线。

## 1. PLC 符号自动导出（只读）

入口：`run.ps1 plc-export-tags`（`scripts/plc_export_tags.py`），严格只读，不触发编译、保存、下载或 RUN。

- **纯离线 `.inoapp` 模式（免开 iFA，约 0.2 s）**：
  ```powershell
  pwsh -NoProfile -File .\run.ps1 plc-export-tags --project '.\PLC工程目录' --xml-out '.\plc_symbols.xml' --manifest-out '.\plc_tags_manifest.json'
  ```
- **实时 iFA OpenApi 模式（含内存中未编译改动）**：
  ```powershell
  pwsh -NoProfile -File .\run.ps1 plc-export-tags --addr 'http://localhost:9000' --ifa-tool '<iFA接口工具.exe路径>' --xml-out '.\plc_symbols.xml' --manifest-out '.\plc_tags_manifest.json'
  ```
  也可通过环境变量 `MCGS_IFA_TOOL` 指定 `iFA接口工具.exe`；加 `--no-inoapp` 可纯 OpenApi 导出。

## 2. 离线自动同步（免开 McgsSetStu，受限 ACE 事务）

### 2.1 一键离线端到端同步

入口：`run.ps1 sync-plc-offline`（`scripts/sync_plc_to_hmi_offline.py`），输出到全新 `.MCS` 副本，不改源工程：

```powershell
# 纯离线全量同步（默认 native-import + native-rw）
pwsh -NoProfile -File .\run.ps1 sync-plc-offline --plc-project '.\PLC工程目录' --hmi '.\HMI\源.MCS' --out '.\HMI\同步副本.MCS'

# 实时 iFA 按 GVL 增量同步
pwsh -NoProfile -File .\run.ps1 sync-plc-offline --ifa-addr 'http://localhost:9000' --ifa-tool '<iFA接口工具.exe>' --hmi '.\HMI\源.MCS' --out '.\HMI\增量副本.MCS' --gvl '触摸屏保持'
```

### 2.2 分步纯文件补丁与提交

- `run.ps1 baseline -Project <源.MCS> -Out <基线目录>`
- `run.ps1 sync-tags-offline --export <基线导出目录> --xml <plc_symbols.xml> --out <补丁目录>`（可选 `--gvl` / `--tag-prefix` / `--filter` / `--regex` / `--tags-file` / `--xml-mode auto|replace-tree|incremental` / `--bind-mode native-import|prebound` / `--rw-mode native-rw|from-xml`）
- `run.ps1 apply -Project <基线快照.MCS> -Manifest <补丁目录>\manifest.json -Out <目标.MCS> -Commit -ExportAfter <提交后导出>`
- `run.ps1 audit --export <提交后导出>`（自动对 `Inovance_EVOs_Ethernet_FreeTag` 的 `WndDevice` 执行字节回环审计，未知驱动记入 `opaque_devices_preserved`）

核心不变量：
- `WndDevice` 主键为 `iWndDevID`，仅白名单允许更新已有行的 `lbObjects`；
- 强制四重证明：输入精确回环、输出精确回环、逆向还原精确相等、`CDevHalTcpip` IP/端口尾部 0 字节变动；
- 设备关联对象在 `System/ObjData` 中强制 `suffix[4] = 1`；推荐默认 `--bind-mode native-import`（`obj_id=0, bound_flag=0`，由原厂打开/F4 按对象名自动回填并与 `prebound` 12 表逐字节收敛）。

## 3. 在线原生自动同步（已打开 McgsSetStu，无弹窗）

### 3.1 一键在线同步

入口：`run.ps1 sync-plc-online sync`（`scripts/sync_plc_to_hmi_online.py`），附着既有热挂载连接后依次执行 `capabilities` → `device-catalog` → `device-freetag-import` → `compile` (F4) → `project-save` → 全量通道与变量回读核验：

```powershell
pwsh -NoProfile -File .\run.ps1 sync-plc-online sync `
  --connection '<connection.json>' `
  --project '<目标工程.MCS>' `
  --plc-project '.\PLC工程目录' `
  --skip-existing-channels `
  --out-dir '<验收输出目录>'
```

增量模式可传 `--ifa-addr 'http://localhost:9000'` 与 `--tags 'Application.触摸屏保持.变量1,Application.触摸屏保持.变量2'`（或 `--tags-file`）。

### 3.2 单条 Stu 在线原生命令

通过既有 `run.ps1 native-engineering --family stu --connection <connection.json> <子命令> --project <工程.MCS>` 调用，详见 [Stu 原生在线入口](stu-native-engineering.md)：

- `device-catalog`（只读枚举设备、`.ui` 路径及全部通道）
- `data-create-batch`（幂等批量创建 `Bool(1)/Numeric(2)/String(3)` 标量变量）
- `device-freetag-import`（动态定位 `.ui` 解析入口无弹窗导入 XML、保留旧绑定、自动创建与绑定变量并保存）
- `project-save`（持久化脏设备模块、脏数据模块与根工程）

## 4. 诚实验证边界

- `sync-tags-offline` 与 `sync-plc-offline` 仅证明归档回环与 12 表读写一致性（`native_compile_verified=false`），需经原厂 McgsSetStu F4 组态检查确认编译通过；
- `sync-plc-online` 执行真实原厂 F4 `compile`（验证 `native_compile_verified=true && errors==0`）与原生落盘；
- 两种方式均不代表运行态模拟或现场实体 PLC 联机通讯读写验证，投运前仍需现场通讯抽检。
