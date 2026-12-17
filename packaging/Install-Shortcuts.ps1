#requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$DesktopShortcut,
    [switch]$AutoStartTray,
    [switch]$Uninstall,
    [switch]$DryRun,
    [ValidateNotNullOrEmpty()][string]$TargetDir
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $root 'scripts\Start-PlcMcgsSync.ps1'
. "$PSScriptRoot\Portable-Inventory.ps1"
$app = if (-not $Uninstall) { Join-Path (Get-DesktopOutput $root -AllowDebug) 'PlcMcgsSync.App.exe' }
$powerShellExe = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
# 隐藏 PowerShell 控制台。登录启动另给脚本传 -Minimized，由桌面端控制托盘模式。
$launchArgs = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $launcher

$override = $null
if ($PSBoundParameters.ContainsKey('TargetDir')) {
    if ([string]::IsNullOrWhiteSpace($TargetDir)) { throw 'TargetDir 不能为空白。' }
    $provider = $null
    $drive = $null
    $override = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
        $TargetDir, [ref]$provider, [ref]$drive)
    if ($provider.Name -ne 'FileSystem' -or -not $override -or [IO.File]::Exists($override)) {
        throw 'TargetDir 必须指向文件系统目录。'
    }
}

$definitions = @(
    @{ kind = 'Desktop'; folder = 'DesktopDirectory'; name = 'PlcMcgsSync.lnk' }
    @{ kind = 'Startup'; folder = 'Startup'; name = 'PlcMcgsSync-Tray.lnk' }
)
$removeBoth = $Uninstall -and -not ($DesktopShortcut -or $AutoStartTray)
$actions = @()
foreach ($def in $definitions) {
    if (-not $removeBoth -and (($def.kind -eq 'Desktop' -and -not $DesktopShortcut) -or
                               ($def.kind -eq 'Startup' -and -not $AutoStartTray))) { continue }
    $dir = $override
    if (-not $dir) {
        $dir = [Environment]::GetFolderPath([Environment+SpecialFolder]$def.folder,
                                            [Environment+SpecialFolderOption]::DoNotVerify)
        if (-not $dir) { throw "无法定位当前用户的 $($def.folder) 目录。" }
    }
    $actions += [pscustomobject]@{
        kind             = $def.kind
        path             = Join-Path $dir $def.name
        action           = if ($Uninstall) { 'Absent' } else { 'Create' }
        targetPath       = $powerShellExe
        arguments        = if ($def.kind -eq 'Startup') { "$launchArgs -Minimized" } else { $launchArgs }
        workingDirectory = $root
        description      = "MCGS 变量同步助手 [PlcMcgsSync/$($def.kind)]"
        iconLocation     = "$app,0"
        windowStyle      = 7
    }
}

function Test-OwnedShortcut($Shell, $Item, [string]$Path, [switch]$LegacyStartup) {
    # 旧版快捷方式使用 RemoteSigned 或缺少 -Minimized，仍须精确匹配本安装的标识、路径和全部旧参数。
    $expectedArgs = @($Item.arguments)
    if ($LegacyStartup) {
        $expectedArgs = @($Item.arguments.Replace('ExecutionPolicy Bypass','ExecutionPolicy RemoteSigned'))
        if ($Item.kind -eq 'Startup') {
            $expectedArgs += $launchArgs,$launchArgs.Replace('ExecutionPolicy Bypass','ExecutionPolicy RemoteSigned')
        }
    }
    if (-not [IO.File]::Exists($Path) -or
        (Get-Item -LiteralPath $Path -Force).LinkType -in 'SymbolicLink','Junction') { return $false }
    $link = $Shell.CreateShortcut($Path)
    try {
        return ($link.Description -eq $Item.description -and
                $link.TargetPath -eq $Item.targetPath -and
                $link.WorkingDirectory -eq $Item.workingDirectory -and
                $link.Arguments -in $expectedArgs)
    } finally {
        [void][Runtime.InteropServices.Marshal]::ReleaseComObject($link)
    }
}

function New-OwnedShortcut($Shell, $Item) {
    $dir = Split-Path -Parent $Item.path
    [void][IO.Directory]::CreateDirectory($dir)
    # 同目录暂存并回读。Move 的双参数重载在目标已存在时拒绝覆盖。
    $temp = Join-Path $dir ('PlcMcgsSync-' + [Guid]::NewGuid().ToString('N') + '.lnk')
    try {
        $link = $Shell.CreateShortcut($temp)
        try {
            $link.TargetPath = $Item.targetPath
            $link.Arguments = $Item.arguments
            $link.WorkingDirectory = $Item.workingDirectory
            $link.Description = $Item.description
            $link.IconLocation = $Item.iconLocation
            $link.WindowStyle = $Item.windowStyle
            $link.Save()
        } finally {
            [void][Runtime.InteropServices.Marshal]::ReleaseComObject($link)
        }
        if (-not (Test-OwnedShortcut $Shell $Item $temp)) { throw "快捷方式回读失败 $temp" }
        if ($Item.action -eq 'Update') {
            if (-not (Test-OwnedShortcut $Shell $Item $Item.path -LegacyStartup)) {
                throw "旧链接身份已变化，保留 $($Item.path)"
            }
            [IO.File]::Replace($temp, $Item.path, [NullString]::Value)
        } else {
            [IO.File]::Move($temp, $Item.path)
        }
    } finally {
        if ([IO.File]::Exists($temp)) { Remove-Item -LiteralPath $temp -Force }
    }
}

$shell = $null
$changed = 0
try {
    # 先核实所有目标。预览只读取已有链接，不创建目录或保存快捷方式。
    foreach ($item in $actions) {
        if (Test-Path -LiteralPath $item.path) {
            if (-not $shell) { $shell = New-Object -ComObject WScript.Shell }
            if (Test-OwnedShortcut $shell $item $item.path) {
                $item.action = if ($Uninstall) { 'Remove' } else { 'Keep' }
            } elseif (Test-OwnedShortcut $shell $item $item.path -LegacyStartup) {
                $item.action = if ($Uninstall) { 'Remove' } else { 'Update' }
            } else {
                $item.action = 'Conflict'
            }
        }
    }
    $conflicts = @($actions | Where-Object { $_.action -eq 'Conflict' })
    if (-not $DryRun -and $actions.Count) {
        if ($conflicts.Count) { throw "存在同名但不属于本安装目录的链接，已保留 $($conflicts.path -join '，')" }
        if (-not $Uninstall) {
            foreach ($file in @($launcher, $app, $powerShellExe)) {
                if (-not [IO.File]::Exists($file)) { throw "缺少启动文件 $file" }
            }
        }
        foreach ($item in $actions) {
            if ($item.action -in @('Create', 'Update')) {
                if (-not $shell) { $shell = New-Object -ComObject WScript.Shell }
                New-OwnedShortcut $shell $item
                $changed++
            } elseif ($item.action -eq 'Remove') {
                if (-not (Test-OwnedShortcut $shell $item $item.path) -and
                    -not (Test-OwnedShortcut $shell $item $item.path -LegacyStartup)) {
                    throw "链接身份已变化，保留 $($item.path)"
                }
                Remove-Item -LiteralPath $item.path
                $changed++
            }
        }
    }
    [pscustomobject]@{
        dryRun = $DryRun.IsPresent
        uninstall = $Uninstall.IsPresent
        targetDir = $override
        root = $root
        actions = $actions
        changedCount = $changed
        conflictCount = $conflicts.Count
    } | ConvertTo-Json -Depth 5
} finally {
    if ($shell) { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shell) }
}
