#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateRange(1, 65535)][int]$Port = 18765,
    [Alias('Host')][ValidateSet('localhost','127.0.0.1','::1','[::1]')][string]$EngineHost = '127.0.0.1',
    [string]$PythonPath = $env:PLCMCGSSYNC_PYTHON,
    [ValidateRange(1,2147483)][int]$HealthTimeoutSeconds = 10,
    [ValidateRange(1,2147483)][int]$StartupTimeoutSeconds = 60,
    [ValidateNotNullOrEmpty()][string]$DbPath,
    [switch]$EngineOnly,
    [switch]$Minimized,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$explicitDb = $PSBoundParameters.ContainsKey('DbPath')
$root = Split-Path -Parent $PSScriptRoot
$state = Join-Path $root 'engine\state'
$prefix = Join-Path $state "engine.$Port"
$EngineHost = $EngineHost.Trim('[',']')
if ($EngineHost -eq 'localhost') { $EngineHost = '127.0.0.1' }
$address = if ($EngineHost -eq '::1') { '[::1]' } else { $EngineHost }
$healthUrl = 'http://{0}:{1}/api/health' -f $address,$Port
. "$root\packaging\Portable-Inventory.ps1"
if (-not $EngineOnly) {
    $app = Join-Path (Get-DesktopOutput $root -AllowDebug) 'PlcMcgsSync.App.exe'
}

function Get-EngineHealth {
    $request = [Net.WebRequest]::CreateHttp($healthUrl)
    $request.Proxy = $null
    $request.AllowAutoRedirect = $false
    $request.Timeout = $HealthTimeoutSeconds * 1000
    $request.ReadWriteTimeout = $request.Timeout
    $response = $null
    try {
        $response = $request.GetResponse()
        $reader = [IO.StreamReader]::new($response.GetResponseStream(), [Text.Encoding]::UTF8)
        # PS 7.5+ 默认会把 ISO 时间转成本地 DateTime，保留原文以核验 UTC 标志。
        $jsonOptions = @{}
        if ($PSVersionTable.PSVersion -ge [version]'7.5') { $jsonOptions.DateKind = 'String' }
        try { $body = $reader.ReadToEnd() | ConvertFrom-Json @jsonOptions } finally { $reader.Dispose() }
        if ($response.StatusCode -eq 200 -and $body.ok -is [bool] -and $body.ok -and
            $body.service -is [string] -and $body.service -ceq 'PlcMcgsSync.Engine') { return $body }
    } catch {
        return $null
    } finally {
        if ($response) { $response.Dispose() }
    }
}

function Assert-EnginePortFree {
    if (Test-Path -LiteralPath "$prefix.pid") {
        throw "端口 $Port 已有 PID 记录但服务未就绪。请先用 Stop-PlcMcgsSync.ps1 -Port $Port 核验。"
    }
    if ([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port -contains $Port) {
        throw "端口 $Port 已占用，未识别到健康的 PlcMcgsSync.Engine。"
    }
}

# 仅在 /api/health 已确认服务类型后查询该回环地址和端口的监听者。
function Get-EngineListener {
    try {
        $listeners = @(Get-NetTCPConnection -LocalAddress $EngineHost -LocalPort $Port -State Listen -ErrorAction Stop)
        $owners = @($listeners | Where-Object { $_.OwningProcess -gt 0 } | Select-Object -ExpandProperty OwningProcess -Unique)
        if ($owners.Count) {
            foreach ($id in $owners) { [pscustomobject]@{ ProcessId = $id; Source = 'CIM' } }
            return
        }
    } catch {
        # 精简版 Windows 可能缺少 NetTCPIP 模块或 CIM 提供程序。
    }
    try {
        # 监听行的对端是 0.0.0.0:0，不依赖系统语言下的状态名称。
        $rows = & "$env:SystemRoot\System32\netstat.exe" -ano 2>$null
        if ($LASTEXITCODE -eq 0) {
            $addressPattern = if ($EngineHost -eq '::1') { '\[::1\]' } else { '127\.0\.0\.1' }
            $pattern = '^\s*TCP\s+{0}:{1}\s+(?:0\.0\.0\.0|\[::\]):0\s+\S+\s+([1-9]\d*)\s*$' -f $addressPattern,$Port
            $owners = @(foreach ($row in $rows) {
                if ($row -match $pattern) { [int]$Matches[1] }
            })
            foreach ($id in ($owners | Select-Object -Unique)) {
                [pscustomobject]@{ ProcessId = $id; Source = 'netstat' }
            }
        }
    } catch {
        # 调用者要求唯一的监听 PID。两种系统查询都失败时不能仅凭健康响应放行。
    }
}

# 在 PowerShell 路径提供程序折叠目录段之前检查设备名、数据流及非法文件名。
function Test-EnginePathPart([string]$Part) {
    return $Part.Length -le 255 -and $Part -notmatch '[ .]$|[<>:"|?*\x00-\x1f]' -and
        $Part -notmatch '^(?:CON|NUL|PRN|AUX|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]) *(?:\.|$)'
}

# 其他进程报告的路径必须自带绝对根。不按本进程工作目录猜测，不访问回执中的共享目录。
function Get-AbsoluteEnginePath($Path, [switch]$Directory) {
    if ($Path -isnot [string] -or $Path.Length -ge 32767 -or $Path -ne $Path.Trim()) { return }
    $extended = $Path.StartsWith('\\?\')
    if ($extended -and $Path.Contains('/')) { return }
    $path = $Path.Replace('/', '\')
    if ($extended) {
        if ($path.StartsWith('\\?\UNC\', [StringComparison]::OrdinalIgnoreCase)) { $path = '\\' + $path.Substring(8) }
        else { $path = $path.Substring(4) }
    }
    if ($Directory) {
        if ($path -match '^[a-z]:\\+$') { return $path.Substring(0,3) }
        $path = $path.TrimEnd('\')
    }
    elseif ($path -match '[\\ .]$') { return }
    if ($path -match '^[a-z]:\\') { $base = $path.Substring(0,3); $protected = 0 }
    elseif ($path.StartsWith('\\')) { $base = '\\'; $protected = 2 }
    else { return }
    $segments = [Collections.Generic.List[string]]::new()
    foreach ($part in $path.Substring($base.Length).Split('\')) {
        if ($part -in '.','..') {
            if ($extended -or $segments.Count -lt $protected) { return }
            if ($part -eq '..') {
                if ($segments.Count -eq $protected) { return }
                $segments.RemoveAt($segments.Count - 1)
            }
            continue
        }
        if (-not $part -or -not (Test-EnginePathPart $part)) { return }
        $segments.Add($part)
    }
    if ($protected -and ($segments.Count -lt 2 -or $segments[1] -in 'IPC$','PIPE','MAILSLOT')) { return }
    if (-not $Directory -and $segments.Count -le $protected) { return }
    return $base + ($segments -join '\')
}

function Resolve-LauncherDb([string]$Path) {
    try {
        if ($Path -match '[\\/. ]$' -or $Path -ne $Path.Trim()) { throw '无效文件名' }
        if ($Path -match '^(?:[a-z]:[\\/]|[\\/]{2})') {
            $Path = Get-AbsoluteEnginePath $Path
            if (-not $Path) { throw '无效绝对路径' }
        } else {
            foreach ($part in ($Path -replace '^[a-z]:','') -split '[\\/]') {
                if ($part -notin '.','..' -and -not (Test-EnginePathPart $part)) { throw '无效文件名' }
            }
        }
        $provider = $drive = $null
        $full = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path, [ref]$provider, [ref]$drive)
        $full = Get-AbsoluteEnginePath $full
        if ($provider.Name -ne 'FileSystem' -or -not $full -or [IO.Directory]::Exists($full)) { throw '无效路径' }
        $parent = [IO.Path]::GetDirectoryName($full)
        while ($parent -and -not [IO.Directory]::Exists($parent)) {
            if ([IO.File]::Exists($parent)) { throw '无效路径' }
            $parent = [IO.Path]::GetDirectoryName($parent)
        }
        if (-not $parent) { throw '无效路径' }
        return $full
    } catch { throw "DbPath 必须指向有效的数据库文件，不能是目录。收到「$Path」。" }
}

function Get-HealthIdentity($Health, $ExpectedDb) {
    foreach ($field in 'code_root','db_path','pid','instance_id','python_executable','process_started_at','version') {
        if (-not $Health.PSObject.Properties[$field]) { throw "健康响应缺少 $field，无法确认引擎身份。" }
    }
    $reportedRoot = Get-AbsoluteEnginePath $Health.code_root -Directory
    if (-not $reportedRoot -or -not [StringComparer]::OrdinalIgnoreCase.Equals($reportedRoot, (Get-AbsoluteEnginePath $root -Directory))) {
        throw "引擎程序目录 code_root 无效或不匹配，服务返回「$($Health.code_root)」。"
    }
    $db = Get-AbsoluteEnginePath $Health.db_path
    if (-not $db -or $db -in $controlFiles -or (-not $db.StartsWith('\\') -and [IO.Directory]::Exists($db))) {
        throw '引擎台账 db_path 必须是有效的绝对文件路径。'
    }
    if ($ExpectedDb -and -not [StringComparer]::OrdinalIgnoreCase.Equals($db, $ExpectedDb)) {
        throw "指定的 -DbPath「$ExpectedDb」与引擎实际台账 db_path「$db」不一致。"
    }
    $exe = Get-AbsoluteEnginePath $Health.python_executable
    if (-not $exe) { throw 'python_executable 必须是解释器的绝对路径。' }
    if (($Health.pid -isnot [int] -and $Health.pid -isnot [long]) -or $Health.pid -lt 1 -or $Health.pid -gt [int]::MaxValue) {
        throw '健康响应 pid 必须是正整数。'
    }
    foreach ($field in 'instance_id','version') {
        if ($Health.$field -isnot [string] -or [string]::IsNullOrWhiteSpace($Health.$field)) {
            throw "健康响应 $field 无效。"
        }
    }
    $time = $Health.process_started_at
    $stamp = [DateTimeOffset]::MinValue
    if ($time -is [datetime] -and $time.Kind -ne [DateTimeKind]::Unspecified) {
        # PS 6 至 7.4 的 ConvertFrom-Json 没有 DateKind 开关。
        $stamp = [DateTimeOffset]$time
    } elseif ($time -isnot [string] -or $time -cnotmatch '(Z|\+00:00)$' -or
        -not [DateTimeOffset]::TryParseExact($time, [string[]]@("yyyy-MM-dd'T'HH:mm:ssK","yyyy-MM-dd'T'HH:mm:ss.FFFFFFFK"),
            [cultureinfo]::InvariantCulture, [Globalization.DateTimeStyles]::None, [ref]$stamp)) {
        throw 'process_started_at 必须是 UTC 启动时间。'
    }
    [pscustomobject]@{
        ProcessId = [int]$Health.pid
        StartTicks = $stamp.UtcDateTime.Ticks
        Python = $exe
        Db = $db
        InstanceId = $Health.instance_id
        Version = $Health.version
    }
}

# 只按 Windows argv 规则读取参数，绝不执行命令行。双引号前每对反斜杠
# 表示一个反斜杠，余下的单个反斜杠转义引号。保留 "" 形成的空参数。
function Split-EngineCommand([string]$Line) {
    $word = [Text.StringBuilder]::new()
    $quoted = $started = $false
    for ($i = 0; $i -lt $Line.Length; $i++) {
        $ch = $Line[$i]
        if (-not $quoted -and ($ch -eq ' ' -or $ch -eq [char]9)) {
            if ($started) {
                $word.ToString()
                [void]$word.Clear()
                $started = $false
            }
            continue
        }
        $started = $true
        if ($ch -eq '\') {
            $begin = $i
            while ($i -lt $Line.Length -and $Line[$i] -eq '\') { $i++ }
            $count = $i - $begin
            if ($i -eq $Line.Length -or $Line[$i] -ne '"') {
                [void]$word.Append([char]'\', $count)
                $i--
                continue
            }
            [void]$word.Append([char]'\', ($count -shr 1))
            $ch = '"'
            if ($count % 2) { [void]$word.Append($ch); continue }
        }
        if ($ch -eq '"') {
            if ($quoted -and $i + 1 -lt $Line.Length -and $Line[$i + 1] -eq '"') {
                [void]$word.Append($ch)
                $i++
            } else { $quoted = -not $quoted }
        } else { [void]$word.Append($ch) }
    }
    if ($quoted) { throw '监听进程命令行引号未闭合。' }
    if ($started) { $word.ToString() }
}

function Read-EngineOptions([string[]]$Tokens) {
    # 选项与模块按字面匹配。PowerShell 的 -ceq 也可能忽略某些 Unicode 字符。
    $pythonFlags = '-3','-B','-Xutf8'
    $i = 1
    while ($i -lt $Tokens.Count) {
        if ($pythonFlags.Contains($Tokens[$i])) { $i++; continue }
        if ($Tokens[$i].Equals('-X') -and $i + 1 -lt $Tokens.Count -and $Tokens[$i + 1].Equals('utf8')) {
            $i += 2
            continue
        }
        break
    }
    if ($i + 1 -ge $Tokens.Count -or -not $Tokens[$i].Equals('-m') -or -not $Tokens[$i + 1].Equals('engine.cli')) {
        $extra = if ($i + 1 -lt $Tokens.Count -and $Tokens[$i].Equals('-m')) { $Tokens[$i + 1] }
                 elseif ($i -lt $Tokens.Count) { $Tokens[$i] }
        throw "监听进程命令行不符合引擎启动格式，应为 -m engine.cli，无法识别「$extra」。"
    }

    # engine.cli.parser 将公共选项同时注册在根解析器与 serve 上。
    # --help 只用于判定缩写歧义，不能据此认定监听者运行了服务。
    $serveOnly = '--port','--host','--allow-real-binding'
    $known = @('--db','--db-path','--collector','--help') + $serveOnly
    $options = @{}
    $serve = $false
    for ($i += 2; $i -lt $Tokens.Count; $i++) {
        $token = $Tokens[$i]
        if ($token.Equals('serve')) {
            if ($serve) { throw '命令行重复指定 serve。' }
            $serve = $true
            continue
        }
        $parts = $token -split '=', 2
        $key = $parts[0]
        if (-not $known.Contains($key) -and $key.StartsWith('--') -and $key.Length -gt 2) {
            # argparse 接受无歧义的长选项缩写，精确的 --db 优先于 --db-path。
            $candidates = @($known | Where-Object { $_.StartsWith($key, [StringComparison]::Ordinal) })
            if ($candidates.Count -gt 1) { throw "命令行参数「$key」存在歧义。" }
            if ($candidates.Count -eq 1) { $key = $candidates[0] }
        }
        if (-not $known.Contains($key)) { throw "无法识别引擎启动参数「$key」。" }
        if ($key -ceq '--help') { throw "命令行 $key 只显示帮助，不会启动引擎。" }
        if (-not $serve -and $serveOnly.Contains($key)) { throw "命令行 $key 只能在 serve 后指定。" }
        $value = if ($parts.Count -eq 2) { $parts[1] }
                 elseif ($i + 1 -lt $Tokens.Count -and $Tokens[$i + 1] -notmatch '^-(?!\d+$).') { $Tokens[++$i] }
        if ([string]::IsNullOrWhiteSpace($value)) { throw "命令行 $key 缺少参数值。" }
        # 仅此旧参数为 append。路径、地址和端口不允许跨子命令或别名重复覆盖。
        if ($key -ceq '--allow-real-binding') { continue }
        if ($key -ceq '--db-path') { $key = '--db' }
        if ($options.ContainsKey($key)) { throw "命令行重复指定 $key。" }
        $options[$key] = $value
    }
    if (-not $serve) { throw '命令行缺少 serve 子命令。' }
    return $options
}

function Assert-EngineCommand($Identity) {
    $filter = "ProcessId = $($Identity.ProcessId)"
    try {
        $actual = Get-CimInstance -ClassName Win32_Process -Filter $filter -Property CommandLine -ErrorAction Stop
    } catch {
        try { $actual = Get-WmiObject -Class Win32_Process -Filter $filter -Property CommandLine -ErrorAction Stop }
        catch { throw '无法核对监听进程的命令行。' }
    }
    $tokens = @(Split-EngineCommand $actual.CommandLine)
    $options = Read-EngineOptions $tokens
    $exe = $tokens[0]
    $image = $Identity.Python
    if ($exe -match '^[^\\/:]+$') {
        if (-not [StringComparer]::OrdinalIgnoreCase.Equals($exe, [IO.Path]::GetFileName($image)) -and
            -not [StringComparer]::OrdinalIgnoreCase.Equals($exe, [IO.Path]::GetFileNameWithoutExtension($image))) {
            throw '命令行解释器名称与监听进程不符。'
        }
    } elseif (-not [StringComparer]::OrdinalIgnoreCase.Equals((Get-AbsoluteEnginePath $exe), $image)) {
        throw "命令行解释器「$exe」与监听进程不符。"
    }
    if ($image -match '^(.*)\\(?:runtime\\python|\.?venv\\Scripts)\\python\.exe$' -and
        -not [StringComparer]::OrdinalIgnoreCase.Equals($Matches[1], $root)) {
        throw "解释器「$image」属于其他目录。"
    }
    $commandPort = 18765
    if ($options.ContainsKey('--port')) {
        $number = $options['--port']
        if ($number -cnotmatch '^\+?[0-9]+(?:_[0-9]+)*$' -or
            -not [int]::TryParse($number.Replace('_',''), [ref]$commandPort) -or $commandPort -gt 65535) {
            throw "命令行 --port 无效「$number」。"
        }
    }
    $commandHost = if ($options.ContainsKey('--host')) { $options['--host'].Trim('[',']') } else { '127.0.0.1' }
    if ([StringComparer]::OrdinalIgnoreCase.Equals($commandHost, 'localhost')) { $commandHost = '127.0.0.1' }
    # 显式 --port 0 由系统分配端口，调用方已在实际地址和端口核实唯一监听 PID。
    if (($commandPort -ne 0 -and $commandPort -ne $Port) -or -not $commandHost.Equals($EngineHost)) {
        throw '命令行监听地址或端口不符。'
    }
    $commandDb = if ($options.ContainsKey('--db')) { Get-AbsoluteEnginePath $options['--db'] }
                 else { Join-Path $state 'registry.sqlite3' }
    if (-not [StringComparer]::OrdinalIgnoreCase.Equals($commandDb, $Identity.Db)) {
        throw "命令行台账「$($options['--db'])」与健康响应 db_path 不符。"
    }
}

function Assert-EngineDirectory($Health, $ExpectedDb, $Child) {
    $identity = Get-HealthIdentity $Health $ExpectedDb
    $listeners = @(Get-EngineListener)
    if ($listeners.Count -ne 1 -or $listeners[0].ProcessId -ne $identity.ProcessId) {
        throw '无法确认唯一的监听 PID 与健康响应 pid 一致。'
    }
    if ($Child -and ($Child.Id -ne $identity.ProcessId -or $Child.HasExited -or
        -not [StringComparer]::OrdinalIgnoreCase.Equals($python, $identity.Python))) {
        throw '监听进程与刚启动的引擎不符。'
    }
    # 保持进程句柄，核对期间 PID 复用或同端口切换实例均不可放行。
    $process = Get-Process -Id $identity.ProcessId -ErrorAction Stop
    try {
        $null = $process.Handle
        $ticks = $process.StartTime.ToUniversalTime().Ticks
        # engine.server 从 Windows FILETIME 截到微秒，不能用秒级宽限掩盖 PID 复用。
        if ($ticks - ($ticks % 10) -ne $identity.StartTicks) { throw '监听进程启动时间与 process_started_at 不符。' }
        if (-not [StringComparer]::OrdinalIgnoreCase.Equals((Get-AbsoluteEnginePath $process.Path), $identity.Python)) {
            throw '监听进程解释器路径与 python_executable 不符。'
        }
        Assert-EngineCommand $identity
        $again = Get-EngineHealth
        if (-not $again) { throw '复核时引擎不再健康。' }
        $second = Get-HealthIdentity $again $identity.Db
        if ($process.HasExited -or $second.ProcessId -ne $identity.ProcessId -or $second.StartTicks -ne $identity.StartTicks -or
            -not [StringComparer]::Ordinal.Equals($second.InstanceId, $identity.InstanceId) -or
            -not [StringComparer]::OrdinalIgnoreCase.Equals($second.Python, $identity.Python) -or
            $second.Version -cne $identity.Version) { throw '复核时实例身份（instance_id 或进程信息）发生变化。' }
        [pscustomobject]@{
            Started = [bool]$Child
            ProcessId = $identity.ProcessId
            Port = $Port
            ListenerCheck = $listeners[0].Source
            DbPath = $identity.Db
            InstanceId = $identity.InstanceId
        }
    } finally { $process.Dispose() }
}

function Start-LocalEngine {
    [void][IO.Directory]::CreateDirectory($state)
    $launch = @{
        FilePath = $python
        ArgumentList = $engineArgs
        WorkingDirectory = $root
        PassThru = $true
        WindowStyle = 'Hidden'
        RedirectStandardOutput = "$prefix.log"
        RedirectStandardError = "$prefix.err.log"
    }
    $process = Start-Process @launch
    try {
        # 保持数字 PID 可单独读取。另存进程身份，停止时独立核对实际系统命令行。
        $owner = [ordered]@{
            pid = $process.Id
            startTicks = $process.StartTime.ToUniversalTime().Ticks.ToString()
            project = $root
            python = $python
            port = $Port
            db = $DbPath
            host = $EngineHost
        }
        [IO.File]::WriteAllText("$prefix.owner.json", ($owner | ConvertTo-Json -Compress))
        [IO.File]::WriteAllText("$prefix.pid", [string]$process.Id)
        $timer = [Diagnostics.Stopwatch]::StartNew()
        do {
            if ($process.HasExited) { throw "引擎提前退出，退出码 $($process.ExitCode)。" }
            # Windows 在端口尚未监听时可能延迟重试 TCP 连接。先等 bind，再发 HTTP。
            $listening = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
            $health = if ($listening.Port -contains $Port) { Get-EngineHealth }
            if ($health) {
                $result = Assert-EngineDirectory $health $DbPath $process
                Write-Host "引擎已就绪，PID $($process.Id)，台账 $DbPath"
                return $result
            }
            Start-Sleep -Milliseconds 200
        } while ($timer.Elapsed.TotalSeconds -lt $StartupTimeoutSeconds)
        throw "等待 $healthUrl 超时。"
    } catch {
        # 这里只回收本次 Start-Process 返回的对象，绝不按进程名或端口终止。
        if (-not $process.HasExited) { $process.Kill() }
        if ($process.WaitForExit(5000)) {
            Remove-Item -LiteralPath "$prefix.pid", "$prefix.owner.json" -Force -ErrorAction SilentlyContinue
        }
        throw "$($_.Exception.Message) 日志见 $prefix.log 和 $prefix.err.log"
    } finally {
        $process.Dispose()
    }
}

if (-not $explicitDb) { $DbPath = Join-Path $state 'registry.sqlite3' }
$DbPath = Resolve-LauncherDb $DbPath
$controlFiles = @("$prefix.log", "$prefix.err.log", "$prefix.pid", "$prefix.owner.json")
if ($DbPath -in $controlFiles) {
    throw '台账路径不能与启停文件重名。'
}

# 用端口互斥锁串行化启动、复用和停止，避免并发覆盖同一个 PID。
$mutex = $null
$locked = $false
try {
    if ($DryRun) {
        # 即使预览默认端口，也不请求正在工作的服务或占用启动互斥锁。
        Write-Host "预览 GET $healthUrl"
    } else {
        $mutex = [Threading.Mutex]::new($false, "Local\PlcMcgsSync.Engine.$Port")
        try { $locked = $mutex.WaitOne(35000) } catch [Threading.AbandonedMutexException] { $locked = $true }
        if (-not $locked) { throw "端口 $Port 正在执行另一项启停操作。" }
        Write-Host "GET $healthUrl"
    }
    $health = if (-not $DryRun) { Get-EngineHealth }
    if ($health) {
        # 目录冲突必须直接中止，不能被健康探测的异常处理吞掉后转入启动分支。
        try {
            $expectedDb = if ($explicitDb) { $DbPath }
            $result = Assert-EngineDirectory $health $expectedDb
        } catch {
            throw ("端口 $Port 已有健康引擎，当前目录为「$root」。$($_.Exception.Message) 已拒绝复用，未停止任何进程。" +
                   "请先核对旧 python.exe 的路径和命令行，在旧目录运行「停止-昆仑通态变量同步助手.cmd」停止旧服务。" +
                   "自定义端口请在旧目录运行 .\scripts\Stop-PlcMcgsSync.ps1 -Port $Port，也可改用其他端口。")
        }
        # 未指定台账时，让桌面端继续核对已验证的实际台账，避免传入默认文件。
        $DbPath = $result.DbPath
        Write-Host "已复用健康引擎，PID $($result.ProcessId)，台账 $DbPath"
    } else {
        if (-not $DryRun) { Assert-EnginePortFree }
        $python = Resolve-EnginePython $root $PythonPath
        if (-not [IO.File]::Exists("$root\engine\cli.py")) { throw '缺少同步引擎入口 engine/cli.py。' }
        $engineArgs = '-B -X utf8 -m engine.cli serve --port {0} --db "{1}"' -f $Port, $DbPath
        if ($EngineHost -ne '127.0.0.1') { $engineArgs += " --host $EngineHost" }
        Write-Host "工作目录 $root"
        Write-Host ('"{0}" {1}' -f $python, $engineArgs)
        if (-not $DryRun) { $result = Start-LocalEngine }
    }
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    if ($mutex) { $mutex.Dispose() }
}

if (-not $EngineOnly) {
    $desktopArgs = "--port $Port"
    if ($Minimized) { $desktopArgs += ' --minimized' }
    $desktopArgs += ' --host {0} --db "{1}"' -f $EngineHost,$DbPath
    if ($PythonPath) { $desktopArgs += ' --python "{0}"' -f $PythonPath }
    $desktop = @{ FilePath = $app; WorkingDirectory = $root; ArgumentList = $desktopArgs }
    Write-Host ('"{0}" {1}' -f $app, $desktopArgs)
    if (-not $DryRun) { Start-Process @desktop }
}
if ($DryRun) { Write-Host 'DryRun 完成，仅验证解释器，未连接服务或启动应用。' }
else { $result }
