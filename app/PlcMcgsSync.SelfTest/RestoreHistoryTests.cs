using System;
using System.Collections.Generic;
using System.Linq;
using System.Net.Http;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class RestoreHistoryTests
{
    // Hold the selected response after the in-memory transport has checked the request.
    private sealed class DelayedReply(ContractTransport wire, int pauseAt) : DelegatingHandler(wire)
    {
        internal readonly TaskCompletionSource Waiting = new(TaskCreationOptions.RunContinuationsAsynchronously);
        internal readonly TaskCompletionSource Release = new(TaskCreationOptions.RunContinuationsAsynchronously);
        private int _requests;

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            var response = await base.SendAsync(request, ct);
            if (++_requests != pauseAt) return response;
            Waiting.SetResult();
            try { await Release.Task.WaitAsync(ct); }
            catch { response.Dispose(); throw; }
            return response;
        }
    }

    internal static async Task<(int Checks, int Exchanges)> RunAsync()
    {
        int checks = 0, exchanges = 0;
        void Check(bool passed, string label)
        {
            if (!passed) throw new InvalidOperationException("恢复历史校验失败 · " + label);
            checks++;
        }

        var backup = new BackupInfo("copy #7", "plant-A", @"D:\Line\old\..\unit.mcs",
            @"D:\Vault\copy.mcs", "AB12", "time-1");
        const string path = @"D:\Line\unit.mcs";
        const string success = """{"ok":true,"backup_id":"copy #7","restored_path":"D:/Line/unit.mcs","sha256":"ab12"}""";
        const string failure = """{"ok":false,"error":"模拟拒绝恢复"}""";
        const string changed = """{"ok":false,"error_code":"ENGINE_INSTANCE_MISMATCH"}""";
        const string loaded = """{"ok":true,"backups":[]}""";

        async Task Observe(string label, string reply, string note, string diagnostic, bool navigate = true,
            bool force = false, Type? expectedError = null, string? reload = null, Exception? disconnect = null)
        {
            const string address = "https://restore.invalid";
            using var wire = new ContractTransport(address);
            wire.Expect("POST /api/bindings/plant-A/rollback/copy%20%237", reply,
                force ? """{"force":true,"confirm_backup_id":"copy #7"}""" : "{}");
            if (reload != null) wire.Expect("GET /api/bindings/plant-A/backups", reload);
            int requests = reload == null ? 1 : 2;
            using var delay = new DelayedReply(wire, requests);
            using var http = new HttpClient(delay) { BaseAddress = new Uri(address) };
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            var api = new EngineApiClient(http);
            var history = new RestoreHistory();
            var diagnostics = new List<string>();
            bool current = true;
            int refreshes = 0;
            string? beforeRefresh = null;
            BackupInfo? shown = null;
            var workflow = new RestoreWorkflow(api, history, diagnostics.Add, () => current);
            var pending = workflow.RunAsync(backup, force, confirmed => { shown = confirmed; return true; },
                async () =>
                {
                    refreshes++;
                    beforeRefresh = history.Find(backup);
                    if (reload != null) await api.GetBackupsAsync(backup.BindingId, deadline.Token);
                    return true;
                }, deadline.Token);

            if (await Task.WhenAny(pending, delay.Waiting.Task) == pending) await pending;
            Check(!pending.IsCompleted && shown == (backup with { SourcePath = path }), label + " · 已确认规范路径并等待回执");
            Check((history.Find(backup) != null) == (reload != null), label + " · 仅在恢复回执到达后记录");
            current = !navigate;
            if (disconnect == null) delay.Release.SetResult();
            else delay.Release.SetException(disconnect);
            string? status = null;
            Exception? error = null;
            try { status = await pending; }
            catch (Exception ex) { error = ex; }

            wire.AssertComplete();
            exchanges += wire.Count;
            Check(wire.Count == requests && refreshes == (reload == null ? 0 : 1), label + " · 请求及刷新次数");
            Check(error?.GetType() == expectedError && api.RequiresReconnect == (expectedError == typeof(EngineIdentityException)),
                label + " · 当前错误和服务身份异常必须上抛");
            Check(navigate || expectedError != null ? status == null : status?.Contains(note) == true,
                label + " · 只向当前页返回结果");
            var saved = history.Find(backup with { RestoredAt = "time-2" });
            Check(saved?.Contains(note) == true && history.Find(backup with { BindingId = "plant-B" }) == null &&
                history.Find(backup with { BackupId = "copy #8" }) == null &&
                history.Find(backup with { CreatedAt = "later" }) == null &&
                history.Find(backup with { SourceSha256 = "FF" }) == null, label + " · 结果只属于原工程原备份");
            Check(diagnostics.Count > 0 && diagnostics.All(d => d.Contains(backup.BindingId) && d.Contains(backup.BackupId)) &&
                diagnostics.Last().Contains(diagnostic), label + " · 诊断包含工程、备份及原始结果或异常");
            if (force) Check(diagnostics.First().Contains("强制恢复"), label + " · 强制恢复有明确记录");
            if (reply == success && disconnect == null)
                Check(diagnostics.First().Contains(path) && diagnostics.First().Contains("ab12") &&
                    saved!.Contains("恢复完成"), label + " · 保留已核实的路径、校验码与成功结果");
            else Check(!saved!.Contains("恢复完成"), label + " · 未核实的回执不能报告完成");
            if (reload != null) Check(beforeRefresh?.Contains("恢复完成") == true, label + " · 重建列表前已记录成功");
        }

        await Observe("强制恢复后切页", success, "恢复完成", "恢复完成", force: true);
        await Observe("服务拒绝后切页", failure, "模拟拒绝恢复", "模拟拒绝恢复");
        await Observe("恢复路径错误", success.Replace("Line", "Other"), "待核实", "路径不一致");
        await Observe("校验码错误", success.Replace("ab12", "ab13"), "待核实", "校验码不符");
        await Observe("备份编号错误", success.Replace("copy #7", "copy #8"), "备份编号", "JsonException");
        await Observe("未收到完整回执", """{"ok":true}""", "待核实", "JsonException");
        await Observe("切页后连接中断", success, "待核实", "模拟连接中断", disconnect: new HttpRequestException("模拟连接中断"));
        await Observe("切页后超时", success, "待核实", "模拟超时", disconnect: new OperationCanceledException("模拟超时"));
        await Observe("切页后服务变更", changed, "恢复未完成", "EngineIdentityException", expectedError: typeof(EngineIdentityException));
        await Observe("原页服务拒绝", failure, "模拟拒绝恢复", "模拟拒绝恢复", navigate: false, expectedError: typeof(InvalidOperationException));
        await Observe("原页无效回执", """{"ok":true}""", "待核实", "JsonException", navigate: false, expectedError: typeof(JsonException));
        await Observe("原页恢复", success, "恢复完成", "恢复完成", navigate: false, reload: loaded);
        await Observe("刷新期间切页", success, "恢复完成", "恢复完成", reload: loaded);
        await Observe("刷新失败前切页", success, "暂时无法刷新", "列表读取失败", reload: """{"ok":false,"error":"列表读取失败"}""");
        await Observe("原页刷新失败", success, "暂时无法刷新", "JsonException", navigate: false, reload: """{"ok":true}""");
        await Observe("刷新中切页且服务变更", success, "暂时无法刷新", "EngineIdentityException",
            expectedError: typeof(EngineIdentityException), reload: changed);
        await Observe("原页刷新时服务变更", success, "暂时无法刷新", "EngineIdentityException",
            navigate: false, expectedError: typeof(EngineIdentityException), reload: changed);

        using var empty = new ContractTransport();
        using var client = empty.CreateClient();
        var journal = new RestoreHistory();
        var log = new List<string>();
        bool active = true;
        var restore = new RestoreWorkflow(new EngineApiClient(client), journal, log.Add, () => active);
        Task<bool> UnexpectedRefresh() => throw new Exception("未授权恢复不应刷新列表");
        var cancelled = await restore.RunAsync(backup, false, _ => false, UnexpectedRefresh, default);
        var stale = await restore.RunAsync(backup, true, _ => { active = false; return true; }, UnexpectedRefresh, default);
        Check(cancelled == "已取消恢复。" && stale == null && empty.Count == 0 && log.Count == 0 && journal.Find(backup) == null,
            "取消或确认期间切页均不提交、不写入恢复结果");
        return (checks, exchanges);
    }
}
