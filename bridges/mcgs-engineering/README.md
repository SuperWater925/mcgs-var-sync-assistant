# 昆仑通态变量同步助手 · mcgs-engineering

这是 `mcgs-var-sync-assistant` 的工程桥接源码。它包含 PLC 变量清单解析、设备通道与实时数据库适配、Windows 共享桥和 McgsStu / McgsPro 业务组件。入口说明见 [SKILL.md](SKILL.md)。

**本目录不含西门子、昆仑通态或其他厂商的安装介质、DLL、可执行程序、帮助文件、驱动或第三方运行时。** 不附客户工程、空白工程导出、连接记录或本机审计快照。编译这些组件不需要安装博途或组态软件。实际连接时需要用户自行准备获授权的软件和匹配的本地运行资料。

## 在 Windows 上构建

在本目录打开 PowerShell 7.3 或更高版本。准备 Python 3.11 或更高版本、.NET Framework 4.x 的 32 位 C# 编译器及框架程序集。桥接目标为 x86，与桌面端的 .NET 8 构建分开。Pro 源码生成器使用 Capstone 5.x。构建脚本不安装依赖，不启用连接，不打开工程。

以下命令用独立环境安装开发依赖，每次创建新的输出目录。也可用已有的 Python 环境和离线依赖源。建议检出到较短的本地路径，按仓库的 `.gitattributes` 保留原始换行。

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true  # PowerShell 7.3+
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $csc -PathType Leaf)) { throw '请准备 .NET Framework x86 编译器' }
$out = Join-Path ([IO.Path]::GetTempPath()) ('mcgs-build-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $out
python -B -m venv "$out\venv"
$py = "$out\venv\Scripts\python.exe"
$pro = '.\assets\pro-native-bridge'
& $py -B -m pip install -r "$pro\abi-adapter\requirements.txt"
```

### 1. 编译共享桥和配套客户端

```powershell
& $py -B "$pro\portable-bridge\build.py" --output "$out\bridge" --csc $csc
```

输出在 `bridge` 子目录，包括 `McgsPortableBridge_v6.dll`、`McgsPortableHook_v6.dll`、`McgsPortableAttach_v6.exe` 和 `portable-bridge-manifest.json`。构建结束后无需运行生成的程序。

### 2. 编译 McgsStu 业务组件

```powershell
& $py -B .\assets\stu-native\src\build-engine.py --out "$out\stu" --csc $csc
```

生成 `stu\McgsStuBusinessEngine.dll` 和 `stu\stu-engine-manifest.json`。脚本读取同目录的 C# 源文件及 `profile` 中的接口定义，输出目录必须尚未创建。

### 3. 生成并编译 McgsPro 业务组件

```powershell
& $py -B "$pro\portable-engine\build_generic.py" --output-directory "$out\pro"
& "$out\pro\build-release.ps1" -Csc $csc
Get-ChildItem -LiteralPath "$out\bridge","$out\stu","$out\pro" -File |
    Where-Object Extension -in '.dll','.exe' | Get-FileHash -Algorithm SHA256
```

第一步核对源码与清单，生成 181 份 C# 编译输入、`release-source-manifest.json` 和编译脚本。第二步生成 `pro\McgsEngineering.Portable.dll`。清单中的 `compiler_invoked` 记录第一步的状态，第二步的编译结果以编译器退出码和生成文件为准。

## 编译输入与运行条件

- `delivery/source/sources` 保留 178 份清单指定的 C# 源码，文件名中的历史批次号属于源码索引。修改时须一起核对 [源码清单](assets/pro-native-bridge/delivery/source/source-and-dependency-manifest.json) 和 [源码位置表](assets/pro-native-bridge/abi-adapter/catalogs/source-addresses.json)。不要批量改换行或格式。
- 编译时只需 [17 个模块名](assets/pro-native-bridge/abi-adapter/catalogs/build-modules.json) 和清单里的依赖名称与校验值。未附 `abi-adapter/catalogs/reference.json.gz` 或 `delivery/source/artifacts/` 下的 161 份现场资料。仅从源码生成时，`runtime_profiles_verified` 为 `false`。如给出资料目录，生成器会完整校验它。
- **编译成功不等于已具备在线写入条件。** 在受控的本地工作副本中准备匹配的 Pro 参考目录和全部运行资料，再按 [Pro 适配说明](assets/pro-native-bridge/abi-adapter/README.md) 核验。`portable-engine/materialize.py` 可以通过 `--source-stage` 指向含清单及 `artifacts/` 的本地目录，通过 `--abi-catalog` 指向配套的参考目录文件。运行准备仍逐项检查依赖。资料缺失或校验失败时请停止，不要用空文件替代，也不要把这些资料提交到仓库。
- [Stu 接口定义](assets/stu-native/profile/README.md)包含版本相关的函数特征、布局和角色信息，由 Stu 构建清单校验。它不能代替本机的组态软件或驱动。
- 现有工程的离线读写需本机数据库访问组件。新建工程及部分离线测试还使用本机准备的 `assets/pro-3.5-cli/assets/blank-project*.json`，这些导出不随源码提供。原厂编译、重开和设备通信需要在相应环境中单独验证。
- 软件包工具默认未指定下载仓库。仅在明确使用自己的发布源时才设置 `MCGS_RELEASE_REPOSITORY`（格式为 `owner/repository`）。源码版不需要下载旧版整合包。不要把本机整合包、原厂文件、工程路径或凭证放入公开发布物。

## 静态自检

在干净的源码目录执行以下命令，无需连接 PLC 或触摸屏。清单核对和公开内容检查不替代现场验收。

```powershell
python -B scripts/check_repository.py
python -B scripts/audit_public_content.py
```

## 许可证

昆仑通态变量同步助手的自研代码采用 **GNU AGPL-3.0**（SPDX `AGPL-3.0-only`），全文见 [LICENSE](LICENSE)。`assets/pro-3.5-cli` 的第三方来源保留 [MCGS MCP Editor 原许可](assets/pro-3.5-cli/THIRD_PARTY_LICENSE.txt)。其他组件说明见[第三方许可说明](references/turnkey-third-party.md)。本项目由社区维护，与原厂无隶属关系。
