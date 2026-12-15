---
name: mcgs-engineering
description: 在昆仑通态变量同步助手中核对 PLC 变量与 McgsStu、McgsPro 设备通道，预检同步计划并回读验证。
---

# 昆仑通态变量同步助手 · 工程桥接

`mcgs-var-sync-assistant` 的纯源码版保留编译所需的接口声明、源码位置和校验值，不含现场运行快照、工程模板或运行时。先看[构建与运行条件](README.md)，核对本机组态软件、驱动与桥接组件的版本。

## 找到入口

- `run.ps1` 分派命令，`scripts/` 处理变量导出和同步，`scripts/native/` 处理工程记录。
- `assets/` 存放适配器和桥接源码，`references/` 说明驱动与验证步骤。
- `tools/` 提供离线辅助工具，`tests/` 和 `scripts/test_*.py` 存放检查用例。

## 同步变量

1. 确认获准操作的工程、CPU、设备行和驱动。备份原工程，记录校验值。只读提取 PLC 变量。
2. 西门子 S7Plus 可选 McgsStu（`.MCS`）或 McgsPro（`.MCP`），见 [S7Plus 同步](references/plc-s7plus-sync.md)。汇川 FreeTag 选 McgsStu，见 [FreeTag 同步](references/plc-freetag-sync.md)。
3. 在本目录用 `pwsh -NoProfile -File ./run.ps1 sync-plc-offline --help` 查看参数。先加 `--dry-run` 预检，核对变量路径、类型、权限和已有绑定。FreeTag 预检也需指定未占用的新路径 `--out`。
4. 确认变更范围后，离线同步只输出新副本。在线同步前核对当前连接和目标工程。设备不唯一、驱动不匹配或写入结果不明时，先回读核实，避免重复写入。
5. 按[设备变量与绑定](references/device-variables.md)核对通道、变量名、对象 ID 和类型。分别记录文件回读、原厂组态检查、重开和实际通信结果，未验证的项目明确标注。

本目录采用 GNU AGPL-3.0（`AGPL-3.0-only`），见 [LICENSE](LICENSE)。第三方适配器来源和许可见 [THIRD_PARTY_LICENSE.txt](assets/pro-3.5-cli/THIRD_PARTY_LICENSE.txt)。
