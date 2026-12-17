#requires -Version 5.1
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$collectorPath = 'collectors/TiaOpennessCollector/bin/Release/net48/TiaOpennessCollector.exe'
$collector = Join-Path $root $collectorPath
$requirements = Import-PowerShellDataFile -LiteralPath (Join-Path $PSScriptRoot 'Portable-Requirements.psd1')
. "$PSScriptRoot\Portable-Inventory.ps1"
$appDir = Get-DesktopOutput $root
$appDll = $appDir.Substring($root.Length + 1).Replace('\','/') + '/PlcMcgsSync.App.dll'
$requiredEngineModules = @(Get-EngineSource $root $requirements)
$pythonCount = @($requiredEngineModules -match '\.py$').Count
$legalFiles = @('LICENSE', 'THIRD_PARTY_NOTICES.md')
$before = Get-FileHash -LiteralPath $collector
$collectorHash = $before.Hash
$appExeHash = (Get-FileHash -LiteralPath "$appDir\PlcMcgsSync.App.exe").Hash
$appHash = (Get-FileHash -LiteralPath "$appDir\PlcMcgsSync.App.dll").Hash
$licenseHash = (Get-FileHash -LiteralPath "$root\LICENSE").Hash
$parent = [IO.Path]::GetTempPath().TrimEnd('\')
$name = 'PlcMcgsSync-test-' + [Guid]::NewGuid().ToString('N')
$work = Join-Path $parent $name
$out = Join-Path $work '发行包'
$unpacked = Join-Path $work '解压 自检'
$links = Join-Path $work '快捷方式'
$report = Join-Path $work 'doctor.json'
$summary = [ordered]@{ PowerShell = $PSVersionTable.PSVersion.ToString() }

function Test-MissingModules([string]$ZipPath, $Original) {
    # 始终在独立解压副本操作。每次只少一个文件，清单的计数、字节合计也相应扣减。
    $probe = Join-Path $work '缺件检查'
    [IO.Compression.ZipFile]::ExtractToDirectory($ZipPath, $probe)
    $probeManifest = Join-Path $probe 'bundle-manifest.json'
    $verifier = Join-Path $probe 'Verify-Bundle.ps1'
    $builder = Join-Path $probe 'packaging\Build-PortableBundle.ps1'
    $rejected = Join-Path $work '应当拦截'
    $missingCount = 0
    $legalBuild = 0
    $legalManifest = 0
    $verifierCount = 0
    $emptyCount = 0
    $encoding = [Text.UTF8Encoding]::new($false)
    $index = @{}
    foreach ($entry in $Original.files) { $index[$entry.path] = $entry }

    # 逐项验证清单与实际文件的一致性，保留二进制原样。
    $manifestText = [IO.File]::ReadAllText($probeManifest)
    foreach ($suffix in 'EXE','DLL') {
        $entry = $index[[IO.Path]::ChangeExtension($appDll, $suffix.ToLowerInvariant())]
        $invalid = $manifestText.Replace($entry.sha256, ('0' * 64))
        [IO.File]::WriteAllText($probeManifest, $invalid, $encoding)
        $result = (& $verifier -Json) | ConvertFrom-Json
        if ($LASTEXITCODE -eq 0 -or $result.ok -or -not ($result.errors -match ([regex]::Escape($entry.path)))) {
            throw "未能独立拦截桌面端 $suffix 的错误摘要。"
        }
    }
    [IO.File]::WriteAllText($probeManifest, $manifestText, $encoding)
    $summary.AppHashMismatchesRejected = 2

    foreach ($module in ($requiredEngineModules + $legalFiles)) {
        $file = Join-Path $probe $module
        Remove-Item -LiteralPath $file
        [IO.File]::WriteAllText($probeManifest, $manifestText, $encoding)
        $missing = (& $verifier -Json) | ConvertFrom-Json
        if (-not $LASTEXITCODE -or $missing.ok -or -not ($missing.errors -match ([regex]::Escape($module)))) {
            throw "缺失检测结果异常 $module $LASTEXITCODE $($missing.errors)"
        }
        if ($module -notin $legalFiles) { $missingCount++ }
        $reduced = [ordered]@{
            engineModules = @($Original.engineModules | Where-Object { $_ -cne $module })
            schema = $Original.schema
            generatedUtc = $Original.generatedUtc
            fileCount = $Original.fileCount - 1
            totalBytes = $Original.totalBytes - $index[$module].bytes
            files = @($Original.files | Where-Object { $_.path -cne $module })
        }
        [IO.File]::WriteAllText($probeManifest, ($reduced | ConvertTo-Json -Depth 5 -Compress), $encoding)
        $result = (& $verifier -Json) | ConvertFrom-Json
        if ($LASTEXITCODE -eq 0 -or $result.ok -or -not ($result.errors -match ([regex]::Escape($module)))) {
            throw "文件与清单同时缺少 $module 时未拦截。"
        }
        if ($module -in $legalFiles) { $legalManifest++ } else { $verifierCount++ }
        # 文件仍在，长度、摘要和合计也同步改写，逐一证明 71 个模块均不可为空。
        if ($module -notin $legalFiles) {
            [IO.File]::WriteAllBytes($file, [byte[]]::new(0))
            $empty = $manifestText | ConvertFrom-Json
            $row = $empty.files | Where-Object { $_.path -ceq $module }
            $empty.totalBytes -= $row.bytes
            $row.bytes = 0
            $row.sha256 = (Get-FileHash -LiteralPath $file).Hash
            [IO.File]::WriteAllText($probeManifest, ($empty | ConvertTo-Json -Depth 6 -Compress), $encoding)
            $bad = (& $verifier -Strict -Json) | ConvertFrom-Json
            if ($LASTEXITCODE -ne 1 -or $bad.ok -or $bad.errors -notcontains "必要文件为空 $module") {
                throw "零字节模块未按预期拦截 $module $($bad.errors)"
            }
            $emptyCount++
        }
        [IO.File]::Copy((Join-Path $unpacked $module), $file, $true)
    }
    [IO.File]::Copy((Join-Path $unpacked 'bundle-manifest.json'), $probeManifest, $true)
    $restored = (& $verifier -Json) | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or -not $restored.ok -or $restored.verified -ne $Original.fileCount) {
        throw '逐项缺件检查后未恢复正常发行包。'
    }

    # 跨目录越界、NTFS 数据流和不区分大小写的重名均不得成为清单成员。
    foreach ($unsafe in '../escape.py','engine/../external.py','engine/alias.py:ads','engine/CLI.PY','engine/dir./x.py') {
        $bad = $manifestText | ConvertFrom-Json
        $bad.files += [pscustomobject]@{path=$unsafe;bytes=1;sha256='a'*64}
        $bad.fileCount++
        $bad.totalBytes++
        [IO.File]::WriteAllText($probeManifest, ($bad | ConvertTo-Json -Depth 6), $encoding)
        $result = (& $verifier -Json) | ConvertFrom-Json
        if (-not $LASTEXITCODE -or $result.ok) { throw "未拒绝非法清单路径 $unsafe" }
    }
    [IO.File]::WriteAllText($probeManifest,$manifestText,$encoding)
    $summary.UnsafePathsRejected = $true

    # 新模块必须先在发行范围中声明。清单和文件同时增加也不能改变受信范围。
    $extra = 'engine/新 模块/' + ('extension_' * 8) + 'next.py'
    $extraFile = Join-Path $probe $extra
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($extraFile))
    [IO.File]::WriteAllText($extraFile, '# synthetic extension', $encoding)
    $result = (& $verifier -Json) | ConvertFrom-Json
    if (-not $LASTEXITCODE -or $result.ok -or -not ($result.errors -match ([regex]::Escape($extra)))) {
        throw '已生成清单外的额外文件未被识别。'
    }
    $bad = $manifestText | ConvertFrom-Json
    $length = [IO.FileInfo]::new($extraFile).Length
    $bad.engineModules += $extra
    $bad.files += [pscustomobject]@{path=$extra;bytes=$length;sha256=(Get-FileHash -LiteralPath $extraFile).Hash}
    $bad.totalBytes += $length
    $bad.fileCount++
    [IO.File]::WriteAllText($probeManifest, ($bad | ConvertTo-Json -Depth 6), $encoding)
    $result = (& $verifier -Json) | ConvertFrom-Json
    if (-not $LASTEXITCODE -or $result.ok -or -not ($result.errors -match ([regex]::Escape($extra)))) {
        throw '未能拦截随清单加入的额外引擎源码。'
    }
    [IO.File]::Copy("$PSScriptRoot\Build-PortableBundle.ps1", $builder)
    [IO.File]::Copy("$PSScriptRoot\Verify-Bundle.ps1", "$probe\packaging\Verify-Bundle.ps1")
    [void][IO.Directory]::CreateDirectory("$probe\packaging\launchers")
    foreach ($entry in $requirements.Launchers) {
        [IO.File]::Copy("$probe\$entry", "$probe\packaging\launchers\$entry")
    }
    [IO.File]::WriteAllText($probeManifest, $manifestText, $encoding)
    $blocked = $false
    try { $null = & $builder -OutDir $rejected }
    catch { $blocked = $_.Exception.Message.Replace('\','/').Contains($extra) }
    if (-not $blocked -or (Test-Path -LiteralPath $rejected)) { throw '未声明的引擎模块进入构建。' }
    Remove-Item -LiteralPath $extraFile
    $summary.UndeclaredModuleRejected = $true
    $extraConfig = 'engine/extra-settings.ini'
    $configFile = Join-Path $probe $extraConfig
    [IO.File]::WriteAllText($configFile, '[sample]', $encoding)
    $blocked = $false
    try { $null = & $builder -OutDir $rejected }
    catch { $blocked = $_.Exception.Message.Replace('\','/').Contains($extraConfig) }
    if (-not $blocked -or (Test-Path -LiteralPath $rejected)) { throw '未声明的引擎配置进入构建。' }
    Remove-Item -LiteralPath $configFile
    $summary.UndeclaredConfigRejected = $true
    $init = 'engine/__init__.py'
    [IO.File]::WriteAllBytes((Join-Path $probe $init), [byte[]]::new(0))
    $blocked = $false
    try { $null = & $builder -OutDir $rejected }
    catch { $blocked = $_.Exception.Message.Contains("引擎源码为空 $init") }
    if (-not $blocked -or (Test-Path -LiteralPath $rejected)) { throw '零字节引擎入口仍能构建。' }
    [IO.File]::Copy((Join-Path $unpacked $init), (Join-Path $probe $init), $true)
    $summary.EmptyInitializerBuildRejected = $true
    foreach ($module in ($requirements.EngineEntryPoints + $legalFiles)) {
        $path = Join-Path $probe $module
        Remove-Item -LiteralPath $path
        $blocked = $false
        try { $null = & $builder -OutDir $rejected -Zip }
        catch { $blocked = $_.Exception.Message.Contains($module) }
        if (-not $blocked -or (Test-Path -LiteralPath $rejected) -or (Test-Path -LiteralPath "$rejected.zip")) {
            throw "缺少必要文件仍能构建 $module"
        }
        if ($module -in $legalFiles) { $legalBuild++ }
        [IO.File]::Copy((Join-Path $unpacked $module), $path)
    }
    $summary.LegalFiles = $legalFiles.Count
    $summary.MissingLegalFilesRejected = $legalBuild
    $summary.LegalManifestOmissionsRejected = $legalManifest
    $summary.EmptyModulesRejected = $emptyCount
    $summary.MissingModulesRejected = $missingCount
    $summary.ManifestOmissionsRejected = $verifierCount
}

function Test-ReleaseFiles($Manifest) {
    foreach ($suffix in 'exe','dll','runtimeconfig.json','deps.json') {
        $path = [IO.Path]::ChangeExtension($appDll,$suffix).Replace('\','/')
        $original = (Get-FileHash -LiteralPath (Join-Path $root $path)).Hash
        $entry = @($Manifest.files | Where-Object { $_.path -eq $path })
        if ($entry.Count -ne 1 -or $entry[0].sha256 -ne $original -or
            (Get-FileHash -LiteralPath (Join-Path $unpacked $path)).Hash -ne $original) {
            throw "桌面端文件与构建输入不一致 $path"
        }
    }
}

function Test-LinkTarget([string]$LinkPath, [switch]$Tray) {
    if (-not [IO.File]::Exists($LinkPath)) { throw "未创建 $LinkPath" }
    $shell = New-Object -ComObject WScript.Shell
    try {
        $link = $shell.CreateShortcut($LinkPath)
        try {
            $target = Join-Path $unpacked 'scripts\Start-PlcMcgsSync.ps1'
            $suffix = '-File "{0}"' -f $target
            if ($Tray) { $suffix += ' -Minimized' }
            if ($link.Arguments -notmatch '-ExecutionPolicy Bypass' -or [IO.Path]::GetFileName($link.TargetPath) -ne 'powershell.exe' -or
                $link.WorkingDirectory -ne $unpacked -or -not $link.Arguments.EndsWith($suffix) -or
                ($link.Arguments -match '(?:^|\s)-Minimized(?:\s|$)') -ne $Tray.IsPresent) {
                throw "快捷方式指向错误 $LinkPath"
            }
        } finally { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($link) }
    } finally { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shell) }
}

function Set-TestStartupArguments([string]$Arguments) {
    # 仅编辑本轮临时目录中已经回读过的 Startup 测试链接。
    $path = Join-Path $work '快捷方式\PlcMcgsSync-Tray.lnk'
    if (-not [IO.File]::Exists($path)) { throw '缺少隔离登录链接。' }
    $shell = New-Object -ComObject WScript.Shell
    try {
        $link = $shell.CreateShortcut($path)
        try {
            $link.Arguments = $Arguments
            $link.Save()
        } finally { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($link) }
    } finally { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shell) }
}

$savedBridge = $env:MCGS_ENGINEERING_ROOT
$null = New-Item -Path $work -ItemType Directory
try {
    # 快速验收仅构建轻量包，完整绿色版由 Test-StandaloneBundle.ps1 验收。
    $env:MCGS_ENGINEERING_ROOT = Join-Path $root 'bridges\mcgs-engineering'
    $bridgeLicense = Join-Path $env:MCGS_ENGINEERING_ROOT 'LICENSE'
    if ((Get-FileHash -LiteralPath $bridgeLicense).Hash -ne $licenseHash) {
        throw '桥接源码的 GNU AGPL-3.0 许可证不匹配。'
    }
    $source = (& "$PSScriptRoot\Doctor.ps1" -PackageOnly -Json -ReportOut $report) | ConvertFrom-Json
    $disk = [IO.File]::ReadAllText($report) | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or -not $source.ok -or $disk.root -ne $root -or
        $disk.checks.Count -ne $source.checks.Count -or $disk.summary.FAIL -ne 0) {
        throw '源码目录体检未通过或 JSON 报告回读不一致。请单独运行 Doctor.ps1 查看。'
    }
    $summary.SourceDoctor = $source.summary

    $built = & "$PSScriptRoot\Build-PortableBundle.ps1" -OutDir $out -Zip
    $direct = (& "$out\Verify-Bundle.ps1" -Json) | ConvertFrom-Json
    if (-not $direct.ok -or $direct.collectorSha256 -ne $collectorHash -or $direct.verified -ne $built.fileCount -or
        $built.pythonSources -ne $pythonCount -or $direct.verifiedPython -ne $pythonCount) { throw '输出目录校验未通过。' }
    # 防止把用户新增文件当作打包残余清除。
    $sentinel = Join-Path $out '保留文件.txt'
    [IO.File]::WriteAllText($sentinel, 'keep')
    $blocked = $false
    try { $null = & "$PSScriptRoot\Build-PortableBundle.ps1" -OutDir $out -Zip -Force }
    catch { $blocked = $_.Exception.Message.Contains([IO.Path]::GetFileName($sentinel)) }
    if (-not $blocked -or [IO.File]::ReadAllText($sentinel) -ne 'keep') { throw '旧包中的用户文件未获保护。' }
    Remove-Item -LiteralPath $sentinel
    $summary.ExtraFileProtected = $true
    # 只有本次生成的、已核验的临时包可以被覆盖。
    $built = & "$PSScriptRoot\Build-PortableBundle.ps1" -OutDir $out -Zip -Force
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($built.zip, $unpacked)
    $checked = (& "$unpacked\Verify-Bundle.ps1" -Json) | ConvertFrom-Json
    $manifestFile = Join-Path $unpacked 'bundle-manifest.json'
    $manifest = [IO.File]::ReadAllText($manifestFile) | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or -not $checked.ok -or $checked.verified -ne $built.fileCount -or
        $checked.collectorSha256 -cne $collectorHash -or $checked.verifiedPython -ne $pythonCount -or
        (Get-FileHash -LiteralPath $manifestFile).Hash -ne $built.manifestSha256 -or
        ($manifest.files.path -match '(^|/)(__pycache__|state|\.smoke|\.tmp|\.snapshots|\.venv|logs|.*\.state)/|\.pyc$|\.pdb$|\.sqlite3|/Siemens\..*\.dll$')) {
        throw '解压校验、清单校验或排除规则检查失败。'
    }
    if ($built.collectorSha256 -ne $collectorHash -or $collectorPath -cnotin $manifest.files.path -or
        (Get-FileHash -LiteralPath (Join-Path $unpacked $collectorPath) -Algorithm SHA256).Hash -ne $collectorHash) {
        throw '解压后的采集器缺失或与构建输入 SHA-256 不符。'
    }
    $modules = @($built.requiredEngineModules | Sort-Object -Unique)
    if ($modules.Count -ne $requiredEngineModules.Count -or
        @($requiredEngineModules | Where-Object { $_ -cnotin $modules }).Count) {
        throw '必需模块检查清单不完整。'
    }
    $engineSources = @($manifest.files.path -match '^engine/')
    $undeclared = @($engineSources | Where-Object { $_ -cnotin $modules })
    if ($undeclared.Count) { throw "发现未列入必需清单的引擎文件 $($undeclared -join '，')" }
    foreach ($module in $modules) {
        if ($module -cnotin $manifest.files.path -or -not [IO.File]::Exists((Join-Path $unpacked $module))) {
            throw "解压后的发行包缺少引擎模块 $module"
        }
    }
    if ($built.licenseSha256 -cne $licenseHash) { throw '未匹配源许可摘要。' }
    foreach ($legal in $legalFiles) {
        if ($legal -cnotin $manifest.files.path -or
            (Get-FileHash -LiteralPath (Join-Path $unpacked $legal)).Hash -cne
            (Get-FileHash -LiteralPath (Join-Path $root $legal)).Hash) {
            throw "解压后许可或第三方说明与源码不符 $legal"
        }
    }
    $summary.LicenseSha256 = $built.licenseSha256
    $summary.ThirdPartyNoticesVerified = $true
    Test-ReleaseFiles $manifest
    if ($built.appExeSha256 -ne $appExeHash -or $built.appSha256 -ne $appHash) { throw '桌面构件摘要不匹配。' }
    if ($built.standalone -or $checked.standalone -or $manifest.standalone) { throw '快速验收应使用轻量包。' }
    $launchTargets = @{
        '启动-昆仑通态变量同步助手.cmd' = 'scripts\Start-PlcMcgsSync.ps1'
        '停止-昆仑通态变量同步助手.cmd' = 'scripts\Stop-PlcMcgsSync.ps1'
        '环境体检-Doctor.cmd' = 'packaging\Doctor.ps1'
        '安装桌面快捷方式.cmd' = 'packaging\Install-Shortcuts.ps1'
    }
    foreach ($launcherName in $launchTargets.Keys) {
        $cmd = Join-Path $unpacked $launcherName
        $content = [IO.File]::ReadAllText($cmd)
        if ($launcherName -cnotin $manifest.files.path -or -not $content.Contains(('"%~dp0' + $launchTargets[$launcherName] + '"')) -or
            ($launcherName -eq '环境体检-Doctor.cmd' -and $content -notmatch '(?m)^pause\s*$') -or
            ($launcherName -eq '安装桌面快捷方式.cmd' -and $content -notmatch '-DesktopShortcut') -or
            (Get-FileHash -LiteralPath $cmd).Hash -ne (Get-FileHash -LiteralPath "$PSScriptRoot\launchers\$launcherName").Hash) {
            throw "一键入口验证失败 $launcherName"
        }
    }
    $summary.LaunchersVerified = $true
    Test-MissingModules $built.zip $manifest
    $summary.AppExeSha256 = $built.appExeSha256
    $summary.AppSha256 = $built.appSha256
    $summary.StandardReleaseVerified = $true
    $summary.RequiredEngineModules = $modules.Count
    $summary.EngineSources = $engineSources.Count
    $summary.PythonSources = $checked.verifiedPython
    $summary.Verified = $checked.verified
    $summary.MaxRelativeLength = $checked.maxRelativeLength
    if ($built.maxRelativeLength -ne $checked.maxRelativeLength) {
        throw '构建与解压校验报告的路径长度不一致。'
    }
    $summary.ZipBytes = $built.zipBytes
    $summary.ZipSha256 = $built.zipSha256

    # 临时解压副本中同长度改单字节，排除只比较长度的假阳性。
    $readme = Join-Path $unpacked 'README.md'
    $data = [IO.File]::ReadAllBytes($readme)
    $data[0] = $data[0] -bxor 1
    [IO.File]::WriteAllBytes($readme, $data)
    $invalid = (& "$unpacked\Verify-Bundle.ps1" -Json) | ConvertFrom-Json
    if ($LASTEXITCODE -eq 0 -or $invalid.ok -or -not ($invalid.errors -match 'SHA-256.*README.md')) {
        throw '未识别同长度篡改。'
    }
    $data[0] = $data[0] -bxor 1
    [IO.File]::WriteAllBytes($readme, $data)
    $summary.TamperRejected = $true

    Push-Location -LiteralPath $unpacked
    try {
        # 仅预览非默认端口。额外检查输出中的健康地址、后台参数和桌面端参数。
        $port = 18766
        $custom = (& '.\scripts\Start-PlcMcgsSync.ps1' -DryRun -Port $port -Minimized 6>&1) -join [Environment]::NewLine
        Write-Host $custom
        if (-not $custom.Contains("http://127.0.0.1:$port/api/health") -or
            -not $custom.Contains("-B -X utf8 -m engine.cli serve --port $port --db ") -or
            -not $custom.Contains(('PlcMcgsSync.App.exe" --port {0} --minimized' -f $port))) {
            throw "自定义端口 $port 在健康检查、引擎与桌面端之间不一致。"
        }
        $summary.PreviewPort = $port
        $engineOnly = (& '.\scripts\Start-PlcMcgsSync.ps1' -DryRun -Port $port -EngineOnly 6>&1) -join [Environment]::NewLine
        if (-not $engineOnly.Contains("http://127.0.0.1:$port/api/health") -or
            -not $engineOnly.Contains("-B -X utf8 -m engine.cli serve --port $port --db ") -or
            $engineOnly -match 'PlcMcgsSync\.App\.exe|--minimized') {
            throw '仅引擎预览缺少后台命令或意外包含桌面端。'
        }
        $summary.Utf8Preview = $true
        $summary.EngineOnlyDryRun = $true
        $v6 = (& '.\scripts\Start-PlcMcgsSync.ps1' -Host '::1' -DryRun -Port $port -EngineOnly 6>&1) -join ' '
        if (-not $v6.Contains("http://[::1]:$port/api/health") -or -not $v6.Contains('--host ::1')) {
            throw 'IPv6 回环地址未正确传递。'
        }
        if (Test-Path -LiteralPath '.\engine\state') { throw '预览产生运行数据。' }
        $summary.StartDryRun = $true
        $portable = (& '.\packaging\Doctor.ps1' -PackageOnly -Json) | ConvertFrom-Json
        if ($LASTEXITCODE -ne 0 -or -not $portable.ok -or $portable.root -ne $unpacked) {
            throw '解压副本体检未通过。'
        }
        $summary.PortableDoctor = $portable.summary
        $installer = Join-Path $unpacked 'packaging\Install-Shortcuts.ps1'
        $plan = (& $installer -DesktopShortcut -AutoStartTray -TargetDir $links -DryRun) | ConvertFrom-Json
        if ((Test-Path -LiteralPath $links) -or $plan.actions.Count -ne 2 -or $plan.changedCount -ne 0) {
            throw '快捷方式预览不符合预期。'
        }
        foreach ($action in $plan.actions) {
            if ([IO.Path]::GetDirectoryName($action.path) -ne $links) { throw '预览路径未限定在隔离目录。' }
            if ($action.arguments.EndsWith(' -Minimized') -ne ($action.kind -eq 'Startup')) {
                throw '仅登录启动链接应附带 -Minimized。'
            }
        }
        $created = (& $installer -DesktopShortcut -TargetDir $links) | ConvertFrom-Json
        if ($created.changedCount -ne 1) { throw '桌面链接创建结果不符。' }
        Test-LinkTarget (Join-Path $links 'PlcMcgsSync.lnk')
        # 源码目录不能卸载指向另一份安装的链接。
        $foreign = (& "$PSScriptRoot\Install-Shortcuts.ps1" -Uninstall -TargetDir $links -DryRun) | ConvertFrom-Json
        if ($foreign.conflictCount -ne 1 -or $foreign.changedCount -ne 0) { throw '未识别不同安装目录的同名链接。' }
        $summary.ForeignLinkProtected = $true
        $again = (& $installer -AutoStartTray -DesktopShortcut -TargetDir $links) | ConvertFrom-Json
        if ($again.changedCount -ne 1 -or 'Keep' -notin $again.actions.action) { throw '重复安装处理异常。' }
        $trayLink = Join-Path $links 'PlcMcgsSync-Tray.lnk'
        Test-LinkTarget $trayLink -Tray
        $summary.TrayMinimized = $true

        # 只允许升级同目录、参数完全匹配的旧链接，其他修改应判为冲突。
        $legacyArgs = $created.actions[0].arguments
        Set-TestStartupArguments "$legacyArgs -EngineOnly"
        $modified = (& $installer -AutoStartTray -TargetDir $links -DryRun) | ConvertFrom-Json
        if ($modified.conflictCount -ne 1) { throw '未保护参数被修改的链接。' }
        Set-TestStartupArguments $legacyArgs
        $legacyRemove = (& $installer -Uninstall -AutoStartTray -TargetDir $links -DryRun) | ConvertFrom-Json
        if ($legacyRemove.actions[0].action -ne 'Remove') { throw '未识别旧版登录链接。' }
        $updated = (& $installer -AutoStartTray -TargetDir $links) | ConvertFrom-Json
        if ($updated.changedCount -ne 1 -or $updated.actions[0].action -ne 'Update') {
            throw '旧版登录链接升级异常。'
        }
        Test-LinkTarget $trayLink -Tray
        $summary.LegacyTrayUpgraded = $true
        $removed = (& $installer -Uninstall -TargetDir $links) | ConvertFrom-Json
        if ($removed.changedCount -ne 2 -or (Get-ChildItem -Force -LiteralPath $links)) {
            throw '未清理全部隔离快捷方式。'
        }
        $summary.ShortcutsPlanned = $plan.actions.Count
        $summary.ShortcutsReadBackAndRemoved = $removed.changedCount
        [void][IO.Directory]::CreateDirectory("$unpacked\engine\state")
        [IO.File]::WriteAllText("$unpacked\engine\state\registry.sqlite3",'synthetic')
        [IO.File]::WriteAllText("$unpacked\engine.log",'synthetic')
        $normal = (& '.\Verify-Bundle.ps1' -Json) | ConvertFrom-Json
        if (-not $normal.ok -or $normal.ignoredRuntimeEntries -lt 1) { throw '未正确忽略运行数据。' }
        $strict = (& '.\Verify-Bundle.ps1' -Strict -Json) | ConvertFrom-Json
        if ($strict.ok -or -not $LASTEXITCODE) { throw '覆盖前未保护运行数据。' }
        $summary.RuntimeProtected = $true
        & '.\Verify-Bundle.ps1'
        if ($LASTEXITCODE -ne 0) { throw '自检后包内文件不一致。' }
    } finally { Pop-Location }
} finally {
    $env:MCGS_ENGINEERING_ROOT = $savedBridge
    $scratch = Get-Item -LiteralPath $work -Force
    if ($scratch.Parent.FullName.TrimEnd('\') -ne $parent -or $scratch.Name -ne $name -or
        $name -notmatch '^PlcMcgsSync-test-[a-f0-9]{32}$' -or
        (Test-RedirectedEntry $scratch)) { throw "拒绝清理异常路径 $work" }
    Remove-Item -LiteralPath $scratch.FullName -Recurse -Force
    if (Test-Path -LiteralPath $work) { throw "临时目录未清理 $work" }
    if ((Get-FileHash -LiteralPath $collector).Hash -ne $before.Hash) { throw '源采集器哈希发生变化。' }
    $appExe = [IO.Path]::ChangeExtension((Join-Path $root $appDll), '.exe')
    if ((Get-FileHash -LiteralPath $appExe).Hash -ne $appExeHash) {
        throw '源桌面 EXE 哈希发生变化。'
    }
    if ((Get-FileHash -LiteralPath (Join-Path $root $appDll)).Hash -ne $appHash) {
        throw '源桌面 DLL 与构建输入哈希不符。'
    }
}
$summary.CollectorSha256 = $before.Hash
$summary.Cleaned = $true
$summary | ConvertTo-Json -Depth 5
exit 0
