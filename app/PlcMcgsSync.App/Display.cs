using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace PlcMcgsSync.App;

internal static class Display
{
    internal static string VersionSummary(string release, HealthInfo? health) =>
        $"桌面发行版 v{release}    ·    引擎接口版本 " +
        (string.IsNullOrWhiteSpace(health?.Version) ? "未获取" : health.Version);

    public const string OrphanAction = "ORPHAN_HMI_VARIABLE";
    public const string OrphanLabel = "清理多余变量";
    public const string CleanupDescription = "同时删除设备通道和触摸屏变量";
    public static bool IsCleanup(string? action) => action is OrphanAction or "DELETE" or "VISIBILITY_REVOKED";

    public static string PlcName(string path)
    {
        if (string.IsNullOrEmpty(path)) return "";
        var branch = Regex.Match(path, @"\.(Tags|Blocks)\.", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
        if (branch.Success && branch.Groups[1].Value.Equals("tags", StringComparison.OrdinalIgnoreCase))
        {
            var table = path[(branch.Index + branch.Length)..];
            var prefix = Regex.Match(table, @"^(?:""(?:[^""]|"""")+""|[^.]+)\.");
            if (prefix.Success && prefix.Length < table.Length) path = table[prefix.Length..];
        }
        var result = new StringBuilder(path.Length);
        bool separator = false;
        foreach (var rune in path.TrimEnd(']', ')', '）').EnumerateRunes())
        {
            bool legal = rune.Value == '_' || Rune.IsLetterOrDigit(rune);
            if (legal) result.Append(rune.ToString());
            else if (!separator) result.Append('_');
            separator = !legal;
        }
        return result.ToString();
    }

    public static string ReferenceTarget(DiffItem item) => item.Action == OrphanAction
        ? $"{OrphanLabel}   ·   {item.HmiVarName}" : $"{item.SymbolicPath}   /   {item.HmiVarName}";
    public static string Time(string? value) => DateTimeOffset.TryParse(value, out var timestamp)
        ? timestamp.ToLocalTime().ToString("yyyy-MM-dd HH:mm:ss") : value ?? "—";

    public static string SingleLine(string? text) => string.IsNullOrWhiteSpace(text) ? "" :
        string.Join(" ", text.Split(['\r', '\n', '\v', '\f', '\u0085', '\u2028', '\u2029'],
            StringSplitOptions.TrimEntries | StringSplitOptions.RemoveEmptyEntries));

    // Older engines appended scan coverage warnings to otherwise useful change reasons.
    // Remove the known boilerplate only. In particular, preserve channel protection errors.
    private static readonly Regex LegacyCoverage = new(
        @"(?:(?:HMI\s*)?引用扫描(?:结果)?(?:不完整|未完成)|存在未覆盖区域|缺少完整的?(?:\s*HMI\s*)?引用(?:记录|扫描结果))" +
        @"(?:[，,、；;。\s（(]*(?:存在未覆盖区域|无法安全删除|暂不允许执行|需人工确认)[）)]?)*",
        RegexOptions.CultureInvariant);

    internal static string ReviewReason(string? reason)
    {
        if (string.IsNullOrWhiteSpace(reason)) return "";
        if (!LegacyCoverage.IsMatch(reason)) return reason;
        return LegacyCoverage.Replace(reason, "").Trim(' ', '，', ',', '。', '；', ';', '·', '\r', '\n');
    }

    // Legacy services can still send their own captions, even to a new desktop client.
    // Translate prose only. Never use this output for validation, addresses or API requests.
    private static readonly (string Old, string Plain)[] ServiceTerms =
    [
        ("已采纳基线", "已记录已有变量"), ("采纳存量基线", "识别已有变量"), ("采纳基线", "识别已有变量"), ("存量基线", "已有变量记录"),
        ("建立基线", "记录已有变量"), ("基线", "已有变量记录"), ("已采纳", "已记录"), ("存量变量", "已有变量"), ("方案 A", "自动同步"), ("方案 B", "手动确认"),
        ("方案A", "自动同步"), ("方案B", "手动确认"), ("option_a", "自动同步"), ("option_b", "手动确认"),
        ("一键扫描并同步", "立即同步"), ("仅扫描 Diff", "仅对比查看"), ("Diff 差异审核", "变量对比"),
        ("差异审核", "变量对比"), ("Diff", "对比结果"), ("重新扫描差异", "重新对比变量"),
        ("扫描差异", "对比变量"), ("扫描完成", "对比完成"), ("重新扫描", "重新对比"), ("再扫描", "再对比"),
        ("个 DB", "个数据块"), ("个 UDT", "个自定义类型"),
        ("自动（在线优先）", "自动模式"), ("在线热写", "在线同步"), ("离线安全写入", "离线写入"),
        ("在线同步 · F4 已验证", "在线同步 · 已编译检查"), ("在线同步 · F4 未验证", "在线同步 · 待检查"),
        ("待原厂 F4", "需打开软件检查"), ("原厂 F4", "编译检查"), ("F4 未验证", "待检查"),
        ("F4 已验证", "已编译检查"), ("原厂", "组态软件"), ("写入预检", "写入前检查"),
        ("只读比对", "仅查看对比"), ("导出变更表", "导出对比结果"), ("真实写入", "写入工程"),
        ("孤儿变量清理", OrphanLabel), ("孤儿清理", OrphanLabel), ("孤儿变量", "多余变量"),
        ("撤销可见性", "PLC 取消外部访问"), ("撤回外部可见", "PLC 取消外部访问"),
        ("级联改名", "同步修改触摸屏变量名"), ("保留旧别名", "保留触摸屏原名"),
        ("别名已锁定", "名称已锁定"), ("别名已锁", "名称已锁定"), ("别名", "触摸屏变量名"),
        ("实时数据库变量", "触摸屏变量"), ("实时库变量", "触摸屏变量"), ("实时库名", "触摸屏变量名"),
        ("既有", "已有"), (" UTF-16LE", ""), ("无业务引用", "画面未用到"), ("无引用", "画面未用到"),
        ("画面/策略引用", "画面或脚本正在使用"), ("业务引用", "画面或脚本使用情况"),
        ("西门子 S7Plus 符号驱动 (1200/1500)", "西门子 S7Plus（1200/1500）"),
        ("汇川 Inovance FreeTag 符号驱动", "汇川 Inovance FreeTag"), ("西门子 S7 TCP 绝对地址驱动", "西门子 S7 TCP"),
        ("符号寻址", "按变量名通信"), ("绝对寻址", "按地址通信"), ("寻址方式", "通信方式"),
        ("PLCopen XML", "PLC 变量文件（XML）"), ("工程快照", "自动备份"), ("快照", "备份"),
        ("一键回滚", "恢复到此备份"), ("回滚", "恢复"), ("运行编号", "记录号"),
        ("SHA-256 摘要", "文件校验码"), ("SHA-256", "文件校验码"), ("ObjData", "触摸屏变量表"),
        ("WndDevice", "触摸屏设备设置"), ("工程绑定", "同步工程"), ("绑定名称", "工程名称"),
        ("绑定编号", "工程编号"), ("刷新绑定", "刷新工程列表"), ("同步引擎", "本地服务"),
        ("引擎", "本地服务"), ("台账", "同步记录"), ("回执", "结果"), ("静默同步", "自动同步"),
        ("已绑定的工程", "同步工程"), ("该绑定", "此工程"), ("绑定已移除", "工程已移除"),
        ("读写方向策略", "读写权限设置"), ("同步策略", "同步方式"), ("执行模式", "写入方式"),
        ("符号树", "变量名列表"), ("自动应用", "自动同步"), ("手动应用", "手动同步"),
        ("auto_synced", "已自动同步"), ("confirm_required", "需要手动确认"), ("watch_error", "自动监控出错")
    ];
    private static readonly Regex HttpPrefix = new(@"^\s*HTTP\s+(\d{3})\s*[·:：-]?\s*", RegexOptions.IgnoreCase);
    private static readonly Regex RefCount = new(@"有\s*(\d+)\s*处(?:画面/策略|业务)?引用");
    private static readonly Regex Abbreviations = new(@"(?<![a-zA-Z0-9_.])(DB|UDT|HMI|F4)(?![a-zA-Z0-9_.])");

    internal static Uri EngineEndpoint { get; set; } = new(EngineApiClient.DefaultUrl);

    internal static string Friendly(string? text)
    {
        if (string.IsNullOrWhiteSpace(text)) return "";
        // A comment/reason may start with a space, tab or spreadsheet formula prefix.
        var message = text;
        var http = HttpPrefix.Match(message);
        if (http.Success) message = message[http.Length..].Trim();
        if (message.StartsWith('{'))
        {
            // Some versions return a structured error instead of a single sentence.
            try
            {
                using var json = JsonDocument.Parse(message);
                foreach (var key in new[] { "message", "reason", "detail", "error", "code" })
                    if (json.RootElement.TryGetProperty(key, out var value) && value.ValueKind == JsonValueKind.String)
                    {
                        message = value.GetString()!;
                        break;
                    }
            }
            catch (JsonException) { }
        }
        if (message.Contains("database is locked", StringComparison.OrdinalIgnoreCase))
            return "同步记录正在使用中，请稍后重试。";
        if (message.Contains("PROJECT_UNSAVED", StringComparison.Ordinal))
            return "请先在 PLC 软件中保存工程，再重新对比。";
        if (message.Contains("CPU_NOT_FOUND", StringComparison.Ordinal))
            return "找不到指定的 CPU，请检查工程和 CPU 名称。";
        if (message.Contains("PROJECT_NOT_FOUND", StringComparison.Ordinal))
            return "找不到工程文件，请检查工程路径。";
        if (message.Contains("EXPORT_FAILED", StringComparison.Ordinal))
            return "无法导出 PLC 变量，请检查工程后重试。";
        // A service response can include a downstream endpoint (e.g. iFA).
        // Only a transport error for our endpoint indicates a lost engine connection.
        bool local = !http.Success && Regex.IsMatch(message,
            $@"(?<![\w.]){Regex.Escape(EngineEndpoint.Host)}:{EngineEndpoint.Port}(?!\d)", RegexOptions.IgnoreCase);
        if (local && (message.Contains("refused", StringComparison.OrdinalIgnoreCase)
                || message.Contains("failed to connect", StringComparison.OrdinalIgnoreCase)
                || message.Contains("拒绝", StringComparison.OrdinalIgnoreCase)))
            return "无法连接本地服务，请点击「重新连接」。";
        if (local && message.Contains("timed out", StringComparison.OrdinalIgnoreCase))
            return "等待本地服务超时，请检查连接后重试。";
        if (message.Contains("SQLite", StringComparison.OrdinalIgnoreCase) ||
            message.Contains("sqlite3.", StringComparison.OrdinalIgnoreCase))
            return "无法读写同步记录，请检查文件是否被占用或没有访问权限。";
        if (message.StartsWith('{') || message.Contains("Traceback (most recent call last)") ||
            message.Contains("System.Text.Json") || message.Contains("BytePositionInLine"))
            return "本地服务未能提供完整结果，请查看诊断信息。";

        message = RefCount.Replace(ReviewReason(message), "画面或脚本用到 $1 处");
        foreach (var (old, plain) in ServiceTerms)
            message = message.Replace(old, plain, StringComparison.Ordinal);
        message = Abbreviations.Replace(message, m => m.Value switch
        {
            "DB" => "数据块", "UDT" => "自定义类型", "HMI" => "触摸屏", _ => "编译检查"
        });
        if (message.Any(c => c is >= '\u3400' and <= '\u9fff')) return message;
        if (message.Contains("is denied", StringComparison.OrdinalIgnoreCase) ||
            message.Contains("permission denied", StringComparison.OrdinalIgnoreCase))
            return $"没有访问权限，请检查文件是否允许读写。{message}";
        if (!http.Success && !message.Contains("Exception") && !message.Contains("Error:")) return message;
        var summary = http.Groups[1].Value switch
        {
            "400" or "422" => "请检查工程设置后重试。",
            "401" or "403" => "没有操作权限，请检查访问权限。",
            "404" => "找不到所选内容，请刷新工程列表后重试。",
            "409" => "当前状态不允许此操作，请刷新后重试。",
            "408" or "504" => "等待本地服务超时，请稍后重试。",
            "502" or "503" => "本地服务暂时不可用，请重新连接。",
            _ => "操作未完成，请查看诊断信息。"
        };
        return message.Length == 0 ? summary : $"{summary} {message}";
    }

    // Only exceptions get a fallback. Keep original comments and variable names intact.
    internal static string FriendlyError(string? raw)
    {
        var text = Friendly(raw);
        if (text.Contains("being used by another process", StringComparison.OrdinalIgnoreCase))
            return $"文件已被其他程序占用，请关闭那里的文件后再试。{text}";
        if (text.Contains("could not find", StringComparison.OrdinalIgnoreCase) ||
            text.Contains("no such file", StringComparison.OrdinalIgnoreCase))
            return $"找不到文件或文件夹，请检查文件位置。{text}";
        if (text.Contains("not enough space", StringComparison.OrdinalIgnoreCase))
            return $"磁盘空间不足，请清理后再试。{text}";
        return string.IsNullOrWhiteSpace(text) ? "操作未完成，请查看诊断信息。" : text;
    }

    // Structured locations use "page=… / control=…". Keep users' own names verbatim.
    internal static string ReferenceLocation(string location)
    {
        if (!location.Contains('=')) return location;
        return string.Join(" / ", location.Split(" / ").Select(part =>
        {
            int separator = part.IndexOf('=');
            if (separator < 1) return part;
            var label = part[..separator] switch
            {
                "page" or "screen" or "window" or "window_name" or "page_name" => "画面",
                "control" or "component" or "object" or "object_name" => "控件",
                "script" or "strategy" => "脚本", "curve" or "trend" => "曲线",
                "property" or "field" => "属性", "path" or "location" => "位置",
                "name" => "名称", "type" or "kind" => "类型", _ => ""
            };
            return label.Length == 0 ? part : $"{label} {part[(separator + 1)..]}";
        }));
    }

    // Events can arrive in multiple pages after a reconnect. An ID alone cannot
    // distinguish a replayed failure from a fresh alert on the current connection.
    public static bool IsLiveEvent(EngineEvent evt, DateTimeOffset connectedAt, DateTimeOffset now) =>
        DateTimeOffset.TryParse(evt.CreatedAt, CultureInfo.InvariantCulture, DateTimeStyles.AssumeUniversal, out var at)
        && at >= connectedAt && at <= now && now - at <= TimeSpan.FromMinutes(1);

    public static string Policy(string value) => value switch
    {
        "option_a" => "自动同步", "option_b" => "手动确认", _ => "未指定"
    };
    public static bool Pending(RunInfo run) => run.Status is "planned" or "pending_confirmation" or "partial";

    public static SyncPlan? Remaining(RunInfo run)
    {
        if (run.Plan == null || !Pending(run) || run.AppliedIds is not { Length: > 0 }) return run.Plan;
        return WithoutApplied(run.Plan, run.AppliedIds);
    }

    public static SyncPlan WithoutApplied(SyncPlan plan, IEnumerable<string> appliedIds)
    {
        var done = appliedIds.ToHashSet(StringComparer.Ordinal);
        return WithItems(plan, plan.Items.Where(x => !done.Contains(x.ItemId)).ToArray());
    }

    internal static SyncPlan WithItems(SyncPlan plan, DiffItem[] items)
    {
        var safe = items.Count(i => new ReviewRow(i, false, plan.Policy == "option_b").Safe);
        return plan with { Items = items, Summary = new(items.Length, safe, items.Length - safe,
            items.GroupBy(i => i.Action).ToDictionary(g => g.Key, g => g.Count())) };
    }
}

internal sealed class BindingRow(BindingInfo binding, bool watching)
{
    public BindingInfo Binding { get; } = binding;
    public bool Watching { get; } = watching;
    public ExecutionBadge Badge { get; } = ExecutionBadge.ForBinding(binding);
    public string Id => Binding.BindingId!;
    public string Platform => Binding.PlcPlatform switch
    {
        "tia_portal" => "西门子博图", "inovance_ifa" => "汇川 iFA Evolution",
        "tabular_plc" => "通用 PLC 变量表", "codesys_plcopen" => "CODESYS 变量文件（XML）", _ => "其他 PLC"
    };
    public string Plc => Platform + "   ·   " + (string.IsNullOrWhiteSpace(Binding.PlcCpu) ? "自动识别" : Binding.PlcCpu) +
        (PlatformOptions.HasRawRoot(Binding) ? "   ·   已导出的变量文件" : "");
    public string Hmi => (Binding.HmiPlatform == "mcgs_stu" ? "McgsStu" : "McgsPro") + "   ·   " +
        (DriverSelection.PathOf(Binding) is { Length: > 1 } path ? string.Join(" / ", path)
            : string.IsNullOrEmpty(Binding.HmiDevice) ? "自动匹配" : Binding.HmiDevice);
    public DriverCompatibility DriverStatus { get; } = ExecutionBadge.Compatibility(binding);
    public string Driver => DriverStatus.ResolvedDriver switch
    {
        "siemens_s7plus" => "西门子 S7Plus",
        "inovance_freetag" => "汇川 FreeTag",
        "siemens_s7_tcp" => "西门子 S7 TCP",
        "siemens_smart200" => "S7-200 SMART",
        _ => DriverCatalog.Label(DriverStatus.ResolvedDriver)
    };
    public string DriverHint => (Binding.HmiDriver == "auto" ? "自动匹配" : "指定驱动")
        + (DriverSelection.Row(Binding) is { Length: > 0 } row ? $" · 第 {row} 行" : "");
    public string DriverDetail => $"{DriverCatalog.Label(DriverStatus.ResolvedDriver)}\n{Display.Friendly(DriverStatus.Reason)}";
    public string Policy => Display.Policy(Binding.SyncPolicy);
    public string State => Watching ? "监控中" : "已停止";
    public string Direction => Binding.PlcPlatform switch
    {
        "tia_portal" when DriverStatus.ResolvedDriver == "siemens_s7plus" =>
            Binding.S7PlusDirectionPolicy == "native" ? "全部可读写（默认）" : "按 PLC 权限",
        "inovance_ifa" => PlatformOptions.IsOpenApi(Binding.PlcPlatform, Binding.PlcFilter) ? "从软件读取" : "从工程文件读取",
        "tabular_plc" => "表格导入", "codesys_plcopen" => "从变量文件导入", _ => "—"
    };
}

internal sealed record RunRow(RunInfo Run, string? ReviewNote = null)
{
    public ExecutionBadge Badge => ExecutionBadge.From(Run.Plan == null ? Run : ExecutionBadge.WithEvidence(Run.Plan, Run));
    public string Time => Display.Time(Run.StartedAt);
    public string Policy => Display.Policy(Run.Policy);
    public string Trigger => Run.Trigger switch { "manual" => "手动", "watch" or "watcher" => "监控", "rollback" => "恢复", "baseline" or "adopt_baseline" => "识别", _ => "其他" };
    public string Summary => (Run.Summary ?? Run.Plan?.Summary) is { } s ? $"共 {s.TotalItems} 项 / 待处理 {s.RequireConfirmCount} 项" : "—";
    public string State => Run.Status switch
    {
        "planned" => "已对比", "applied" => "已同步", "partial" => "部分同步", "pending_confirmation" => "待处理",
        "baseline_adopted" => "已识别已有变量",
        "dry_run" => "写入前检查", "scanning" => "对比中", "failed" => "失败", "restored" or "rolled_back" => "已恢复",
        "superseded" => "已过期", "no_changes" or "unchanged" => "无变更", "auto_synced" => "已自动同步",
        "running" => "处理中", "cancelled" or "canceled" => "已取消", "skipped" => "已跳过", _ => "状态未知"
    };
    public string Note
    {
        get
        {
            var saved = !string.IsNullOrEmpty(Run.ErrorMessage) ? Display.FriendlyError(Run.ErrorMessage) : Run.BackupId;
            if (ReviewNote == null) return saved ?? "—";
            return string.IsNullOrEmpty(saved) ? ReviewNote : $"{saved} · {ReviewNote}";
        }
    }
}
internal sealed record SnapshotRow(BackupInfo Backup, string? RestoreNote = null)
{
    public string Time => Display.Time(Backup.CreatedAt);
    public string Restored => Display.Time(Backup.RestoredAt);
}
