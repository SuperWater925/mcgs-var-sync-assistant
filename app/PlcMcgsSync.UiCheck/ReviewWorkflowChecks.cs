using System;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Xml.Linq;
using PlcMcgsSync.App;
using PlcMcgsSync.SelfTest;

namespace PlcMcgsSync.UiCheck;

internal static partial class Program
{
    // Resolve only simple, direct property bindings. No XAML loader, window or dispatcher.
    private static T Bound<T>(XElement element, string attribute, object model)
    {
        var expression = (string?)element.Attribute(attribute) ?? "";
        var match = Regex.Match(expression,
            @"^\{Binding\s+(?:Path\s*=\s*)?([\w.]+)(?:\s*,\s*(?:Mode|UpdateSourceTrigger)\s*=\s*\w+)*\s*\}$");
        if (!match.Success) throw new InvalidOperationException($"无法读取 {element.Name.LocalName}.{attribute} 绑定 {expression}");
        foreach (string part in match.Groups[1].Value.Split('.'))
            model = model.GetType().GetProperty(part)?.GetValue(model)
                ?? throw new InvalidOperationException($"{model.GetType().Name}.{part} 无法提供绑定值");
        return model is T value ? value : throw new InvalidOperationException($"{expression} 应返回 {typeof(T).Name}");
    }

    private static XElement Column(XElement grid, string caption) =>
        Columns(grid).Single(c => (string?)c.Attribute("Header") == caption);

    private static async Task CheckReviewWorkflow(XDocument main, XDocument panel)
    {
        int previous = _checks;
        void Report(string name)
        {
            Console.WriteLine($"PASS  {name}  |  {_checks - previous} checks");
            previous = _checks;
        }

        // Always supply the handler. Even the local identity cases use a synthetic non-default port.
        var options = new StartupOptions(Port: 27183, EngineRoot: AppContext.BaseDirectory,
            Db: Path.Combine(AppContext.BaseDirectory, "mock.db"));
        Display.EngineEndpoint = options.Endpoint;
        using var wire = new ContractTransport(options.Address);
        using var http = new HttpClient(wire) { BaseAddress = options.Endpoint };
        var api = new EngineApiClient(http, options);
        await CheckConnectionDiagnostics(main, api, wire, options);
        Report("P1-17 connection diagnostics");
        var history = await CheckLegacyReview(panel, api, wire);
        Report("P2-16 review selection and references");
        await CheckApprovedChannels(panel, api, wire);
        Report("N21 channel approval and revalidation");
        await CheckDelayedReview(main, panel, options, history);
        Report("P2-17 + N22 asynchronous history and selection changes");
        await CheckRestorePath(main, api, wire);
        Report("P1-18 + P2-18 confirmed backup and restore path");
        wire.AssertComplete();
    }

    private static async Task CheckConnectionDiagnostics(XDocument main, EngineApiClient api,
        ContractTransport wire, StartupOptions options)
    {
        Require((bool?)Named(main, "Diagnostics").Attribute("IsReadOnly") == true &&
            Named(main, "Diagnostics").Descendants().Any(x => x.Name.LocalName == "DataTrigger" &&
                (string?)x.Attribute("Binding") == "{Binding IsChecked, ElementName=ShowDiagnostics}" &&
                (bool?)x.Attribute("Value") == true), "连接诊断可由底栏展开查看");
        async Task CheckHistoryBlocked()
        {
            int previous = wire.Count;
            try { await api.GetRunsAsync("b"); }
            catch (EngineIdentityException)
            {
                Require(wire.Count == previous, "服务身份未确认时应在发送请求前拦截历史读取");
                return;
            }
            throw new InvalidOperationException("服务身份未确认时不应读取同步记录");
        }

        await CheckHistoryBlocked();
        const string route = "GET /api/health";
        var root = Path.TrimEndingDirectorySeparator(AppContext.BaseDirectory);
        var health = new JsonObject
        {
            ["ok"] = true, ["service"] = "PlcMcgsSync.Engine", ["version"] = "0.1.3",
            ["active_watchers"] = new JsonArray(), ["pid"] = 123, ["instance_id"] = "instance-a",
            ["python_executable"] = Path.Combine(root, "runtime", "python.exe"),
            ["process_started_at"] = "2025-01-02T03:04:05Z",
            ["code_root"] = root.ToUpperInvariant(), ["db_path"] = options.Db
        };
        wire.Expect(route, health.ToJsonString());
        var verified = await api.HealthAsync();
        Require(verified.DbPath == options.Db && options.DescribePaths(verified, root).Contains(options.Db!),
            "连接诊断显示身份核对过的同步记录路径");

        async Task Reject(string field, string? replacement)
        {
            var wrong = (JsonObject)health.DeepClone();
            if (replacement == null) wrong.Remove(field);
            else wrong[field] = replacement;
            wire.Expect(route, wrong.ToJsonString());
            try { await api.HealthAsync(); }
            catch (EngineIdentityException ex)
            {
                string hint = Display.FriendlyError(ex.Message);
                Require(hint.Contains(field) && hint.Contains("端口") && hint.Contains("重启"),
                    $"{field} 归属错误需提示原因和恢复方式");
                return;
            }
            throw new InvalidOperationException($"错误的 {field} 不应显示为连接成功");
        }
        await Reject("code_root", null);
        await Reject("code_root", Path.GetFullPath("..", root));
        await Reject("db_path", Path.Combine(root, "other.db"));
        await CheckHistoryBlocked();
        wire.Expect(route, health.ToJsonString());
        var reconnected = await api.HealthAsync();
        Require(reconnected.DbPath == options.Db && reconnected.InstanceId == verified.InstanceId,
            "身份拒绝后重新核对服务和同步记录，通过后才读取历史计划");
    }

    // Only one occurrence of the leaf in the whole plan, and no blocked flag.
    private const string HistoryResponse = """
            {"ok":true,"runs":[{"run_id":"a","binding_id":"b","status":"planned","trigger":"manual",
             "policy":"option_a","started_at":"t","plan":{"run_id":"a","binding_id":"b","generated_at":"t",
             "policy":"option_a","summary":{"total_items":4,"auto_apply_count":2,"require_confirm_count":2},
             "items":[{"item_id":"old","action":"DELETE","cleanup_mode":"review_only","execution_tier":"auto_apply","hmi_references":[]},
                      {"item_id":"peer","action":"DELETE","hmi_references":["设备窗口.乙线.泵"]},
                      {"item_id":"unknown","action":"DELETE","hmi_references":[null]},
                      {"item_id":"safe","action":"ADD","execution_tier":"auto_apply","hmi_references":[]}]}}]}
            """;

    private static async Task<SyncPlan> CheckLegacyReview(XDocument panel, EngineApiClient api, ContractTransport wire)
    {
        wire.Expect("GET /api/bindings/b/runs", HistoryResponse);
        var run = (await api.GetRunsAsync("b")).Single();
        var plan = Display.Remaining(run) ?? throw new InvalidOperationException("未读取到历史计划");
        var leafOnly = ReviewRow.ForDevice(plan, "泵");
        var rows = leafOnly.Items.Select(item => new ReviewRow(item, Display.Pending(run), false)).ToArray();
        var selection = new ReviewSelection(rows);
        var box = Named(panel, "RowCheck");
        var detail = Named(panel, "DetailSummary");
        var status = Column(Named(panel, "ItemsGrid"), "画面使用情况").Descendants()
            .Single(x => x.Name.LocalName == "TextBlock");
        var peer = rows.Single(r => r.Item.ItemId == "peer");
        var legacy = rows.Single(r => r.Item.ItemId == "old");
        var unknown = rows.Single(r => r.Item.ItemId == "unknown");
        Require(!legacy.Item.Blocked && !legacy.Safe && !Bound<bool>(box, "IsChecked", legacy),
            "旧计划仅供审阅项即使引用为空也不自动勾选");
        var safe = rows.Single(r => r.Item.ItemId == "safe");
        Require(Bound<string>(status, "Text", legacy) != Bound<string>(status, "Text", safe) &&
            Bound<string>(status, "Text", peer).Contains("1") &&
            Bound<string>(status, "Foreground", peer) != Bound<string>(status, "Foreground", safe),
            "审核状态区分仅供审阅和可自动同步项，并突出跨设备引用数量");
        Require(!peer.OwnDeviceBinding && !Bound<bool>(box, "IsChecked", peer) &&
            Bound<string>(box, "ToolTip", peer).Contains("乙线.泵") &&
            Bound<string>(detail, "Text", peer).Contains("乙线.泵"), "孤立叶名不得隐藏唯一的异父设备引用");
        Require(!unknown.Safe && unknown.HasReferences && !Bound<bool>(box, "IsChecked", unknown) &&
            Bound<string>(detail, "Text", unknown).Contains("未提供使用位置"), "未知位置仍有引用提示");
        selection.Choose(PickMode.Clear);
        selection.Choose(PickMode.SafeOnly);
        Require(selection.Count() is { Safe: 1, Selected: 1 } &&
            ReviewRow.Request(plan.RunId, selection.Visible, true).ItemIds is ["safe"], "仅选可自动同步项排除风险行");

        var tiers = Named(panel, "Tier").Elements().Select(x => x.Value).ToList();
        int used = tiers.IndexOf("画面或脚本在用");
        selection.Filter(null, used);
        Require(used >= 0 && selection.Visible.SequenceEqual([peer, unknown]) && selection.HiddenSelected == 1,
            "画面引用筛选保留异父设备和未知引用，隐藏行不提交");
        selection.Toggle(peer);
        Require(Bound<bool>(box, "IsEnabled", peer) && Bound<bool>(box, "IsChecked", peer) &&
            selection.Count() is { Forced: 1, HeaderState: null } &&
            ReviewRow.Request(plan.RunId, selection.Visible, true).ItemIds is ["peer"], "手动勾选引用项后显示强制同步计数");

        ReviewRow ReviewForPath(string[] path, params string[] references)
        {
            var binding = new BindingInfo { HmiDevice = path[^1], HmiOptions =
                { ["full_path"] = JsonSerializer.SerializeToElement(path) } };
            var item = new DiffItem { ItemId = "legacy-ref", Action = "DELETE",
                BlockedByReferences = true, HmiReferences = references };
            var fullPath = DriverSelection.PathOf(binding);
            Require(fullPath.SequenceEqual(path), $"完整路径应保留原始分段 [{string.Join(" / ", path)}]");
            var filtered = ReviewRow.ForDevice(plan with { Items = [item] }, binding.HmiDevice, fullPath);
            return new ReviewRow(filtered.Items.Single(), true, false);
        }

        var both = ReviewForPath(["甲线", "泵"], "设备窗口.甲线.泵", "设备窗口.乙线.泵");
        var summary = Bound<string>(detail, "Text", both);
        Require(!both.OwnDeviceBinding && !both.Safe && !Bound<bool>(box, "IsChecked", both) &&
            both.Item.HmiReferences is ["设备窗口.甲线.泵", "设备窗口.乙线.泵"] && both.ReferenceLines.Length == 2 &&
            Bound<string>(status, "Text", both).Contains("2") && summary.Contains("甲线.泵") && summary.Contains("乙线.泵"),
            "多段旧引用即使与父链拼接结果相同，也要按原顺序显示两处使用位置");

        // N: the same flat location can represent different device names and parent chains.
        string[][] paths = [["TCP", "Dev.2"], ["TCP.Dev", "2"], ["TCP", "Dev", "2"], ["TCP.Dev.2"]];
        foreach (var location in new[] { "MCGS.设备窗口.TCP.Dev.2", "MCGS.Device_Window.TCP.Dev.2" })
        foreach (var path in paths)
        {
            var uncertain = ReviewForPath(path, location);
            string target = string.Join(" / ", path);
            Require(uncertain is { OwnDeviceBinding: false, Safe: false, ReferenceCount: 1 } &&
                uncertain.Item.HmiReferences is [var retained] && retained == location &&
                !Bound<bool>(box, "IsChecked", uncertain) &&
                Bound<string>(status, "Text", uncertain).Contains("1") &&
                Bound<string>(box, "ToolTip", uncertain).Contains(location) &&
                Bound<string>(detail, "Text", uncertain).Contains(location),
                $"目标 [{target}] 必须保留旧引用 {location}，且不得默认勾选");
            var choices = new ReviewSelection([uncertain]);
            choices.Choose(PickMode.SafeOnly);
            Require(!Bound<bool>(box, "IsChecked", uncertain), $"仅选可自动同步项时应排除 [{target}] 的 {location}");
        }

        const string own = "MCGS.设备窗口.泵";
        var exact = ReviewForPath(["泵"], own);
        Require(exact.OwnDevicePath == own && exact.Item.HmiReferences is [] && exact.Safe &&
            Bound<bool>(box, "IsChecked", exact) && exact.ReferenceLines.Single().Contains(own),
            "单段无点号设备名与完整路径精确匹配时可扣除本设备连接，原始位置仍可查看");
        return plan;
    }

    private static async Task CheckApprovedChannels(XDocument panel, EngineApiClient api, ContractTransport wire)
    {
        const string route = "GET /api/bindings/b/runs";
        const string history = """
            {"ok":true,"runs":[{"run_id":"group","binding_id":"b","status":"planned","trigger":"manual",
             "policy":"option_a","started_at":"t","plan":{"run_id":"group","binding_id":"b","generated_at":"t",
             "policy":"option_a","summary":{"total_items":1,"auto_apply_count":1,"require_confirm_count":0},
             "items":[{"item_id":"diff_001","action":"DELETE","cleanup_mode":"delete_channel_and_variable",
                       "hmi_var_name":"共享温度","hmi_var_id":37,"execution_tier":"auto_apply","hmi_references":[],
                       "approved_channel_paths":["A.Blocks.DB.X","A.Blocks.DB.Y"]}]}}]}
            """;
        wire.Expect(route, history);
        var plan = Display.Remaining((await api.GetRunsAsync("b")).Single())
            ?? throw new InvalidOperationException("未读取到共享通道计划");
        var ui = new ReviewProbe();
        var view = ui.Present(plan, new BindingInfo { BindingId = "b" }, true);
        var details = Named(panel, "ChannelDetails");
        var summary = Column(Named(panel, "ItemsGrid"), "PLC 变量").Descendants()
            .Single(x => (string?)x.Attribute("Text") == "{Binding ShortSummary}");
        var approval = Bound<string>(details, "Text", ui.Detail);
        Require(approval.Contains("全部关联通道 未提供通道清单") && approval.Contains("获批通道路径 A.Blocks.DB.X、A.Blocks.DB.Y") &&
            Bound<string>(summary, "Text", ui.Detail).Contains("获批 2 条") &&
            Bound<string>(Named(panel, "RowCheck"), "ToolTip", ui.Detail).Contains(approval),
            "历史计划仅提供获批路径时，审核行、悬停提示和展开详情明确授权范围");
        var subset = JsonNode.Parse(history)!;
        var rawItem = subset["runs"]![0]!["plan"]!["items"]![0]!;
        rawItem["bound_channels"] = new JsonArray("通道甲", "通道乙");
        rawItem["approved_channel_paths"] = new JsonArray("通道甲");
        wire.Expect(route, subset.ToJsonString());
        var partial = new ReviewRow((await api.GetRunsAsync("b")).Single().Plan!.Items.Single(), true, false);
        Require(Bound<string>(details, "Text", partial) == "全部关联通道 通道甲、通道乙 · 获批通道路径 通道甲" &&
            Bound<string>(summary, "Text", partial).Contains("关联 2 条 · 获批 1 条"),
            "同时有两份清单时逐一显示，不把全部关联通道列为获批");

        var request = ReviewRow.Request(plan.RunId, [ui.Detail], true);
        int previous = wire.Count;
        wire.Expect("GET /api/bindings", """{"ok":true,"bindings":[{"binding_id":"b","real_write_supported":true}]}""");
        wire.Expect(route, history.Replace("A.Blocks.DB.Y", "A.Blocks.DB.Z"));
        try { await ReviewWorkflow.ApplyAsync(api, ui, view, plan, request, default, new ReviewHistory()); }
        catch (InvalidOperationException ex) when (ex.Message.Contains("获批通道路径"))
        {
            Require(wire.Count == previous + 2 && Bound<string>(details, "Text", ui.Detail).Contains("A.Blocks.DB.Z"),
                "同一记录的获批路径变化时刷新详情，在提交检查请求前中止");
            return;
        }
        throw new InvalidOperationException("获批路径已变更，不能沿用原勾选提交。");
    }

    private static async Task CheckRestorePath(XDocument main, EngineApiClient api, ContractTransport wire)
    {
        var grid = Named(main, "Backups");
        var snapshot = new SnapshotRow(new BackupInfo("s", "b", @"C:\Plant\Line\source.mcs",
            @"C:\Vault\copy.mcs", new string('a', 64), "t"));
        string source = Bound<string>(Column(grid, "工程文件"), "Binding", snapshot);
        string digest = Bound<string>(Column(grid, "文件校验码"), "Binding", snapshot);
        string id = Bound<string>(Column(grid, "备份号"), "Binding", snapshot);
        Require(source == snapshot.Backup.SourcePath && digest == snapshot.Backup.SourceSha256 &&
            id == snapshot.Backup.BackupId, "备份列表显示待确认的源文件、校验码和编号");
        var confirmed = snapshot.Backup with { SourcePath = EngineApiClient.NormalizeFilePath(source)
            ?? throw new InvalidOperationException("无法确认列表中的源文件路径") };
        async Task<RollbackResult> Verify(string? path, bool force = false)
        {
            var reply = new JsonObject { ["ok"] = true, ["backup_id"] = id, ["sha256"] = digest };
            if (path != null) reply["restored_path"] = path;
            wire.Expect("POST /api/bindings/b/rollback/s", reply.ToJsonString(),
                force ? """{"force":true,"confirm_backup_id":"s"}""" : "{}");
            var receipt = await api.RollbackAsync(confirmed.BindingId, confirmed.BackupId, force, default);
            EngineApiClient.VerifyRestore(confirmed, receipt);
            return receipt;
        }

        var forced = await Verify(confirmed.SourcePath, force: true);
        Require(forced.BackupId == id, "强制恢复仅授权列表中选中并确认的备份号");
        var restored = await Verify("c:/plant/Line/./source.mcs");
        Require(confirmed.SourcePath.Equals(restored.RestoredPath, StringComparison.OrdinalIgnoreCase),
            "等价路径规范化后与确认位置一致");
        foreach (bool force in new[] { false, true })
        foreach (var path in new string?[] { @"C:\Other\Line\source.mcs", "source.mcs", null })
        {
            try { await Verify(path, force); }
            catch (Exception ex) when (ex is InvalidOperationException or JsonException)
            {
                string hint = Display.FriendlyError(ex.Message);
                Require(hint.Contains("待核实") && hint.Contains("路径"), "异路径或无效路径必须提示恢复路径待核实");
                continue;
            }
            throw new InvalidOperationException($"同摘要但路径不符或缺失不得报告恢复成功 {path}");
        }
    }
}
