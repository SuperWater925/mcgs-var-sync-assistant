#requires -Version 5.1
# 仅由构建器在 -Standalone 时调用，所有 obj、bin 和生成文件都位于本次构建的临时目录。
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$WorkDir,
    [Parameter(Mandatory)][string]$BridgeStagingDir,
    [Parameter(Mandatory)][string]$DesktopPath
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$output = Join-Path $WorkDir 'payload'
$bridge = 'bridges/mcgs-engineering'
$assets = "$bridge/assets/pro-native-bridge"
$inputRoot = (Get-Item -LiteralPath $BridgeStagingDir -Force).FullName
. "$PSScriptRoot\Portable-Inventory.ps1"
. "$PSScriptRoot\Portable-AllowList.ps1"
$expectedPayload = @(Get-PortablePayloadAllowList -DesktopPath $DesktopPath)
$list = Read-PortableAllowList

function Assert-PlainEntry([string]$Path) {
    if (Test-RedirectedEntry (Get-Item -LiteralPath $Path -Force)) {
        throw "拒绝从重定向位置打包 $Path"
    }
}

function Copy-Asset([string]$Source, [string]$Target, [switch]$AllowIdentical) {
    Assert-PlainEntry $Source
    if ($AllowIdentical -and [IO.File]::Exists($Target)) {
        if ((Get-FileHash -LiteralPath $Source).Hash -ne (Get-FileHash -LiteralPath $Target).Hash) {
            throw "外部资料与同版桥接源文件不一致 $Source"
        }
        return
    }
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($Target))
    [IO.File]::Copy($Source, $Target, $false)
}

# 枚举仅用于发现清单差异。包括隐藏文件，在进入子目录前检查重定向。
function Get-PayloadFileName([string]$Directory, [switch]$DesktopSource) {
    function Read-Directory([IO.DirectoryInfo]$Folder, [string]$Prefix) {
        if ($Folder.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "拒绝从重定向位置打包 $($Folder.FullName)"
        }
        foreach ($entry in $Folder.EnumerateFileSystemInfos()) {
            $relative = $Prefix + $entry.Name
            if ($entry -is [IO.DirectoryInfo]) {
                # 桌面项目已有的编译输出与独立离线发布无关，不读取其内容。
                if ($DesktopSource -and $relative -in 'bin','obj') { continue }
                Read-Directory $entry "$relative/"
            } elseif ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "拒绝从重定向位置打包 $relative"
            } else { $relative }
        }
    }
    Read-Directory ([IO.DirectoryInfo]::new($Directory)) ''
}

# 在创建输出、启动 Python 或 dotnet 前，对所有输入树做双向清点。
if (Test-Path -LiteralPath $output) { throw '构建临时目录已存在。' }
$staged = @(Get-PayloadFileName $inputRoot)
$repoFiles = @(Get-PayloadFileName "$root/$bridge")
$contract = [IO.File]::ReadAllText("$root/$assets/delivery/source/source-and-dependency-manifest.json") | ConvertFrom-Json
$pythonFiles = $list.pythonRuntime + $list.thirdPartyPython
$shared = $list.proShared
$stageFiles = @(
    $pythonFiles
    $list.bridgeEngine
    # 旧版原始资料允许省略发布模板和仓内已有的模块表。
    if ('bundle/bundle.json' -in $staged) { 'bundle/bundle.json' }
    foreach ($name in $shared + $list.proExternal) {
        if ($name -eq 'abi-adapter/catalogs/build-modules.json' -and "pro-assets/$name" -notin $staged) { continue }
        "pro-assets/$name"
    }
    # 原始资料只认仓内合同列出的逐个路径。已脱敏内包必须与公开记录成对提供。
    if ($staged -match '^pro-assets/delivery/source/pro-source-') {
        foreach ($name in $list.proArchive) { "pro-assets/$name" }
    } else {
        foreach ($row in $contract.owned_artifacts) { "pro-assets/delivery/source/artifacts/$($row.task_relative_file)" }
    }
)
Assert-PortablePathSet $staged $stageFiles '桥接暂存区'
$bridgeFiles = @(
    $list.bridgeSources
    $list.thirdPartyBridge
    foreach ($name in $shared) { "assets/pro-native-bridge/$name" }
)
$proInputs = @(foreach ($row in $contract.sources) { "assets/pro-native-bridge/delivery/source/sources/$($row.name)" })
Assert-PortablePathSet $repoFiles ($bridgeFiles + $proInputs) '桥接源码'
Assert-PortablePathSet @(Get-PayloadFileName "$root/app/PlcMcgsSync.App" -DesktopSource) $list.desktopSources '桌面源码'

foreach ($name in $bridgeFiles) {
    Copy-Asset "$root/$bridge/$name" "$output/$bridge/$name"
}
foreach ($name in $list.bridgeEngine) { Copy-Asset "$inputRoot/$name" "$output/$bridge/$name" }
foreach ($name in $pythonFiles) { Copy-Asset "$inputRoot/$name" "$output/$name" }
foreach ($name in $shared + $list.proExternal) {
    if ("pro-assets/$name" -in $stageFiles) {
        Copy-Asset "$inputRoot/pro-assets/$name" "$output/$assets/$name" -AllowIdentical
    }
}

# 使用构建机 Python，仅读取暂存区资料，不在构建期间执行内置解释器或加载桥接 DLL。
$interpreter = Resolve-EnginePython $root
& $interpreter -B -X utf8 -I "$PSScriptRoot/portable_payload.py" $output $root $inputRoot
if ($LASTEXITCODE) { throw '内置解释器、桥接或源码清单校验未通过。' }

# 从独立项目副本离线发布，所有输出均留在本次临时目录。
$project = Join-Path $WorkDir 'app/PlcMcgsSync.App'
Copy-Asset "$root/app/Directory.Build.targets" "$WorkDir/app/Directory.Build.targets"
foreach ($name in $list.desktopSources) {
    Copy-Asset "$root/app/PlcMcgsSync.App/$name" "$project/$name"
}
$publish = Join-Path $output $DesktopPath
$oldTelemetry = $env:DOTNET_CLI_TELEMETRY_OPTOUT
$oldNotify = $env:DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE
try {
    $env:DOTNET_CLI_TELEMETRY_OPTOUT = '1'
    $env:DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE = '1'
    $argsList = @('publish', "$project/PlcMcgsSync.App.csproj", '-c','Release','-r','win-x64',
        '--self-contained','true','-o',$publish,'-warnaserror','--disable-build-servers',
        '-p:UseSharedCompilation=false','-p:NuGetAudit=false',"-p:RestoreSources=$project",
        '-p:IncludeSourceRevisionInInformationalVersion=false')
    $log = & dotnet @argsList 2>&1
    if ($LASTEXITCODE -ne 0) { throw "离线自包含发布失败 $($log -join [Environment]::NewLine)" }
    Write-Verbose ($log -join [Environment]::NewLine)
} finally {
    $env:DOTNET_CLI_TELEMETRY_OPTOUT = $oldTelemetry
    $env:DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE = $oldNotify
}
$runtime = [IO.File]::ReadAllText("$publish/PlcMcgsSync.App.runtimeconfig.json") | ConvertFrom-Json
foreach ($name in 'Microsoft.NETCore.App','Microsoft.WindowsDesktop.App') {
    $selected = @($runtime.runtimeOptions.includedFrameworks | Where-Object { $_.name -eq $name })
    if ($selected.Count -ne 1 -or [version]$selected[0].version -lt [version]'8.0') { throw "需要 $name 8.0 或更新版本。" }
}
Assert-PortablePathSet @(Get-PayloadFileName $output) $expectedPayload '内置组件'
