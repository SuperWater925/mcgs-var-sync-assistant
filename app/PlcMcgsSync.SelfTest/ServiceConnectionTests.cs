using System;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Threading;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class ServiceConnectionTests
{
    public static async Task<int> RunAsync()
    {
        int checks = 0, starts = 0;
        var health = new HealthInfo("PlcMcgsSync.Engine", "test", []);
        var running = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        var refused = new HttpRequestException("refused", new IOException("nested",
            new SocketException((int)SocketError.ConnectionRefused)));
        void Check(bool pass, string label)
        {
            if (!pass) throw new InvalidOperationException("本地服务连接检查失败 · " + label);
            checks++;
        }

        Task<string> Start(CancellationToken _) { starts++; return running.Task; }
        static Task<HealthInfo> Fail(Exception error) => Task.FromException<HealthInfo>(error);
        static async Task<T> Reject<T>(Task<HealthInfo> task) where T : Exception
        {
            try { await task; }
            catch (T ex) { return ex; }
            throw new InvalidOperationException("应中止连接并说明原因");
        }

        var custom = StartupOptions.Parse(["--url", "https://service.invalid"], _ => null);
        var online = new EngineLauncher(_ => Task.FromResult(health), Start, custom);
        Check(await online.EnsureLocalServiceConnectedAsync(default) == health && starts == 0, "远程兼容旧版服务");
        foreach (var configured in new[] { custom, StartupOptions.Parse(["--url", "http://localhost:28341"], _ => null) })
        {
            var offline = new EngineLauncher(_ => Fail(refused), Start, configured);
            await Reject<ServiceStartException>(offline.EnsureLocalServiceConnectedAsync(default));
            Check(starts == 0, "远程或显式地址拒绝连接不拉起服务");
        }

        // Inject raw health records so the launcher cannot rely on HTTP client validation.
        string root = Path.TrimEndingDirectorySeparator(AppContext.BaseDirectory);
        string db = Path.Combine(root, "state", "local.sqlite3");
        var local = new StartupOptions(28341, Db: db, EngineRoot: root);
        var current = new HealthInfo("PlcMcgsSync.Engine", "0.1.3", [])
        {
            CodeRoot = root, DbPath = db, Pid = 1234, InstanceId = "first",
            PythonExecutable = Path.Combine(root, "runtime", "python", "python.exe"),
            ProcessStartedAt = "2026-01-02T03:04:05Z"
        };
        var other = current with
        {
            CodeRoot = Path.GetFullPath(Path.Combine(root, "..")),
            InstanceId = "second", ProcessStartedAt = "2026-01-02T03:05:00Z"
        };
        var wrongDb = current with { DbPath = Path.Combine(root, "other", "local.sqlite3") };
        Check(EngineIdentity.SameInstance(current, current with
        {
            PythonExecutable = current.PythonExecutable!.ToUpperInvariant(), DbPath = db.ToUpperInvariant()
        }), "仅路径大小写变化不切换实例");
        var response = current;
        var reconnect = new EngineLauncher(_ => Task.FromResult(response), Start, options: local);
        Check(await reconnect.EnsureLocalServiceConnectedAsync(default) == current && starts == 0,
            "同根、同台账的本地服务直接复用");
        foreach (var (invalid, field) in new[] { (other, "code_root"), (health, "code_root"), (wrongDb, "db_path") })
        {
            response = invalid;
            var error = await Reject<EngineIdentityException>(reconnect.EnsureLocalServiceConnectedAsync(default));
            Check(starts == 0 && error.Message.Contains(field) && error.Message.Contains("端口"),
                "重连逐次核对目录和台账，即使进程号相同也不复用或拉起服务 · " + field);
        }

        // Another service may win the port between connection refusal and the readiness probe.
        foreach (var invalid in new[] { other, health, wrongDb })
        {
            int attempts = 0;
            var race = new EngineLauncher(_ => ++attempts switch
            {
                1 => Fail(refused),
                2 => Task.FromResult(invalid),
                _ => Task.FromResult(current)
            }, Start, timeout: TimeSpan.FromSeconds(2), interval: TimeSpan.FromMilliseconds(2), options: local);
            await Reject<EngineIdentityException>(race.EnsureLocalServiceConnectedAsync(default));
            Check(attempts == 2 && starts == 1 && !running.Task.IsCompleted,
                "启动等待遇到身份异常立即中止，不继续探测或停止进程");
            Check(await race.EnsureLocalServiceConnectedAsync(default) == current && attempts == 3 && starts == 1,
                "重新连接可接受正确服务且不重复启动");
            starts = 0;
        }

        foreach (Exception error in new Exception[]
        {
            new HttpRequestException("HTTP 500", refused, HttpStatusCode.InternalServerError),
            new TimeoutException("slow", refused),
            new OperationCanceledException("probe timeout", refused),
            new System.Text.Json.JsonException("other listener"),
            new HttpRequestException("reset", new SocketException((int)SocketError.ConnectionReset))
        })
        {
            var blocked = new EngineLauncher(_ => Fail(error), Start, local);
            var seen = await Reject<Exception>(blocked.EnsureLocalServiceConnectedAsync(default));
            Check(seen == error && starts == 0, "已有响应、超时或其他错误时不拉起进程");
        }

        // N23: yield even on the first refusal so a second caller queues behind
        // the gate. A window callback must stay on its owner thread throughout.
        EngineLauncherTests.RunOnSingleThread(async () =>
        {
            int owner = Environment.CurrentManagedThreadId, attempts = 0;
            var context = SynchronizationContext.Current;
            async Task<HealthInfo> Probe(CancellationToken token)
            {
                await Task.Yield();
                token.ThrowIfCancellationRequested();
                Check(Environment.CurrentManagedThreadId == owner && SynchronizationContext.Current == context,
                    "首次探测、延迟重试和排队重连均回到调用线程");
                return ++attempts switch
                {
                    1 or 2 or 3 => throw refused,
                    4 => throw new TaskCanceledException("单次探测超时"),
                    _ => current
                };
            }

            var launcher = new EngineLauncher(Probe, Start, local,
                timeout: TimeSpan.FromSeconds(5), interval: TimeSpan.FromMilliseconds(2));
            var first = launcher.EnsureLocalServiceConnectedAsync(default);
            var queued = launcher.EnsureLocalServiceConnectedAsync(default);
            var results = await Task.WhenAll(first, queued);
            Check(results[0] == current && results[1] == current && attempts == 6,
                "连续三次拒绝和一次探测超时后恢复，排队重连重新核对服务");
            Check(starts == 1 && !running.Task.IsCompleted, "冷启动重试仅拉起一个服务且不停止它");
        });
        starts = 0;

        // First health check refuses, then one slow probe and another refusal.
        // Two concurrent entry points share a single child.
        int probes = 0;
        var recovering = new EngineLauncher(_ => ++probes switch
        {
            1 or 3 => Fail(refused),
            2 => Fail(new OperationCanceledException()),
            _ => Task.FromResult(current)
        }, Start, local, interval: TimeSpan.FromMilliseconds(2));
        var connected = await Task.WhenAll(recovering.EnsureLocalServiceConnectedAsync(default),
            recovering.EnsureLocalServiceConnectedAsync(default));
        Check(connected[0] == current && connected[1] == current, "首次启动和重新连接均就绪");
        Check(starts == 1 && probes == 5, "连续点击只启动一个服务");

        const string failure = "退出码 1\nModuleNotFoundError: missing";
        var stopped = new EngineLauncher(_ => Fail(refused), _ => Task.FromResult(failure), local,
            interval: TimeSpan.FromMinutes(1), timeout: TimeSpan.FromSeconds(1));
        var early = await Reject<ServiceStartException>(stopped.EnsureLocalServiceConnectedAsync(default));
        Check(early.Detail == failure && early.Message.Contains("诊断信息"), "子进程退出直接返回原因");
        Check(await EngineLauncher.ReadErrorTailAsync(new StringReader("")) == "", "没有错误输出");
        var tail = await EngineLauncher.ReadErrorTailAsync(new StringReader(new string('a', 32000) + failure));
        Check(tail.Length <= 2048 && tail.EndsWith(failure, StringComparison.Ordinal), "长错误只保留末尾原因");

        starts = 0;
        var slow = new EngineLauncher(_ => Fail(refused), Start, local, timeout: TimeSpan.FromMilliseconds(50));
        for (int i = 0; i < 2; ++i)
        {
            var timeout = await Reject<TimeoutException>(slow.EnsureLocalServiceConnectedAsync(default));
            Check(timeout.Message.Contains("重新连接") && starts == 1, "超时后再次尝试复用仍在运行的进程");
        }

        using var closing = new CancellationTokenSource();
        var pending = new EngineLauncher(_ => Fail(refused), Start, local);
        var wait = pending.EnsureLocalServiceConnectedAsync(closing.Token);
        closing.Cancel();
        await Reject<OperationCanceledException>(wait.WaitAsync(TimeSpan.FromSeconds(1)));
        Check(!running.Task.IsCompleted && starts == 2, "退出仅取消等待，不停止本地服务");
        await Reject<OperationCanceledException>(pending.EnsureLocalServiceConnectedAsync(closing.Token));
        Check(starts == 2, "关闭后不再启动服务");
        running.SetResult("结束");
        return checks;
    }
}
