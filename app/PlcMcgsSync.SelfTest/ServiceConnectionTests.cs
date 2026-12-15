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

        var online = new EngineLauncher(_ => Task.FromResult(health), Start);
        Check(await online.EnsureLocalServiceConnectedAsync(default) == health && starts == 0, "已有正常服务");
        foreach (Exception error in new Exception[]
        {
            new HttpRequestException("HTTP 500", refused, HttpStatusCode.InternalServerError),
            new TimeoutException("slow", refused),
            new OperationCanceledException("probe timeout", refused),
            new System.Text.Json.JsonException("other listener"),
            new HttpRequestException("reset", new SocketException((int)SocketError.ConnectionReset))
        })
        {
            var blocked = new EngineLauncher(_ => Fail(error), Start);
            var seen = await Reject<Exception>(blocked.EnsureLocalServiceConnectedAsync(default));
            Check(seen == error && starts == 0, "已有响应、超时或其他错误时不拉起进程");
        }

        // First health check refuses, then one slow probe and another refusal.
        // Two concurrent entry points share a single child.
        int probes = 0;
        var recovering = new EngineLauncher(_ => ++probes switch
        {
            1 or 3 => Fail(refused),
            2 => Fail(new OperationCanceledException()),
            _ => Task.FromResult(health)
        }, Start, interval: TimeSpan.FromMilliseconds(2));
        var connected = await Task.WhenAll(recovering.EnsureLocalServiceConnectedAsync(default),
            recovering.EnsureLocalServiceConnectedAsync(default));
        Check(connected[0] == health && connected[1] == health, "首次启动和重新连接均就绪");
        Check(starts == 1 && probes == 5, "连续点击只启动一个服务");

        const string failure = "退出码 1\nModuleNotFoundError: missing";
        var stopped = new EngineLauncher(_ => Fail(refused), _ => Task.FromResult(failure),
            interval: TimeSpan.FromMinutes(1), timeout: TimeSpan.FromSeconds(1));
        var early = await Reject<ServiceStartException>(stopped.EnsureLocalServiceConnectedAsync(default));
        Check(early.Detail == failure && early.Message.Contains("诊断信息"), "子进程退出直接返回原因");
        Check(await EngineLauncher.ReadErrorTailAsync(new StringReader("")) == "", "没有错误输出");
        var tail = await EngineLauncher.ReadErrorTailAsync(new StringReader(new string('a', 32000) + failure));
        Check(tail.Length <= 2048 && tail.EndsWith(failure, StringComparison.Ordinal), "长错误只保留末尾原因");

        starts = 0;
        var slow = new EngineLauncher(_ => Fail(refused), Start, timeout: TimeSpan.FromMilliseconds(50));
        for (int i = 0; i < 2; ++i)
        {
            var timeout = await Reject<TimeoutException>(slow.EnsureLocalServiceConnectedAsync(default));
            Check(timeout.Message.Contains("重新连接") && starts == 1, "超时后再次尝试复用仍在运行的进程");
        }

        using var closing = new CancellationTokenSource();
        var pending = new EngineLauncher(_ => Fail(refused), Start);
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
