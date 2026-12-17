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

## Windows x64 绿色版附带的运行组件

下表路径以绿色版解压根目录为准。源代码包和供开发验收的轻量包不携带这些运行时。再分发时请保留组件随附的许可、版权和第三方声明。

| 组件与用途 | 许可与随包文件 |
| --- | --- |
| Microsoft .NET Windows Desktop Runtime 8.0.21（`Microsoft.WindowsDesktop.App`），供 WPF 和 Windows Forms 桌面端使用 | [WPF](https://github.com/dotnet/wpf/blob/v8.0.21/LICENSE.TXT) 和 [Windows Forms](https://github.com/dotnet/winforms/blob/v8.0.21/LICENSE.TXT) 开源代码采用 MIT。 |
| Microsoft .NET Core Runtime 8.0.22（`Microsoft.NETCore.App`），提供公共语言运行时和基础类库 | [.NET Runtime](https://github.com/dotnet/runtime/blob/v8.0.22/LICENSE.TXT) 开源代码采用 MIT。 |
| Python 3.14.7 嵌入式发行版，供同步引擎、SQLite 台账与桥接脚本使用 | Python Software Foundation License（PSF）及所含依赖声明见 `runtime/python/LICENSE.txt`。本包调整了 `python314._pth`，使解释器按相对路径加载引擎和桥接脚本。 |
| Capstone 5.0.9（发行元数据版本，Python 模块自报 5.0.7），供 McgsPro 的 ABI 适配使用 | BSD 三条款许可，版权与许可原文见 `runtime/python/Lib/site-packages/capstone-5.0.9.dist-info/LICENSE.TXT`。 |
| Pillow 13.0.0，供桥接脚本处理图像 | 本版按 [Pillow 官方说明](https://pillow.readthedocs.io/en/stable/about.html#license) 和发行文件标注为 MIT-CMU。旧版 HPND 标识不适用于本次分发。Pillow 和所含库的许可见 `runtime/python/Lib/site-packages/pillow-13.0.0.dist-info/licenses/LICENSE`。 |

两套 .NET 组件的版本均可在 `app/PlcMcgsSync.App/bin/Release/net8.0-windows/PlcMcgsSync.App.runtimeconfig.json` 的 `includedFrameworks` 中核对。Microsoft 二进制发行条款与第三方声明见同目录的 `DOTNET-LICENSE.txt` 和 `DOTNET-ThirdPartyNotices.txt`。

Pillow 所含字体与图像处理组件保留下列署名。

- Portions of this software are copyright © 2026 The FreeType Project (https://freetype.org). All rights reserved.
- This software is based in part on the work of the Independent JPEG Group.
- The LZW compression code in libtiff (`tif_lzw.c`) derives from software developed by the University of California, Berkeley.

## 系统与外部依赖

启动、体检和快捷方式脚本可使用 Windows PowerShell 5.1。博图采集器需要 .NET Framework 4.8。使用源码或轻量包时，请另行准备 Python 3.11+（含 SQLite）、.NET 8 Windows Desktop Runtime 和所需桥接依赖。

## 厂商软件与工程资料

本项目由社区维护，产品名称用于说明兼容范围。源码包和便携包均不包含西门子 TIA Portal 或昆仑通态 McgsStu、McgsPro 的原厂安装包、DLL、CHM 帮助文件、驱动或运行时。

- 博途采集需要本机获授权的 TIA Portal、匹配的 Openness PublicAPI 及相应访问权限。
- 组态工程读写按功能需要本地编辑器、驱动或匹配位数的数据库访问组件。汇川工程接入所需的 iFA Evolution 及相关服务也由用户另行准备。
- 源码包提供桥接实现和接口定义。绿色版另附 McgsPro 适配所需的 ABI 参考资料和配套校验文件。新建工程及部分离线测试使用的空白工程导出均需自行准备。
