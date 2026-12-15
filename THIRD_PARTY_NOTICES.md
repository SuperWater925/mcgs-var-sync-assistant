# 昆仑通态变量同步助手 · 第三方说明

昆仑通态变量同步助手（`mcgs-var-sync-assistant`）及 `bridges/mcgs-engineering/` 中的自研代码采用 **GNU AGPL-3.0**（SPDX `AGPL-3.0-only`）。完整条款见随包提供的 [LICENSE](LICENSE)。桥接源码目录也保留同一份许可证。下列第三方代码保留原作者的版权与许可。

## 源码中保留的第三方代码

McgsPro 3.5 命令行适配器使用了 MCGS MCP Editor contributors 的代码。源码包在 `bridges/mcgs-engineering/assets/pro-3.5-cli/THIRD_PARTY_LICENSE.txt` 保留其版权与 MIT 许可证。原文如下。

```text
MIT License

Copyright (c) 2026 MCGS MCP Editor contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## 需另行安装的依赖

| 组件 | 使用范围 |
| --- | --- |
| Python 3.11 及以上版本、SQLite | 同步引擎使用 Python 标准库，通过 `sqlite3` 维护本地台账。 |
| .NET 8 Windows Desktop Runtime | 桌面端使用 WPF 和 Windows Forms。 |
| .NET Framework 4.8、PowerShell | 博途采集器使用 .NET Framework。启动、体检与打包脚本使用 PowerShell。 |
| Capstone 5.x | McgsPro 业务引擎的源码生成和 ABI 适配。版本范围见桥接目录下的 `assets/pro-native-bridge/abi-adapter/requirements.txt`。 |
| Pillow 10 及以上版本 | 桥接目录中的图像处理、离线预览及相关测试。依赖清单见该目录下的 `scripts/requirements-tests.txt`。 |

上述依赖由用户按功能自行准备，版本与许可信息以对应发行版随附的说明为准。

## 厂商软件与工程资料

本项目由社区维护，产品名称用于说明兼容范围。源码包和便携包均不包含西门子 TIA Portal 或昆仑通态 McgsStu、McgsPro 的原厂安装包、DLL、CHM 帮助文件、驱动或运行时。

- 博途采集需要本机获授权的 TIA Portal、匹配的 Openness PublicAPI 及相应访问权限。
- 组态工程读写按功能需要本地编辑器、驱动或匹配位数的数据库访问组件。汇川工程接入所需的 iFA Evolution 及相关服务也由用户另行准备。
- 源码包提供桥接实现和接口定义。McgsPro 在线适配所需的完整 ABI 参考资料、现场验证资料及部分离线操作使用的空白工程模板均不随包提供。请按桥接源码目录的说明核对本地资料。
