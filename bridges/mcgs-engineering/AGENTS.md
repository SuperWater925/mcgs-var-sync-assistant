# 工程桥接维护约定

适用于昆仑通态变量同步助手（`mcgs-var-sync-assistant`）的 `mcgs-engineering` 目录。

- 先读 [SKILL.md](SKILL.md)，按设备驱动选择 `references/` 中的说明。区分 McgsStu 和 McgsPro 的工程格式与接口。
- 只用获准的工程和副本。先只读核对，再预检差异。不要自动启动现场工程或改写 PLC 程序。
- 写入前备份，写入后回读。结果不明时先查当前状态。分别报告原厂检查、重开和通信验证结果。
- 保持纯源码范围。不要提交工程模板、运行时、连接文件、缓存或现场数据。
- 修改后按 [CONTRIBUTING.md](CONTRIBUTING.md) 更新清单并检查公开内容。缺少依赖时，说明受影响的检查。

本目录采用 GNU AGPL-3.0（`AGPL-3.0-only`），见 [LICENSE](LICENSE)。第三方适配器来源和许可见 [THIRD_PARTY_LICENSE.txt](assets/pro-3.5-cli/THIRD_PARTY_LICENSE.txt)。
