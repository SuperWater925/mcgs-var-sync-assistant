using System;
using System.Linq;
using System.Net.Http;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class ViewIdentityTests
{
    // ContractTransport is the terminal handler. Pause exactly one response, without
    // timing assumptions about the dispatcher or any connection to a real engine.
    private sealed class DelayedResponse(ContractTransport wire, int pauseAt) : DelegatingHandler(wire)
    {
        internal readonly TaskCompletionSource Waiting = new(TaskCreationOptions.RunContinuationsAsynchronously);
        internal readonly TaskCompletionSource Release = new(TaskCreationOptions.RunContinuationsAsynchronously);
        internal int Requests { get; private set; }

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            Requests++;
            var response = await base.SendAsync(request, ct);
            if (Requests == pauseAt)
            {
                Waiting.SetResult();
                try { await Release.Task.WaitAsync(ct); }
                catch { response.Dispose(); throw; }
            }
            return response;
        }
    }

    // Deliberately do not guard callbacks here. Every stale callback must be visible
    // to the assertion, including a temporary replacement with the old plan.
    private sealed class Probe : IReviewView
    {
        internal SyncPlan? Plan;
        internal readonly ReviewViewState State = new();
        internal int Writes;
        internal bool Writable;
        internal string Receipt = "", Badge = "", Details = "", Status = "", Activity = "", Diagnostic = "";
        internal ViewIdentity View => new(Plan?.BindingId, Plan?.RunId, State.Version, State.SelectionFingerprint);
        internal object Snapshot() => (View, Plan, Writes, Receipt, Badge, Details, Status, Activity, Diagnostic, Writable);

        internal void Open(SyncPlan? plan, bool canApply = true)
        {
            Plan = plan;
            Writable = canApply && plan != null;
            State.Present((plan?.Items ?? []).Select(item => new ReviewRow(item, Writable, plan?.Policy == "option_b")).ToArray());
            Receipt = Badge = Details = Status = Activity = Diagnostic = $"当前视图 {State.Version}";
        }

        public bool IsCurrent(ViewIdentity view) =>
            view.Matches(Plan?.BindingId, Plan, State.Version, State.SelectionFingerprint);

        public ViewIdentity Present(SyncPlan plan, BindingInfo binding, bool canApply)
        {
            Writes++;
            Open(plan, canApply);
            return View;
        }

        public void Report(ViewIdentity view, string message, bool error)
        {
            Writes++;
            Receipt = message;
            if (error) Diagnostic = message;
        }

        public void ShowResult(ViewIdentity view, ApplyResult result, bool dryRun)
        {
            Writes++;
            Badge = ExecutionBadge.From(result).Label;
            Details = JsonSerializer.Serialize(result.Details);
            Status = Activity = Receipt = result.Status;
        }
    }

    internal static async Task<(int Checks, int Exchanges)> RunAsync()
    {
        int checks = 0, exchanges = 0;
        void Check(bool condition, string label)
        {
            if (!condition) throw new InvalidOperationException("异步视图校验失败 · " + label);
            checks++;
        }

        var first = new DiffItem { ItemId = "i", Action = "ADD", HmiReferences = [] };
        var rename = new DiffItem { ItemId = "j", Action = "RENAME_CANDIDATE", OldSymbolicPath = "旧名", SymbolicPath = "新名" };
        var a = new SyncPlan("a", "b", "option_a", "t", new(2, 1, 1), [first, rename]);
        var other = a with { RunId = "other" };
        var peer = a with { BindingId = "peer" };
        var view = new ViewIdentity("b", "a", 1);
        Check(view.Matches("b", a, 1), "当前计划允许回写");
        Check(!view.Matches("peer", a, 1), "仅工程选择变化");
        Check(!view.Matches("b", peer, 1), "计划工程不匹配");
        Check(!view.Matches("b", other, 1), "仅记录号变化");
        Check(!view.Matches("b", a, 2), "仅展示版本变化");
        Check(!view.Matches("b", null, 1), "计划已清空");
        Check(new ViewIdentity("b", null, 2).Matches("b", null, 2), "空视图可以接收本次扫描");

        var state = new ReviewViewState();
        var safe = new ReviewRow(first, true, false);
        var manual = new ReviewRow(rename, true, false);
        var blocked = new ReviewRow(first with { ItemId = "blocked", Blocked = true }, true, false);
        state.Present([safe, manual, blocked]);
        var original = new ViewIdentity("b", "a", state.Version, state.SelectionFingerprint);
        int changes = 0;
        state.SelectionChanged += () => changes++;
        var picks = state.Selection;
        state.ChangeSelection(() => picks.Choose(PickMode.SafeOnly));
        state.ChangeSelection(() => picks.Filter("ADD", 0));
        state.ChangeSelection(() => picks.Filter(null, 0));
        blocked.Selected = true;
        Check(changes == 0 && original.Matches("b", a, state.Version, state.SelectionFingerprint),
            "重复选择、仅隐藏未勾选项或尝试选择被拦截项时保留回执");
        state.ChangeSelection(picks.ToggleAll);
        var both = state.SelectionFingerprint;
        var selected = new ViewIdentity("b", "a", state.Version, both);
        var requestBoth = ReviewRow.Request("a", picks.Visible, true);
        Check(!view.Matches(requestBoth), "无勾选指纹的视图不能授权提交");
        Check(changes == 1 && picks.Count().Selected == 2 &&
            !original.Matches("b", a, original.Version, both), "固定展示版本时仍比较选择指纹");
        Check(selected.Matches(requestBoth with { ItemIds = ["j", "i"] }) &&
            !selected.Matches(requestBoth with { ItemIds = ["j", "other"] }) &&
            !selected.Matches(requestBoth with { RenameModes = new() { ["i"] = ReviewRow.Cascade } }),
            "核对请求的变量集合和每个改名方式的归属，不依赖行顺序");
        manual.RenameMode = ReviewRow.Keep;
        var keep = ReviewRow.Request("a", picks.Visible, true);
        Check(changes == 2 && both != state.SelectionFingerprint &&
            keep.RenameModes["j"] == ReviewRow.Keep && !selected.Matches(keep),
            "改名方式计入已选变量指纹，衍生属性通知不会重复失效");
        manual.RenameMode = ReviewRow.Cascade;
        Check(changes == 3 && both == state.SelectionFingerprint && state.Version == original.Version + 3,
            "改回原改名方式仍推进展示版本");
        state.ChangeSelection(() => picks.Filter("ADD", 0));
        Check(changes == 4 && picks.HiddenSelected == 1 && state.SelectionFingerprint == original.SelectionFingerprint &&
            !original.Matches("b", a, state.Version, state.SelectionFingerprint), "隐藏项不提交，回到原选择也不复用旧检查");
        state.ChangeSelection(() => picks.Filter(null, 0));
        state.ChangeSelection(() => picks.Choose(PickMode.Clear));
        Check(changes == 6 && picks.Count().Selected == 0 && state.SelectionFingerprint != both,
            "恢复筛选及批量清空各触发一次失效");
        state.ChangeSelection(() => picks.Choose(PickMode.All));
        state.ChangeSelection(() => picks.Choose(PickMode.SafeOnly));
        Check(changes == 8 && state.SelectionFingerprint == original.SelectionFingerprint,
            "批量全选后仅选安全项，选择指纹恢复且版本已更新");
        state.ChangeSelection(() =>
        {
            picks.Choose(PickMode.Clear);
            picks.Choose(PickMode.SafeOnly);
        });
        Check(changes == 9 && state.SelectionFingerprint == original.SelectionFingerprint,
            "同一批次内清空再选回仍失效一次");

        string Fingerprint(params string[] ids)
        {
            state.Present(ids.Select(id => new ReviewRow(first with { ItemId = id }, true, false)).ToArray());
            return state.SelectionFingerprint;
        }
        Check(Fingerprint("a|b", "c") != Fingerprint("a", "b|c") &&
            Fingerprint("a|b", "c") == Fingerprint("c", "a|b"), "标识含分隔符不会串项，显示顺序不改变集合指纹");
        var currentVersion = state.Version;
        safe.Selected = false;
        Check(state.Version == currentVersion && changes == 9, "已替换的旧行不再改变当前选择");

        using (var wire = new ContractTransport())
        using (var http = wire.CreateClient())
        {
            var ui = new Probe();
            ui.Open(a);
            var api = new EngineApiClient(http);
            var journal = new ReviewHistory();
            await ReviewWorkflow.ApplyAsync(api, ui, ui.View, a, requestBoth, default, journal);
            ui.State.Rows[1].Selected = true;
            await ReviewWorkflow.ApplyAsync(api, ui, ui.View, a, keep, default, journal);
            Check(wire.Count == 0 && ui.Writes == 0 && journal.Find(a) == null,
                "同计划请求与当前勾选或改名方式不符时不发请求、不产生反馈");
        }

        const int bindings = 1, history = 2, apply = 3, refresh = 4;
        var json = new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
        string History(bool partial, bool changed)
        {
            var plan = changed ? a with { Items = [first with { HmiReferences = ["新增引用"] }, a.Items[1]] } : a;
            var run = new RunInfo("a", "b", "manual", "option_a", partial ? "partial" : "planned", "t",
                Plan: plan, AppliedIds: partial ? ["i"] : []);
            return JsonSerializer.Serialize(new { ok = true, runs = new[] { run } }, json);
        }

        async Task<Probe> Observe(string label, int step, Action<Probe>? navigate = null,
            bool dryRun = true, bool fail = false, bool changed = false, bool includeRename = false)
        {
            const string address = "https://review.invalid";
            const string failure = """{"ok":false,"error":"模拟失败"}""";
            var ui = new Probe();
            ui.Open(a);
            if (includeRename) ui.State.Rows[1].Selected = true;
            var request = ReviewRow.Request(a.RunId, ui.State.Selection.Visible, dryRun);
            using var wire = new ContractTransport(address);
            wire.Expect("GET /api/bindings", """{"ok":true,"bindings":[{"binding_id":"b","real_write_supported":true}]}""");
            if (step >= history) wire.Expect("GET /api/bindings/b/runs", History(false, changed));
            if (step >= apply)
                wire.Expect("POST /api/bindings/b/apply", fail && step == apply ? failure : dryRun
                    ? """{"ok":true,"run_id":"a","status":"preview","execution_mode":"online_stu","applied_count":0,"skipped_count":1,"details":[{"reason":"hold"}]}"""
                    : """{"ok":true,"run_id":"a","status":"partial","applied_count":1,"skipped_count":0}""",
                    JsonSerializer.Serialize(request, json));
            if (step == refresh) wire.Expect("GET /api/bindings/b/runs", fail ? failure : History(true, false));

            using var delay = new DelayedResponse(wire, step);
            using var http = new HttpClient(delay) { BaseAddress = new Uri(address) };
            var journal = new ReviewHistory();
            var pending = ReviewWorkflow.ApplyAsync(new EngineApiClient(http), ui, ui.View, a, request, default, journal);
            await Task.WhenAny(delay.Waiting.Task, pending).WaitAsync(TimeSpan.FromSeconds(5));
            Check(delay.Waiting.Task.IsCompletedSuccessfully && !pending.IsCompleted, label + " · 已挂起指定回执");
            navigate?.Invoke(ui);
            var before = ui.Snapshot();
            delay.Release.SetResult();
            Exception? error = null;
            try { await pending; }
            catch (InvalidOperationException ex) { error = ex; }
            wire.AssertComplete();
            exchanges += wire.Count;
            Check(delay.Requests == step, label + " · 无多余请求");
            if (step >= apply)
            {
                Check(journal.Find(a)?.Contains(fail ? "未完成" : dryRun ? "上次写入前检查" : "上次同步") == true &&
                    journal.Find(other) == null && journal.Find(peer) == null &&
                    journal.Find(a with { GeneratedAt = "new" }) == null, label + " · 回执只留在原计划记录");
            }
            if (navigate != null)
            {
                Check(before.Equals(ui.Snapshot()), label + " · 提示、徽章、明细、状态栏及诊断均未改写");
                Check(error == null, label + " · 旧异常没有传至全局错误处理");
            }
            else Check((error != null) == (fail || changed), label + " · 当前失败仍到达全局错误处理");
            return ui;
        }

        await Observe("读取工程期间切页", bindings, ui => ui.State.PageChanged());
        await Observe("回读期间切换且新增引用", history, ui => ui.Open(other), changed: true);
        await Observe("检查期间打开另一条历史", apply, ui => ui.Open(other));
        await Observe("跨工程同记录号", apply, ui => ui.Open(peer));
        await Observe("清空视图", apply, ui => ui.Open(null));
        await Observe("原对象重开", apply, ui => ui.Open(a));
        await Observe("先切换再返回", apply, ui => { ui.Open(other); ui.Open(a); });
        await Observe("失败前切页", apply, ui => ui.State.PageChanged(), fail: true);
        await Observe("失败前重开", apply, ui => ui.Open(a), fail: true);
        await Observe("实际写入期间切换", apply, ui => ui.Open(other), dryRun: false);
        await Observe("部分写入后二次回读期间切换", refresh, ui => ui.Open(other), dryRun: false);
        await Observe("二次回读失败前重开", refresh, ui => ui.Open(a), dryRun: false, fail: true);

        await Observe("读取工程期间清空，不再读取历史", bindings, ui => ui.State.Rows[0].Selected = false);
        await Observe("回读期间改名，不再提交", history, ui => ui.State.Rows[1].RenameMode = ReviewRow.Keep,
            includeRename: true);
        foreach (bool fail in new[] { false, true })
        {
            string suffix = fail ? "后收到异常" : "后收到成功回执";
            await Observe("同计划批量清空" + suffix, apply,
                ui => ui.State.ChangeSelection(() => ui.State.Selection.Choose(PickMode.Clear)), fail: fail, includeRename: true);
            await Observe("同计划换选等量变量" + suffix, apply, ui =>
            {
                ui.State.Rows[0].Selected = false;
                ui.State.Rows[1].Selected = true;
            }, fail: fail);
            await Observe("同计划先清空再选回" + suffix, apply, ui =>
            {
                ui.State.Rows[0].Selected = false;
                ui.State.Rows[0].Selected = true;
            }, fail: fail);
            await Observe("同计划改名再改回" + suffix, apply, ui =>
            {
                ui.State.Rows[1].RenameMode = ReviewRow.Keep;
                ui.State.Rows[1].RenameMode = ReviewRow.Cascade;
            }, fail: fail, includeRename: true);
            await Observe("同计划筛选隐藏" + suffix, apply,
                ui => ui.State.ChangeSelection(() => ui.State.Selection.Filter("RENAME_CANDIDATE", 0)), fail: fail);
        }

        var preview = await Observe("当前检查", apply);
        Check(preview.Writes == 2 && preview.Receipt == "preview" && preview.Status == preview.Activity &&
            preview.Badge.Contains("在线同步") && preview.Details.Contains("hold"), "当前检查显示回执和明细");
        var rejected = await Observe("当前检查失败", apply, fail: true);
        Check(rejected.Receipt.Contains("请查看同步记录") && rejected.Diagnostic == rejected.Receipt,
            "当前检查失败仍提示核对记录");
        var revised = await Observe("新增引用", history, changed: true);
        Check(revised.Plan?.Items[0].HmiReferences is ["新增引用"] && revised.Receipt.Contains("请查看同步记录"),
            "当前计划刷新引用后仍能报告校验失败");
        var remaining = await Observe("当前部分写入", refresh, dryRun: false);
        Check(remaining.Writable && remaining.Plan?.Items is [{ ItemId: "j" }] && remaining.Status == "partial",
            "同一任务主动刷新两次后仅保留未写入行");
        var failedRefresh = await Observe("当前二次回读失败", refresh, dryRun: false, fail: true);
        Check(!failedRefresh.Writable && failedRefresh.Receipt.Contains("请查看同步记录"),
            "回读失败仍保持已写入行只读并报告错误");
        return (checks, exchanges);
    }
}
