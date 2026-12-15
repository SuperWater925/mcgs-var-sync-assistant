# 参与昆仑通态变量同步助手开发

本项目及 `bridges/mcgs-engineering/` 的自研代码采用 **GNU AGPL-3.0**（`AGPL-3.0-only`），见 [LICENSE](LICENSE)。提交前请确认有权按该许可贡献相关代码。引入第三方组件时，请注明来源、版本和许可，保留原始声明，并更新[第三方说明](THIRD_PARTY_NOTICES.md)。

## 准备改动

1. 用合成标签和最小示例描述预期行为、实际结果与复现步骤。请注明操作系统、PLC 平台、组态软件版本、设备驱动、工程格式和操作模式。敏感问题请按[安全报告流程](SECURITY.md)处理。
2. 将改动限制在对应模块。引擎与测试见 [engine](engine/README.md) 和 `tests/`，桌面端见 [app](app/README.md)，采集器见 [collectors](collectors/TiaOpennessCollector/README.md)。修改桥接层时另请阅读[桥接贡献指南](bridges/mcgs-engineering/CONTRIBUTING.md)。
3. 修复缺陷时补充能复现问题的回归测试。涉及同步写入时，应检查未选中对象、共享绑定、引用保护和失败后的工程状态。使用获授权的一次性工程副本，保留原件备份。

## 在本地验证

在仓库根目录运行 Python 单测。

```powershell
python -B -X utf8 -m unittest discover -s tests -v
```

已按[构建说明](README.md)准备定版 Release 产物及本地依赖时，可进一步运行无头验收。

```powershell
pwsh -NoProfile -File .\scripts\Verify-All.ps1 -IncludePackaging
```

新增引擎源码时，请同步维护 `packaging/Portable-Requirements.psd1`，并按[便携包说明](packaging/README.md)检查缺件拦截和解压后的文件完整性。桥接源码清单依赖文件内容，请避免无关的全目录格式化或换行转换。

## 提交前检查

- 使用 `git diff --cached --name-only` 和 `git diff --cached` 检查暂存内容。不要提交实际工程、厂商文件、现场导出、连接记录、数据库、日志、凭据、本机路径或生成的二进制文件。
- 在合并请求中列出变更原因、受影响模块、实际运行的命令和通过、失败及跳过数量。单独列出原厂编译、独立回读、重开复检和设备通信的实测范围。尚未验证的项目请明确标出。
