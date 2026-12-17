#requires -Version 5.1
# 构建、体检和隔离测试使用同一套扫描规则。允许从用户指定的根目录读取，
# 但不跟随其下可将遍历重定向到其他项目的符号链接或联接。
function Test-RedirectedEntry($Item) {
    if (-not ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
    $link = Get-Item -LiteralPath $Item.FullName -Force
    return $link.LinkType -in 'SymbolicLink','Junction'
}

function Get-EngineSource([string]$Root, $Spec) {
    function Read-SourceDirectory([string]$Directory) {
        foreach ($entry in Get-ChildItem -LiteralPath $Directory -Force) {
            if ($entry.Name -in '__pycache__','state','logs','obj','bin' -or $entry.Name.StartsWith('.')) { continue }
            if (-not $entry.PSIsContainer -and $entry.Extension -notin $Spec.EngineExtensions) { continue }
            if (Test-RedirectedEntry $entry) { throw "引擎源码链接可能越过项目边界 $($entry.FullName)" }
            if ($entry.PSIsContainer) { Read-SourceDirectory $entry.FullName }
            else { $entry.FullName.Substring($Root.Length + 1).Replace('\','/') }
        }
    }
    $files = @(Read-SourceDirectory (Join-Path $Root 'engine') | Sort-Object)
    foreach ($entry in $Spec.EngineEntryPoints) {
        if ($entry -notin $files) { throw "缺少引擎入口 $entry" }
    }
    $files
}

function Get-DesktopOutput([string]$Root, [string]$Project = 'PlcMcgsSync.App', [switch]$AllowDebug) {
    $configs = @('Release')
    if ($AllowDebug) { $configs += 'Debug' }
    foreach ($config in $configs) {
        $parent = Join-Path $Root "app/$Project/bin/$config"
        if (-not [IO.Directory]::Exists($parent)) { continue }
        $targets = @(Get-ChildItem -LiteralPath $parent -Directory | Where-Object {
            $_.Name -match '^net(\d+\.\d+)(?:-windows[\d.]*)?$' -and [version]$Matches[1] -ge [version]'8.0' -and
            [IO.File]::Exists((Join-Path $_.FullName "$Project.exe"))
        } | Sort-Object { [version]([regex]::Match($_.Name, '\d+\.\d+').Value) } -Descending)
        if ($targets.Count) { return $targets[0].FullName }
    }
    throw "缺少桌面程序 $Project 的构建输出"
}

function Resolve-EnginePython([string]$Root, [string]$PythonPath = $env:PLCMCGSSYNC_PYTHON) {
    $candidates = if ($PythonPath) {
        if (Test-Path -LiteralPath $PythonPath -PathType Leaf) { (Get-Item -LiteralPath $PythonPath).FullName }
        else { (Get-Command $PythonPath -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source }
    } else {
        "$Root\runtime\python\python.exe"
        "$Root\.venv\Scripts\python.exe"
        "$Root\venv\Scripts\python.exe"
        Get-Command python.exe,python3.exe,py.exe -CommandType Application -All -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty Source
    }
    foreach ($exe in ($candidates | Select-Object -Unique)) {
        if (-not [IO.File]::Exists($exe) -or $exe -match '\\Microsoft\\WindowsApps\\python3?\.exe$') { continue }
        $selector = @()
        if ([IO.Path]::GetFileName($exe) -eq 'py.exe') { $selector = @('-3') }
        try {
            $result = & $exe @selector -B -X utf8 -I -S -c 'import sys,sqlite3,base64; sys.exit(1) if sys.version_info < (3,11) else print(base64.b64encode(sys.executable.encode()).decode())' 2>$null
            if (-not $LASTEXITCODE -and $result) {
                # PowerShell 5.1 may decode stdout using a legacy console code page.
                $interpreter = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($result))
                if ([IO.File]::Exists($interpreter)) { return $interpreter }
            }
        } catch { continue }
    }
    throw "找不到支持 sqlite3 的 Python 3.11+。请检查 -PythonPath、内置解释器、.venv 或 PATH。"
}
