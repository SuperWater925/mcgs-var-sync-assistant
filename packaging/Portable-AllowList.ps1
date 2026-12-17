#requires -Version 5.1
# 构建器和校验器只使用本脚本旁的独立发行清单，不能从待验包或外部暂存区加载规则。
function Read-PortableAllowList {
    $file = [IO.FileInfo]::new((Join-Path $PSScriptRoot 'Portable-AllowList.json'))
    if (-not $file.Exists -or ($file.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw '缺少可信的 Portable-AllowList.json。'
    }
    $list = [IO.File]::ReadAllText($file.FullName) | ConvertFrom-Json
    if ($list.schema -cne 'PlcMcgsSync.payload/v1') { throw '内置组件允许清单版本不符。' }
    foreach ($key in 'desktopSources','desktopFiles','bridgeSources','thirdPartyBridge','thirdPartyPython',
                     'pythonRuntime','dotnetRuntime','bridgeEngine','proShared','proExternal','proArchive') {
        if ($list.$key -isnot [array] -or -not $list.$key.Count) { throw "缺少允许清单分组 $key" }
        foreach ($path in $list.$key) {
            if ($path -isnot [string] -or $path -match '(^|/)\.{0,2}(/|$)|[ .](/|$)|[:\\\x00-\x1f<>|?*"]') {
                throw "允许清单路径无效 $key $path"
            }
        }
    }
    $list
}

function Assert-PortablePathSet([string[]]$Paths, [string[]]$Allowed, [string]$Scope) {
    $remaining = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($file in $Allowed) {
        if (-not $remaining.Add($file)) { throw "$Scope 允许清单重复 $file" }
    }
    foreach ($file in $Paths) {
        if (-not $remaining.Remove($file)) { throw "$Scope 含未声明或重复的文件 $file" }
    }
    if ($remaining.Count) { throw "$Scope 缺少允许清单文件 $($remaining -join '，')" }
}

# 只展开显式路径。桥接源码相对于桥接根目录，Pro 资料相对于 pro-assets，桌面端相对于发布目录。
function Get-PortablePayloadAllowList([string]$DesktopPath) {
    $desktop = $DesktopPath.TrimEnd('/')
    if ($desktop -notmatch '^app/PlcMcgsSync\.App/bin/Release/net\d+\.\d+(?:-windows[\d.]*)?$') {
        throw '无效的桌面端相对输出目录。'
    }
    $list = Read-PortableAllowList
    $list.pythonRuntime
    $list.thirdPartyPython
    foreach ($name in $list.desktopFiles + $list.dotnetRuntime) { "$desktop/$name" }
    $bridge = 'bridges/mcgs-engineering'
    foreach ($name in $list.bridgeSources + $list.thirdPartyBridge + $list.bridgeEngine) { "$bridge/$name" }
    foreach ($name in $list.proShared + $list.proExternal + $list.proArchive) {
        "$bridge/assets/pro-native-bridge/$name"
    }
    "$bridge/bundle/bundle.json"
    "$bridge/turnkey-location.json"
}

# 接受完整发行清单的路径。其余顶层文件、启动器与引擎源码由 Verify-Bundle 单独约束。
function Assert-PortablePayloadAllowList([string[]]$Paths, [string]$DesktopPath) {
    $payloadPaths = @($Paths -match '^(?:app|runtime|bridges)(?:[/\\]|$)')
    Assert-PortablePathSet $payloadPaths @(Get-PortablePayloadAllowList $DesktopPath) '内置组件'
}
