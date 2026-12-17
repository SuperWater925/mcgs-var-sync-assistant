using System;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using PlcMcgsSync.App;
using PlcMcgsSync.SelfTest;

namespace PlcMcgsSync.UiCheck;

internal static partial class Program
{
    private sealed class InstanceRequests(ContractTransport wire, string root) : DelegatingHandler(wire)
    {
        internal string ExpectedId { get; set; } = "instance-a";
        internal int Attempts { get; private set; }
        internal bool HoldNextHealth { get; set; }
        internal readonly TaskCompletionSource Held = new(TaskCreationOptions.RunContinuationsAsynchronously);
        internal readonly TaskCompletionSource Release = new(TaskCreationOptions.RunContinuationsAsynchronously);

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
        {
            Attempts++;
            const string instance = "X-PlcMcgsSync-Instance-Id";
            const string directory = "X-PlcMcgsSync-Code-Root";
            bool health = request.RequestUri!.AbsolutePath == "/api/health";
            if (health)
                Require(!request.Headers.Contains(instance) && !request.Headers.Contains(directory),
                    "探测与重新连接不携带先前的身份头");
            else
                Require(request.Headers.TryGetValues(instance, out var ids) && ids.SequenceEqual([ExpectedId]) &&
                    request.Headers.TryGetValues(directory, out var roots) && roots.SequenceEqual([Uri.EscapeDataString(root)]),
                    $"审核流程的 {request.Method} {request.RequestUri.PathAndQuery} 须且仅须一组实例和百分号编码的目录");

            // Consume the poll's reply before starting the edit, but deliver it after the conflict.
            var response = await base.SendAsync(request, token);
            if (health && HoldNextHealth)
            {
                HoldNextHealth = false;
                Held.SetResult();
                try { await Release.Task.WaitAsync(token); }
                catch { response.Dispose(); throw; }
            }
            return response;
        }
    }

    internal static async Task CheckInstanceAsync()
    {
        int before = _checks;
        string root = Path.TrimEndingDirectorySeparator(AppContext.BaseDirectory);
        var options = new StartupOptions(27183, EngineRoot: root);
        var wire = new ContractTransport(options.Address);
        var requests = new InstanceRequests(wire, root);
        using var http = new HttpClient(requests) { BaseAddress = options.Endpoint };
        var api = new EngineApiClient(http, options);
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        var token = deadline.Token;

        void Health(string id) => wire.Expect("GET /api/health", JsonSerializer.Serialize(new
        {
            ok = true, service = "PlcMcgsSync.Engine", version = "0.1.3", active_watchers = Array.Empty<string>(),
            code_root = root, db_path = Path.Combine(root, "mock.db"), pid = 123, instance_id = id,
            python_executable = Path.Combine(root, "runtime", "python.exe"), process_started_at = "2026-01-02T03:04:05Z"
        }));
        static bool ExplainsChange(string? text) =>
            text != null && text.Contains("本地服务实例已变更") && text.Contains("重新连接");
        static async Task Changed(Task operation, string label)
        {
            try { await operation; }
            catch (EngineIdentityException ex)
            {
                Require(ExplainsChange(Display.FriendlyError(ex.Message)), label + " · 提示实例变更及重新连接");
                return;
            }
            throw new InvalidOperationException("未拒绝旧实例操作 · " + label);
        }

        Health("instance-a");
        await api.HealthAsync(token);
        const string bindings = """{"ok":true,"bindings":[{"binding_id":"b","real_write_supported":true}]}""";
        wire.Expect("GET /api/bindings", bindings);
        var binding = (await api.GetBindingsAsync(token)).Single();
        wire.Expect("GET /api/bindings/b/runs", HistoryResponse);
        var plan = Display.Remaining((await api.GetRunsAsync("b", token)).Single())
            ?? throw new InvalidOperationException("缺少可审核的历史计划");
        var ui = new ReviewProbe();
        var view = ui.Present(plan, binding, true);
        var request = ReviewRow.Request(plan.RunId, plan.Items.Select(item => new ReviewRow(item, true, false)), false);
        var history = new ReviewHistory();

        requests.HoldNextHealth = true;
        Health("instance-a");
        var poll = api.HealthAsync(token);
        if (await Task.WhenAny(poll, requests.Held.Task) == poll) await poll;
        Require(!poll.IsCompleted && requests.Held.Task.IsCompleted, "审核提交前已有一次未返回的轮询");
        try
        {
            wire.Expect("GET /api/bindings", bindings);
            wire.Expect("GET /api/bindings/b/runs", HistoryResponse);
            wire.Expect("POST /api/bindings/b/apply",
                """{"ok":false,"error_code":"ENGINE_INSTANCE_MISMATCH","error":"conflict","actual_instance_id":"instance-b"}""",
                """{"run_id":"a","item_ids":["safe"],"rename_modes":{},"dry_run":false}""", HttpStatusCode.Conflict);
            await Changed(ReviewWorkflow.ApplyAsync(api, ui, view, plan, request, token, history), "审核提交冲突");
            Require(ExplainsChange(ui.Receipt) && ExplainsChange(history.Find(plan)),
                "审核面板与原计划的同步记录都应显示实例冲突");
        }
        finally { requests.Release.TrySetResult(); }
        await Changed(poll, "冲突前发出的成功轮询不可恢复旧授权");
        wire.AssertComplete();
        int attempts = requests.Attempts;
        await Changed(api.GetRunsAsync("b", token), "读取原计划");
        await Changed(api.SaveBindingAsync(binding with { Name = "修改中" }, token), "保存编辑中的工程");
        await Changed(api.DeleteBindingAsync("b", token), "移除工程");
        Require(requests.Attempts == attempts, "未经重新核对的操作均在 HTTP 请求前拦截");

        Health("instance-b");
        Require((await api.HealthAsync(token)).InstanceId == "instance-b", "主动重连后可使用新实例");
        requests.ExpectedId = "instance-b";
        wire.Expect("GET /api/bindings", bindings);
        Require((await api.GetBindingsAsync(token)).Single().BindingId == "b", "以新实例身份重新加载工程");
        wire.Expect("DELETE /api/bindings/b", """{"ok":false,"error_code":"ENGINE_INSTANCE_MISMATCH"}""");
        await Changed(api.DeleteBindingAsync("b", token), "HTTP 200 仍应处理实例冲突码");
        attempts = requests.Attempts;
        await Changed(api.GetEventsAsync(0, token), "重新核对前不轮询事件");
        Require(requests.Attempts == attempts, "实例冲突码使新连接失效");
        wire.AssertComplete();
        Console.WriteLine($"PASS  N13 instance binding  |  {_checks - before} checks  |  {wire.Count} mock HTTP exchanges");
    }
}
