using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net;
using System.Text;

namespace PlcMcgsSync.App;

/// <summary>Export the plan as reviewed, independently of selection, filtering and execution.</summary>
public static class PlanReportExporter
{
    private const string ApprovedHeader = "获批通道路径";

    private static readonly string[] SummaryHeaders =
        ["记录号", "工程编号", "生成时间", "同步方式", "写入方式", "变更总数", "可自动同步", "需手动选择", "已拦截", "变更统计", "画面或脚本正在使用"];

    private static readonly string[] DetailHeaders =
    [
        "处理方式", "修改内容", "具体操作", "旧 PLC 路径", "新 PLC 路径", "触摸屏变量名", "名称状态",
        "旧类型", "新类型", "旧注释", "新注释", "旧权限", "新权限", "改名可能性",
        "画面使用情况", "是否拦截", "拦截原因", "变更原因", "原同步建议", "变更编号", "同步说明", "关联设备通道", "本设备连接"
    ];

    private sealed class Report
    {
        public ReviewRow[] Rows { get; }
        public string[] Summary { get; }
        private readonly bool _readOnly;

        public string Group(ReviewRow row) => _readOnly && !row.Blocked ? "仅查看对比（暂不支持写入）" : row.Group;

        public Report(SyncPlan plan, IReadOnlyDictionary<string, string>? renameModes)
        {
            ArgumentNullException.ThrowIfNull(plan);
            var executionMode = ExecutionBadge.ModeOf(plan);
            _readOnly = ExecutionBadge.IsReadOnly(plan);
            Rows = plan.Items.Select(item =>
            {
                var row = new ReviewRow(item, !_readOnly, plan.Policy == "option_b", executionMode);
                // Preserve explicit choices even for unchecked or filtered rows.
                if (row.Rename && !item.AliasLocked && renameModes != null &&
                    renameModes.TryGetValue(item.ItemId, out var mode) && mode is "cascade_rename" or "keep_hmi_alias")
                    row.RenameMode = mode;
                return row;
            }).ToArray();
            var policy = plan.Policy is "option_a" or "option_b" ? Display.Policy(plan.Policy) : "未指定";
            // Count the actual exported items, including when viewing only outstanding changes.
            var safe = Rows.Count(row => row.Safe && row.Available);
            var actions = Rows.GroupBy(r => r.ActionName).Select(g => $"{g.Key} {g.Count()}");
            Summary =
            [
                plan.RunId, plan.BindingId, plan.GeneratedAt, policy, ExecutionBadge.From(plan).Label,
                Rows.Length.ToString(), safe.ToString(),
                Rows.Count(r => r.Available && !r.Safe).ToString(), Rows.Count(r => r.Blocked).ToString(),
                Rows.Length == 0 ? "无变更" : string.Join("、", actions), Rows.Count(r => r.HasReferences).ToString()
            ];
        }
    }

    // An orphan identifies an HMI variable. Only an explicit historical PLC path is evidence of a binding.
    private static string? OldPath(DiffItem item) => item.OldSymbolicPath ??
        (item.Action is "ADD" or "RENAME_CANDIDATE" or "ORPHAN_HMI_VARIABLE" ? null : item.SymbolicPath);
    private static string? NewPath(DiffItem item) =>
        item.Action is "DELETE" or "ORPHAN_HMI_VARIABLE" ? null : item.SymbolicPath;
    private static string Confidence(ReviewRow row) =>
        row.Rename ? row.Item.Confidence.ToString("0.##%", CultureInfo.InvariantCulture) : "";

    private static string OriginalAdvice(DiffItem item) => item.ExecutionTier switch
    {
        "auto_apply" => "自动同步", "require_confirm" => "手动确认", _ => "未指定"
    };

    // Keep the existing CSV column order, with a readable description in the old action-code slot.
    private static string Operation(ReviewRow row) => row.Item.Action switch
    {
        "ADD" => "在触摸屏工程中添加变量",
        "UPDATE_METADATA" => "更新触摸屏变量的注释",
        "UPDATE_ACCESS" => "更新触摸屏变量的读写权限",
        "RENAME_CANDIDATE" => row.RenameDescription,
        "UPDATE_TYPE" => "修改触摸屏变量的类型",
        "CONFLICT_HMI_DRIFT" => "检查触摸屏变量和通道设置",
        _ when row.Cleanup => row.CleanupSummary,
        _ => row.ShortSummary
    };

    private static string ExecutionNote(ReviewRow row) =>
        row.NamingConflict ? "变量名冲突，请检查触摸屏变量名" :
        row.Blocked ? "已拦截，不能同步" :
        !row.Available ? "仅查看对比（暂不支持写入）" :
        row.Cleanup ? row.CleanupSummary :
        row.Rename ? row.RenameDescription : "";

    // A naming or device conflict is not evidence of a business reference.
    private static string References(ReviewRow row) => row.Item switch
    {
        { HmiReferences.Length: > 0 } => row.ReferenceImpact,
        { HmiReferences: [] } => "画面未用到",
        _ => row.NeedsCheck ? "未提供画面使用情况" : ""
    };

    public static void ExportCsv(SyncPlan plan, string path) => ExportCsv(plan, path, null);

    public static void ExportCsv(SyncPlan plan, string path, IReadOnlyDictionary<string, string>? renameModes)
    {
        var report = new Report(plan, renameModes);
        WriteFile(path, true, writer =>
        {
            // One rectangular table allows Excel filters and keeps context on copied rows.
            void Line(params string?[] cells) => writer.WriteLine(string.Join(",", cells.Select(Csv)));
            // Append the new field without shifting existing column positions.
            Line([.. DetailHeaders, .. SummaryHeaders, ApprovedHeader]);
            if (report.Rows.Length == 0)
                Line(["无变更", .. new string?[DetailHeaders.Length - 1], .. report.Summary, ""]);
            foreach (var row in report.Rows)
            {
                var i = row.Item;
                Line([
                    report.Group(row), row.ActionName, Operation(row), OldPath(i), NewPath(i), i.HmiVarName, row.Alias,
                    i.OldType, i.NewType, i.OldComment, i.NewComment, ReviewRow.Access(i.OldAccess), ReviewRow.Access(i.NewAccess), Confidence(row),
                    References(row), row.Blocked ? "是" : "否", row.Blocked ? row.BlockReason : "", row.ChangeReason,
                    OriginalAdvice(i), i.ItemId, ExecutionNote(row), row.BoundChannelText, row.OwnDevicePath,
                    .. report.Summary, row.ApprovedChannelText
                ]);
            }
        });
    }

    private static string Csv(string? field)
    {
        var value = field ?? "";
        // Quoting protects delimiters but does not stop Excel from executing a formula.
        foreach (var c in value)
        {
            if (c is '=' or '+' or '-' or '@' or '＝' or '＋' or '－' or '＠' || char.IsControl(c))
                value = "'" + value;
            else if (char.IsWhiteSpace(c) || char.GetUnicodeCategory(c) == UnicodeCategory.Format)
                continue;
            break;
        }
        return "\"" + value.Replace("\"", "\"\"") + "\"";
    }

    public static void ExportMarkdown(SyncPlan plan, string path) => ExportMarkdown(plan, path, null);

    public static void ExportMarkdown(SyncPlan plan, string path, IReadOnlyDictionary<string, string>? renameModes)
    {
        var report = new Report(plan, renameModes);
        WriteFile(path, false, writer =>
        {
            void Line(params string?[] cells) => writer.WriteLine("| " + string.Join(" | ", cells.Select(Markdown)) + " |");
            void Header(params string[] columns)
            {
                Line(columns);
                Line(Enumerable.Repeat("---", columns.Length).ToArray());
            }

            writer.WriteLine("# PLC 与触摸屏变量对比结果");
            writer.WriteLine();
            Header(SummaryHeaders[..5]);
            Line(report.Summary[..5]);
            writer.WriteLine();
            Header(SummaryHeaders[5..]);
            Line(report.Summary[5..]);

            foreach (var group in report.Rows.GroupBy(report.Group))
            {
                writer.WriteLine();
                writer.WriteLine($"## {Markdown(group.Key)}（{group.Count()} 项）");
                writer.WriteLine();
                Header("修改内容", "旧 PLC 路径", "新 PLC 路径", "触摸屏变量名", "同步说明", "名称状态", "类型变化", "权限变化",
                    "注释变化", "关联设备通道", ApprovedHeader, "画面使用情况", "本设备连接", "拦截原因", "变更原因", "原同步建议", "变更编号");
                foreach (var row in group)
                {
                    var i = row.Item;
                    var action = row.Rename ? $"{row.ActionName}（{Confidence(row)}）" : row.ActionName;
                    Line(action, OldPath(i), NewPath(i), i.HmiVarName, ExecutionNote(row), row.Alias, Change(i.OldType, i.NewType),
                        Change(ReviewRow.Access(i.OldAccess), ReviewRow.Access(i.NewAccess)), Change(i.OldComment, i.NewComment),
                        row.BoundChannelText, row.ApprovedChannelText, References(row), row.OwnDevicePath,
                        row.Blocked ? row.BlockReason : null, row.ChangeReason, OriginalAdvice(i), i.ItemId);
                }
            }
        });
    }

    private static string Change(string? before, string? after) =>
        before == after ? before ?? "—" : $"{Text(before)} → {Text(after)}";

    private static string Text(string? s) => string.IsNullOrEmpty(s) ? "—" : s;

    private static string Markdown(string? value) => WebUtility.HtmlEncode(Text(value))
        .Replace("\\", "\\\\").Replace("|", "\\|").Replace("[", "\\[").Replace("]", "\\]")
        .Replace("*", "\\*").Replace("~", "\\~").Replace("\u0060", "\\\u0060")
        .ReplaceLineEndings("<br>");

    internal static void ExportNames(string path, System.Text.Json.Nodes.JsonArray names) =>
        WriteFile(path, false, writer => writer.Write(names.ToJsonString(new System.Text.Json.JsonSerializerOptions
        {
            WriteIndented = true, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping
        })));

    private static void WriteFile(string path, bool bom, Action<TextWriter> write)
    {
        var destination = Path.GetFullPath(path);
        var temp = Path.Combine(Path.GetDirectoryName(destination)!, Path.GetRandomFileName());
        var stream = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None);
        try
        {
            using (stream)
            using (var writer = new StreamWriter(stream, new UTF8Encoding(bom, true)) { NewLine = "\r\n" })
                write(writer);
            AtomicFile.Replace(temp, destination);
        }
        catch
        {
            File.Delete(temp);
            throw;
        }
    }
}
