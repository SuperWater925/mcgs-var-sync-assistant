using System;
using System.Collections.Generic;
using System.Linq;
using System.Net.Http;
using System.Threading;
using System.Threading.Tasks;
using PlcMcgsSync.App;
using PlcMcgsSync.SelfTest;

namespace PlcMcgsSync.UiCheck;

internal static partial class Program
{
    private sealed class RestoreReply(ContractTransport wire, Action beforeReturn) : DelegatingHandler(wire)
    {
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            var response = await base.SendAsync(request, ct);
            if (request.Method == HttpMethod.Post)
            {
                await Task.Yield();
                beforeReturn();
            }
            return response;
        }
    }

    internal static async Task CheckRestoreHistoryAsync()
    {
        int previous = _checks;
        var main = Markup("MainWindow");
        var grid = Named(main, "Backups");
        var operations = Source("MainWindow.Operations.cs");
        Require(operations.Contains("new RestoreWorkflow(_api, _restoreHistory, RecordDiagnostic") &&
            operations.Contains("new SnapshotRow(b, _restoreHistory.Find(b))"), "恢复及备份列表接入同一份会话历史");
        var note = Columns(grid).Single(c => (string?)c.Attribute("Binding") == "{Binding RestoreNote}");
        Require((string?)note.Attribute("Visibility") is null or "Visible", "恢复结果列可见");
        CheckButton(main, "Restore", "恢复到此备份", "Rollback");
        const string success = """{"ok":true,"backup_id":"copy-1","restored_path":"C:/Line/Panel.mcs","sha256":"aa"}""";
        const string restoredAt = "2026-12-16T06:00:00Z";
        const string backups = """
            {"ok":true,"backups":[
              {"backup_id":"copy-1","created_at":"t","source_path":"C:/Line/Panel.mcs",
               "source_sha256":"aa","backup_path":"C:/Vault/first.mcs","restored_at":null},
              {"backup_id":"copy-2","created_at":"t","source_path":"C:/Line/Panel.mcs",
               "source_sha256":"aa","backup_path":"C:/Vault/second.mcs"}]}
            """;

        async Task Observe(string reply, string expected, int switches)
        {
            const string address = "https://restore-ui.invalid";
            const string route = "GET /api/bindings/line-a/backups";
            using var wire = new ContractTransport(address);
            wire.Expect(route, backups);
            wire.Expect("POST /api/bindings/line-a/rollback/copy-1", reply, "{}");
            wire.Expect(route, reply == success ? backups.Replace("null", $"\"{restoredAt}\"") : backups);
            var page = new ReviewViewState();
            page.Present([]);
            string status = "正在恢复";
            using var handler = new RestoreReply(wire, () =>
            {
                for (int i = 0; i < switches; i++) page.PageChanged();
                if (switches > 0) status = "当前页的提示";
            });
            using var client = new HttpClient(handler) { BaseAddress = new Uri(address) };
            var api = new EngineApiClient(client);
            var history = new RestoreHistory();
            var diagnostics = new List<string>();
            async Task<SnapshotRow[]> ReadRows() => (await api.GetBackupsAsync("line-a"))
                .Select(b => new SnapshotRow(b, history.Find(b))).ToArray();
            var rows = await ReadRows();
            var original = rows[0].Backup;
            var view = new ViewIdentity(original.BindingId, null, page.Version, page.SelectionFingerprint);
            var workflow = new RestoreWorkflow(api, history, diagnostics.Add,
                () => view.Matches(original.BindingId, null, page.Version, page.SelectionFingerprint));
            int refreshes = 0;
            var message = await workflow.RunAsync(original, false, confirmed =>
                    confirmed.BackupId == Bound<string>(Column(grid, "备份号"), "Binding", rows[0]) &&
                    confirmed.SourcePath == @"C:\Line\Panel.mcs",
                async () => { refreshes++; rows = await ReadRows(); return true; }, default);
            if (message != null) status = message;
            if (switches > 0)
            {
                Require(refreshes == 0 && status == "当前页的提示" && rows[0].RestoreNote == null,
                    "切页或切回原页后，延迟的恢复结果不能刷新列表或覆盖当前提示");
                rows = await ReadRows();
            }
            else Require(refreshes == 1 && status.Contains(expected), "原页收到恢复结果并刷新一次");

            Require(Bound<string>(note, "Binding", rows[0]).Contains(expected) && rows[1].RestoreNote == null &&
                history.Find(original with { BindingId = "line-b" }) == null,
                "重读列表后只有原工程原备份的恢复结果列显示本次结果");
            Require(Bound<string>(Column(grid, "最近恢复"), "Binding", rows[0]) ==
                (reply == success ? Display.Time(restoredAt) : "—"), "会话说明保留服务返回的最近恢复时间");
            Require(diagnostics.Count == 1 && diagnostics[0].Contains(original.BackupId) &&
                diagnostics[0].Contains(original.BindingId) && diagnostics[0].Contains(expected),
                "切页前后的诊断都能识别原工程、备份和恢复结果");
            wire.AssertComplete();
            Require(wire.Count == 3, "一次恢复，前后各读取一次备份列表");
        }

        await Observe(success, "恢复完成", 0);
        await Observe(success, "恢复完成", 1);
        await Observe("""{"ok":false,"error":"备份不可用"}""", "备份不可用", 1);
        await Observe("""{"ok":true}""", "待核实", 2);
        await Observe(success.Replace("Line", "Other"), "路径不一致", 1);
        Console.WriteLine($"PASS  N22 restore history  |  {_checks - previous} checks  |  in-memory transport");
    }
}
