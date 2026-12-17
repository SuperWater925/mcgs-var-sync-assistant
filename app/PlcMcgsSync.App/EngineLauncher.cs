using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Net.Http;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace PlcMcgsSync.App;

internal sealed class ServiceStartException(string message, string detail) : InvalidOperationException(message)
{
    internal string Detail { get; } = detail;
}

internal sealed class EngineLauncher
{
    private readonly Func<CancellationToken, Task<HealthInfo>> _health;
    private readonly Func<CancellationToken, Task<string>> _start;
    private readonly TimeSpan _timeout, _interval;
    private readonly SemaphoreSlim _gate = new(1, 1);
    private readonly string? _startupName;
    private readonly EngineIdentity? _identity;
    private readonly StartupOptions _options;
    private Task<string>? _exit;

    internal EngineLauncher(string? root, StartupOptions options, Func<CancellationToken, Task<HealthInfo>> health)
        : this(health, ct => Task.Run(() => StartAndObserveAsync(root, options, ct), ct), options, root: root)
    {
        _startupName = $@"Local\PlcMcgsSync.Start.{options.Port}";
    }

    internal EngineLauncher(Func<CancellationToken, Task<HealthInfo>> health,
        Func<CancellationToken, Task<string>> start, StartupOptions options,
        TimeSpan? timeout = null, TimeSpan? interval = null, string? root = null)
    {
        _health = health;
        _start = start;
        _options = options;
        _identity = EngineIdentity.ForEndpoint(options.Endpoint, options, root);
        _timeout = timeout ?? TimeSpan.FromSeconds(60);
        _interval = interval ?? TimeSpan.FromMilliseconds(300);
    }

    internal static string ResolvePython(string engineRoot, string? pathEnv = null, string? requested = null)
    {
        var names = new[] { "python.exe", "python3.exe", "py.exe" };
        if (!string.IsNullOrWhiteSpace(requested))
        {
            requested = requested.Trim('"');
            if (requested.IndexOfAny(['\\', '/']) >= 0 || Path.IsPathRooted(requested))
            {
                var explicitPath = Path.GetFullPath(requested);
                if (File.Exists(explicitPath)) return explicitPath;
                throw new InvalidOperationException($"找不到指定的 Python 文件 {explicitPath}");
            }
            names = requested.EndsWith(".exe", StringComparison.OrdinalIgnoreCase)
                ? [requested] : [requested + ".exe", requested];
        }
        else
        {
            foreach (var subdir in new[] { @"runtime\python", @".venv\Scripts", @"venv\Scripts" })
            {
                var bundled = Path.Combine(engineRoot, subdir, "python.exe");
                if (File.Exists(bundled)) return Path.GetFullPath(bundled);
            }
        }
        foreach (var entry in (pathEnv ?? Environment.GetEnvironmentVariable("PATH") ?? "").Split(Path.PathSeparator))
        {
            var directory = entry.Trim().Trim('"');
            if (!Path.IsPathFullyQualified(directory)) continue;
            foreach (var name in names)
            try
            {
                var python = Path.GetFullPath(Path.Combine(directory, name));
                if ((requested != null || !python.Contains(@"\Microsoft\WindowsApps\",
                        StringComparison.OrdinalIgnoreCase) || name == "py.exe") && File.Exists(python)) return python;
            }
            catch (Exception ex) when (ex is ArgumentException or NotSupportedException or PathTooLongException)
            {
                // Ignore malformed PATH entries and keep looking.
            }
        }
        throw new InvalidOperationException(@"找不到 Python。请检查 --python、runtime\python\python.exe、.venv 或 PATH 中的 Python 3.11 及以上版本。");
    }

    internal static ProcessStartInfo CreateStartInfo(string engineRoot, int port, string? pathEnv = null) =>
        CreateStartInfo(engineRoot, new StartupOptions(port), pathEnv);

    internal static ProcessStartInfo CreateStartInfo(string engineRoot, StartupOptions options, string? pathEnv = null)
    {
        if (options.Db != null &&
            (EngineApiClient.NormalizeFilePath(options.Db) == null || Directory.Exists(options.Db)))
            throw new ArgumentException("请用 --db 指定有效的台账文件路径。", nameof(options));
        var start = new ProcessStartInfo(ResolvePython(engineRoot, pathEnv, options.Python))
        {
            WorkingDirectory = engineRoot, UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardError = true, StandardErrorEncoding = Encoding.UTF8
        };
        var args = start.ArgumentList;
        if (Path.GetFileName(start.FileName).Equals("py.exe", StringComparison.OrdinalIgnoreCase)) args.Add("-3");
        foreach (var arg in new[] { "-B", "-X", "utf8", "-m", "engine.cli", "serve", "--port",
                     options.Port.ToString(CultureInfo.InvariantCulture) }) args.Add(arg);
        if (options.Host != "127.0.0.1")
        {
            args.Add("--host");
            args.Add(options.Host.Trim('[', ']'));
        }
        if (options.Db != null) { args.Add("--db"); args.Add(options.Db); }
        return start;
    }

    internal static bool IsConnectionRefused(Exception error)
    {
        for (Exception? ex = error; ex != null; ex = ex.InnerException)
        {
            if (ex is OperationCanceledException or TimeoutException or HttpRequestException { StatusCode: not null })
                return false;
            if (ex is SocketException socket) return socket.SocketErrorCode == SocketError.ConnectionRefused;
        }
        return false;
    }

    internal async Task<HealthInfo> EnsureLocalServiceConnectedAsync(CancellationToken token)
    {
        // The window supplies _health. Preserve its caller's context for every
        // probe, including a queued reconnect and retries after an async failure.
        await _gate.WaitAsync(token);
        try
        {
            // Only the first window probing this port may start a service. No mutex
            // ownership or blocking OS wait is needed across await boundaries.
            using var marker = new Mutex(false, _startupName, out bool first);
            try { return EngineIdentity.Verify(await _health(token), _identity); }
            catch (Exception ex) when (IsConnectionRefused(ex)) { }

            token.ThrowIfCancellationRequested();
            if (!_options.Endpoint.IsLoopback || _options.Url != null)
                throw new ServiceStartException("无法连接指定的服务，请核对地址。", _options.Address);
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(token);
            deadline.CancelAfter(_timeout);
            // A slow child can outlive an earlier wait. Never start a second copy.
            if (_exit?.IsCompleted == true) _exit = null;
            if (first) _exit ??= _start(deadline.Token);
            try
            {
                var ready = WaitForHealthAsync(deadline.Token);
                if (_exit != null && await Task.WhenAny(_exit, ready).ConfigureAwait(false) == _exit)
                {
                    var detail = await _exit.ConfigureAwait(false);
                    throw new ServiceStartException("本地服务启动后已退出，请查看「诊断信息」。", detail);
                }
                return await ready.ConfigureAwait(false);
            }
            catch (OperationCanceledException) when (!token.IsCancellationRequested && deadline.IsCancellationRequested)
            {
                throw new TimeoutException("本地服务暂未就绪，请稍后点击「重新连接」，或查看「诊断信息」。");
            }
            finally { deadline.Cancel(); }
        }
        finally { _gate.Release(); }
    }

    private async Task<HealthInfo> WaitForHealthAsync(CancellationToken token)
    {
        while (true)
        {
            await Task.Delay(_interval, token);
            try { return EngineIdentity.Verify(await _health(token).WaitAsync(token), _identity); }
            catch (Exception ex) when (IsConnectionRefused(ex)) { }
            catch (OperationCanceledException) when (!token.IsCancellationRequested) { } // One slow probe.
        }
    }

    private static async Task<string> StartAndObserveAsync(string? root, StartupOptions options, CancellationToken token)
    {
        if (root == null)
            throw new ServiceStartException("找不到本地服务程序，请完整解压绿色包。", "未找到 engine/server.py。");
        var start = CreateStartInfo(root, options);
        token.ThrowIfCancellationRequested();
        using var process = new Process { StartInfo = start };
        try
        {
            if (!process.Start()) throw new InvalidOperationException("无法启动本地服务，请检查安装文件。");
        }
        catch (Win32Exception ex)
        {
            throw new ServiceStartException("无法启动本地服务，请查看「诊断信息」。", ex.Message);
        }

        // Keep draining even after health succeeds so a full pipe cannot block Python.
        // Closing the desktop cancels only the wait for readiness, never the service.
        var exited = process.WaitForExitAsync();
        var tail = await ReadErrorTailAsync(process.StandardError, exited).ConfigureAwait(false);
        await exited.ConfigureAwait(false);
        string result = $"本地服务退出，退出码 {process.ExitCode}";
        return tail.Length == 0 ? result : result + "\n" + tail;
    }

    internal static async Task<string> ReadErrorTailAsync(TextReader reader, Task? exited = null)
    {
        const int limit = 2048;
        var tail = new StringBuilder(limit);
        var buffer = new char[1024];
        try
        {
            while (true)
            {
                var read = reader.ReadAsync(buffer.AsMemory()).AsTask();
                // A descendant can inherit stderr. Keep the text already captured
                // instead of waiting indefinitely for the last pipe handle to close.
                if (exited != null && !read.IsCompleted &&
                    await Task.WhenAny(read, exited).ConfigureAwait(false) == exited)
                {
                    if (await Task.WhenAny(read, Task.Delay(300)).ConfigureAwait(false) != read) break;
                }
                int count = await read.ConfigureAwait(false);
                if (count == 0) break;
                int excess = tail.Length + count - limit;
                if (excess > 0) tail.Remove(0, excess);
                tail.Append(buffer, 0, count);
            }
        }
        catch (IOException ex) { if (tail.Length == 0) return ex.Message; }
        return tail.ToString().Trim();
    }
}
