#requires -Version 5.1
# 只创建合成目录与占位文件。所有输入反例均须在复制、调用 Python 或发布桌面端之前失败。
[CmdletBinding()]
param([string]$WorkDir = [IO.Path]::GetTempPath(), [switch]$Json)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\Portable-AllowList.ps1"
$list = Read-PortableAllowList
$desktop = 'app/PlcMcgsSync.App/bin/Release/net8.0-windows'
$paths = @(Get-PortablePayloadAllowList $desktop)
$parent = (Get-Item -LiteralPath $WorkDir -Force).FullName.TrimEnd('\')
$name = 'payload-test-' + [Guid]::NewGuid().ToString('N')
$sandbox = Join-Path $parent $name
$stage = Join-Path $sandbox 'input'
$bridge = Join-Path $sandbox 'bridges/mcgs-engineering'
$app = Join-Path $sandbox 'app/PlcMcgsSync.App'
$builder = Join-Path $sandbox 'packaging/New-StandalonePayload.ps1'
$rejected = [Collections.Generic.List[string]]::new()

function Write-Fixture([string]$Root, [string]$Relative, [string]$Body = '{}') {
    $path = Join-Path $Root $Relative
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($path))
    [IO.File]::WriteAllText($path, $Body)
}

function Assert-Rejected([scriptblock]$Action, [string]$ExpectedPath, [string]$Reason = '未声明或重复') {
    try { & $Action } catch {
        if (-not $_.Exception.Message.Contains($ExpectedPath) -or -not $_.Exception.Message.Contains($Reason)) { throw }
        if ([IO.Directory]::Exists("$sandbox/payload")) { throw '拦截前已开始写入载荷。' }
        $rejected.Add($ExpectedPath)
        return
    }
    throw "未拦截 $ExpectedPath"
}

[void](New-Item -Path $sandbox -ItemType Directory)
try {
    [void][IO.Directory]::CreateDirectory("$sandbox/packaging")
    foreach ($script in 'New-StandalonePayload.ps1','Portable-Inventory.ps1','Portable-AllowList.ps1','Portable-AllowList.json') {
        [IO.File]::Copy("$PSScriptRoot/$script","$sandbox/packaging/$script")
    }
    foreach ($file in $list.pythonRuntime + $list.thirdPartyPython + $list.bridgeEngine + 'bundle/bundle.json') {
        Write-Fixture $stage $file
    }
    foreach ($file in $list.proShared + $list.proExternal + $list.proArchive) { Write-Fixture $stage "pro-assets/$file" }
    foreach ($file in $list.bridgeSources + $list.thirdPartyBridge) { Write-Fixture $bridge $file }
    foreach ($file in $list.proShared) { Write-Fixture $bridge "assets/pro-native-bridge/$file" }
    $source = 'assets/pro-native-bridge/delivery/source'
    Write-Fixture $bridge "$source/source-and-dependency-manifest.json" '{"sources":[{"name":"Demo.cs"}],"owned_artifacts":[]}'
    Write-Fixture $bridge "$source/sources/Demo.cs"
    foreach ($file in $list.desktopSources) { Write-Fixture $app $file }

    $build = { & $builder -WorkDir $sandbox -DesktopPath $desktop -BridgeStagingDir $stage }
    $trees = @{
        $stage = @('local.config','runtime/python/state/local.config','runtime/python/Lib/site-packages/PIL/extra.ini',
            'bundle/engine/bridge/local.config','bundle/engine/business/stu/extra.json',
            'pro-assets/abi-adapter/catalogs/extra.json','pro-assets/delivery/source/artifacts/extra.ini')
        $bridge = @('scripts/local.config','assets/pro-3.5-cli/user.ini',"$source/sources/Extra.cs")
        $app = @('Extra.cs','local.config')
    }
    foreach ($tree in $trees.Keys) {
        foreach ($relative in $trees[$tree]) {
            Write-Fixture $tree $relative
            Assert-Rejected $build $relative
            [IO.File]::Delete((Join-Path $tree $relative))
        }
    }
    $proof = 'pro-assets/delivery/source/pro-source-public.json'
    [IO.File]::Delete((Join-Path $stage $proof))
    Assert-Rejected $build $proof '缺少允许清单文件'
    $inputCount = $rejected.Count

    # 模拟额外文件也已写进动态清单的情况，必须由独立发行范围拦截。
    Assert-PortablePayloadAllowList ($paths + 'README.md') "$desktop/"
    foreach ($extra in "$desktop/extra.config",'runtime/python/extra.ini',
            'bridges/mcgs-engineering/scripts/local.config','bridges/mcgs-engineering/bundle/debug.json',
            'runtime/python/PYTHON.EXE') {
        Assert-Rejected { Assert-PortablePayloadAllowList ($paths + $extra) $desktop } $extra
    }
    $missing = 'runtime/python/python.exe'
    Assert-Rejected { Assert-PortablePayloadAllowList @($paths -ne $missing) $desktop } $missing '缺少允许清单文件'

    $summary = [pscustomobject]@{
        ok = $true
        payloadFiles = $paths.Count
        buildRejected = $inputCount
        manifestRejected = $rejected.Count - $inputCount
        rejected = $rejected.ToArray()
    }
} finally {
    $item = Get-Item -LiteralPath $sandbox -Force
    if ($item.Parent.FullName.TrimEnd('\') -ne $parent -or $item.Name -ne $name -or
        ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw "拒绝清理异常目录 $sandbox" }
    Remove-Item -LiteralPath $item.FullName -Recurse -Force
}
if ($Json) { $summary | ConvertTo-Json } else { $summary }
