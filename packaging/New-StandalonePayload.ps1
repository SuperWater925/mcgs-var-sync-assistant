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
if ($DesktopPath -notmatch '^app/PlcMcgsSync\.App/bin/Release/net\d+\.\d+(?:-windows[\d.]*)?$') {
    throw '无效的桌面端相对输出目录。'
}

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

function Copy-Tree([string]$From, [string]$To) {
    Assert-PlainEntry $From
    foreach ($item in Get-ChildItem -LiteralPath $From -Force) {
        Assert-PlainEntry $item.FullName
        $target = Join-Path $To $item.Name
        if ($item.PSIsContainer) {
            if ($item.Name -in '.git','__pycache__','.venv','obj','bin','state','.tmp','.smoke') { continue }
            if ($From -eq $proSource -and $item.Name -in 'sources','artifacts') { continue }
            Copy-Tree $item.FullName $target
        } else {
            if ($item.Name -match '\.(pyc|pyo|pdb|bak|log|sqlite3.*|mcs|mcp|(?:ap|als|ams|zap)\d+(?:_\d+)?|chm)$') {
                throw "发现不应交付的文件 $($item.Name)"
            }
            Copy-Asset $item.FullName $target
        }
    }
}

# 目标目录必须还不存在，防止意外覆盖。只取确切要求的 staging 子树。
Assert-PlainEntry $inputRoot
if (Test-Path -LiteralPath $output) { throw '构建临时目录已存在。' }
foreach ($part in 'runtime','bundle','pro-assets','pro-assets/abi-adapter','pro-assets/abi-adapter/catalogs',
                  'pro-assets/delivery','pro-assets/delivery/source') {
    Assert-PlainEntry (Join-Path $inputRoot $part)
}
$proSource = [IO.Path]::GetFullPath("$root/$assets/delivery/source")
Copy-Tree (Join-Path $root $bridge) (Join-Path $output $bridge)
Copy-Tree "$inputRoot/bundle/engine" "$output/$bridge/bundle/engine"
Copy-Tree "$inputRoot/runtime/python" "$output/runtime/python"
foreach ($name in 'abi-adapter/catalogs/reference.json.gz','abi-adapter/catalogs/source-addresses.json',
                   'delivery/source/source-and-dependency-manifest.json') {
    Copy-Asset "$inputRoot/pro-assets/$name" "$output/$assets/$name" -AllowIdentical
}

# 使用构建机 Python，仅读取暂存区资料，不在构建期间执行内置解释器或加载桥接 DLL。
$interpreter = Resolve-EnginePython $root
& $interpreter -B -X utf8 -I "$PSScriptRoot/portable_payload.py" $output $root $inputRoot
if ($LASTEXITCODE) { throw '内置解释器、桥接或源码清单校验未通过。' }

# 从独立项目副本离线发布，所有输出均留在本次临时目录。
$project = Join-Path $WorkDir 'app/PlcMcgsSync.App'
Copy-Asset "$root/app/Directory.Build.targets" "$WorkDir/app/Directory.Build.targets"
foreach ($file in Get-ChildItem -LiteralPath "$root/app/PlcMcgsSync.App" -File) {
    if ($file.Extension -in '.cs','.csproj','.ico','.xaml','.targets','.ps1') {
        Copy-Asset $file.FullName (Join-Path $project $file.Name)
    }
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
