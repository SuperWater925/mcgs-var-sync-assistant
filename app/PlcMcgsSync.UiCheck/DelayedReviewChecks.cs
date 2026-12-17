using System;
using System.Linq;
using System.Net.Http;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Xml.Linq;
using PlcMcgsSync.App;
using PlcMcgsSync.SelfTest;

namespace PlcMcgsSync.UiCheck;

internal static partial class Program
{
    // Pause only the apply response. The binding and history reads must already have succeeded.
    private sealed class DelayedApply(ContractTransport wire) : DelegatingHandler(wire)
    {
        internal readonly TaskCompletionSource Pending = new(TaskCreationOptions.RunContinuationsAsynchronously);
        internal readonly TaskCompletionSource Release = new(TaskCreationOptions.RunContinuationsAsynchronously);

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
        {
            var response = await base.SendAsync(request, token);
            if (request.RequestUri?.AbsolutePath == "/api/bindings/b/apply")
            {
                Pending.SetResult();
                try { await Release.Task.WaitAsync(token); }
                catch { response.Dispose(); throw; }
            }
            return response;
        }
    }

    // Intentionally accept every callback. A second guard here would hide a stale workflow update.
    private sealed class ReviewProbe : IReviewView
    {
        internal SyncPlan Plan { get; private set; } = null!;
        internal string Receipt { get; private set; } = "";
        internal ExecutionBadge Badge { get; private set; } = null!;
        internal readonly ReviewViewState State = new();
        internal ReviewRow Detail => State.Rows[0];
        internal int Writes { get; private set; }

        public bool IsCurrent(ViewIdentity view) =>
            view.Matches(Plan.BindingId, Plan, State.Version, State.SelectionFingerprint);

        public ViewIdentity Present(SyncPlan plan, BindingInfo binding, bool canApply)
        {
            Writes++;
            Plan = plan;
            Receipt = plan.RunId;
            Badge = ExecutionBadge.From(plan, canApply ? binding : null);
            State.Present(plan.Items.Select(item => new ReviewRow(item, canApply, plan.Policy == "option_b")).ToArray());
            return new(binding.BindingId, plan.RunId, State.Version, State.SelectionFingerprint);
        }

        public void Report(ViewIdentity view, string message, bool error)
        {
            Writes++;
            Receipt = message;
        }

        public void ShowResult(ViewIdentity view, ApplyResult result, bool dryRun)
        {
            Writes++;
            Receipt = result.Status;
            Badge = ExecutionBadge.From(result);
        }
    }

    private static void CheckSelectionWiring(XDocument panel)
    {
        var channels = Named(panel, "ChannelDetails");
        Require(Named(panel, "ReferenceScroll").Descendants().Contains(channels) &&
            Bound<string>(channels, "Text", new ReviewRow(new DiffItem { Action = "ADD" }, true, false)) == "",
            "通道清单位于可滚动的详情内，无通道信息的行不显示旧清单");
        var code = Source("DiffPanel.xaml.cs");
        var main = Source("MainWindow.xaml.cs");
        Require(Regex.Matches(main, @"Review\.DisplayVersion\s*,\s*Review\.SelectionFingerprint").Count >= 2 &&
            main.Contains("Review.ReviewSelectionChanged +=") &&
            Regex.IsMatch(code, @"view\.Matches\([^;]*DisplayVersion\s*,\s*SelectionFingerprint\)"),
            "主窗口捕获和核对选择指纹，面板回写时再次核对");
        var reset = Regex.Match(code, @"void\s+OnSelectionChanged\(\)\s*\{([^{}]*)\}").Groups[1].Value;
        Require(code.Contains("_view.SelectionChanged += OnSelectionChanged") &&
            reset.Contains("ResetReceipt(") && reset.Contains("PlanMode.Content = _planBadge") &&
            reset.Contains("ReviewSelectionChanged?.Invoke()") &&
            Regex.IsMatch(code, @"void\s+ResetReceipt\([^)]*\)\s*\{[^{}]*_showingProgress\s*=\s*false[^{}]*Receipt\.ClearValue\(ToolTipProperty\)"),
            "有效改选撤销进度、旧提示及悬停文字，恢复计划徽章并通知主窗口");
        var rename = Named(panel, "ItemsGrid").Descendants().Single(x => x.Name.LocalName == "ComboBox");
        Require((string?)Named(panel, "RowCheck").Attribute("IsEnabled") == "{Binding Available}" &&
            (string?)rename.Attribute("IsEnabled") == "{Binding CanChangeRename}" &&
            (string?)rename.Attribute("SelectedValue") == "{Binding RenameMode,Mode=TwoWay,UpdateSourceTrigger=PropertyChanged}" &&
            !Regex.IsMatch(code, @"(?:HeaderCheck|PickAll|PickSafe|ClearSelection)\.IsEnabled\s*=[^;]*\bCanSubmit\b") &&
            !Regex.IsMatch(code, @"\bCanSubmit\b[^;{}]*Selection\.Toggle\(") &&
            Regex.IsMatch(code, @"DryButton\.IsEnabled\s*=\s*ApplyButton\.IsEnabled\s*=\s*CanSubmit\s*&&"),
            "忙碌时批量、鼠标、空格与改名入口均可调整当前选择，禁止重复检查和同步");
    }

    private static async Task CheckDelayedReview(XDocument main, XDocument panel, StartupOptions options, SyncPlan plan)
    {
        CheckSelectionWiring(panel);
        var runs = Named(main, "Runs");
        CheckButton(main, "OpenRun", "查看对比结果", "ShowRun");
        Require(Named(main, "Review").Name.LocalName == "DiffPanel" &&
            Named(panel, "Receipt").Name.LocalName == "TextBlock" &&
            (string?)Named(panel, "PlanMode").Attribute("ContentTemplate") == "{StaticResource ExecutionTemplate}",
            "历史计划打开同一审核面板，保留提示及执行徽章");
        var template = Markup("App").Descendants().Single(x => (string?)x.Attribute(X + "Key") == "ExecutionTemplate");
        var label = template.Descendants().Single(x => x.Name.LocalName == "TextBlock" && x.Attribute("Foreground") != null);
        var summary = Named(panel, "DetailSummary");
        var alternate = plan with
        {
            RunId = "other", ExecutionMode = "offline_mcs",
            Items = [new DiffItem { ItemId = "other", Action = "ADD", NewComment = "另一计划的明细" }]
        };
        var history = new RunRow(new RunInfo(alternate.RunId, alternate.BindingId, "manual",
            alternate.Policy, "planned", "t", Plan: alternate));
        Require(Bound<string>(Column(runs, "记录号"), "Binding", history) == alternate.RunId &&
            Bound<ExecutionBadge>(runs.Descendants().Single(x => x.Name.LocalName == "ContentControl"),
                "Content", history) == ExecutionBadge.From(alternate), "历史列表的记录号和徽章取自同一计划");

        var original = new ViewIdentity(plan.BindingId, plan.RunId, 1);
        Require(!original.Matches(plan.BindingId, alternate, 1) &&
            !original.Matches("other-binding", plan, 1) &&
            !original.Matches(plan.BindingId, plan with { BindingId = "other-binding" }, 1),
            "相同显示版本仍须匹配所选工程、计划所属工程和记录号");

        async Task Complete(SyncPlan? switchTo, bool failure = false, Action<ReviewViewState>? change = null)
        {
            var wire = new ContractTransport(options.Address);
            var delay = new DelayedApply(wire);
            using var http = new HttpClient(delay) { BaseAddress = options.Endpoint };
            var api = new EngineApiClient(http);
            wire.Expect("GET /api/bindings", """{"ok":true,"bindings":[{"binding_id":"b","real_write_supported":true}]}""");
            wire.Expect("GET /api/bindings/b/runs", HistoryResponse);
            wire.Expect("POST /api/bindings/b/apply",
                failure ? """{"ok":false,"error":"早先的检查失败"}""" :
                    """{"ok":true,"run_id":"a","status":"dry_run","execution_mode":"online_stu","applied_count":1,"skipped_count":0}""",
                """{"run_id":"a","item_ids":["safe"],"rename_modes":{},"dry_run":true}""");

            var ui = new ReviewProbe();
            (int Writes, string Receipt, string Badge, string Detail) Snapshot() =>
                (ui.Writes, ui.Receipt, Bound<string>(label, "Text", ui.Badge), Bound<string>(summary, "Text", ui.Detail));
            var view = ui.Present(plan, new BindingInfo { BindingId = plan.BindingId }, true);
            var request = ReviewRow.Request(plan.RunId, ui.State.Selection.Visible, true);
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            var journal = new ReviewHistory();
            var operation = ReviewWorkflow.ApplyAsync(api, ui, view, plan, request, deadline.Token, journal);
            if (await Task.WhenAny(operation, delay.Pending.Task) == operation) await operation;
            Require(!operation.IsCompleted && ui.Receipt != plan.RunId, "等待检查时已展示当前计划和进度");
            if (switchTo != null) ui.Present(switchTo, new BindingInfo { BindingId = switchTo.BindingId }, true);
            if (change != null)
            {
                int notifications = 0;
                ui.State.SelectionChanged += () => notifications++;
                change(ui.State);
                Require(notifications > 0 && !ui.IsCurrent(view) && ui.Plan == plan,
                    "同计划改选触发反馈失效，恢复勾选也不能接收旧检查");
            }
            var before = Snapshot();
            delay.Release.SetResult();
            await operation;
            wire.AssertComplete();
            var originalRun = history.Run with { RunId = plan.RunId, Plan = plan };
            Require(Bound<string>(Column(runs, "备份号 / 说明"), "Binding",
                    new RunRow(originalRun, journal.Find(plan))).Contains("上次写入前检查") &&
                journal.Find(alternate) == null, "刷新后仅原历史行展示此前的检查结果");
            Require(wire.Count == 3, "已核对工程、历史计划及延迟检查请求");
            if (switchTo == null && change == null)
            {
                Require(ui.Receipt == "dry_run" && Snapshot().Badge != before.Badge,
                    "保持原计划时应接收检查结果和执行徽章");
                return;
            }
            Require(before == Snapshot(),
                $"延迟检查不得改写 {ui.Plan.BindingId}/{ui.Plan.RunId} 的提示、徽章或明细");
        }

        await Complete(null);
        await Complete(Display.Remaining(history.Run) ?? throw new InvalidOperationException("缺少历史对比明细"));
        await Complete(alternate, failure: true);
        await Complete(plan with { BindingId = "other-binding" });
        await Complete(plan); // Same binding and run, new presentation.
        foreach (bool failure in new[] { false, true })
        {
            await Complete(null, failure, state => state.ChangeSelection(() => state.Selection.Choose(PickMode.Clear)));
            await Complete(null, failure, state => state.Selection.Toggle(state.Rows.Single(row => row.Item.ItemId == "peer")));
            await Complete(null, failure, state =>
            {
                state.ChangeSelection(state.Selection.ToggleAll);
                state.ChangeSelection(() => state.Selection.Choose(PickMode.SafeOnly));
                Require(ReviewRow.Request(plan.RunId, state.Selection.Visible, true).ItemIds is ["safe"],
                    "批量全选后仅选安全项，恢复与原请求相同的勾选");
            });
        }
    }
}
