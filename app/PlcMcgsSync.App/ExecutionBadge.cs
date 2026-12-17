using System;

namespace PlcMcgsSync.App;

// The binding expresses intent. A completed operation must supply its own route and F4 evidence.
public sealed record ExecutionBadge(string Label, string Background, string Foreground, string Detail)
{
    private static ExecutionBadge Warning(string label, string detail) => new(label, "#FFF0CC", "#8A4800", detail);
    private static ExecutionBadge Neutral(string label, string detail) => new(label, "#EAF0F5", "#43566B", detail);
    private static ExecutionBadge ReadOnly => Warning("仅查看对比（暂不支持写入）", "此驱动可用于对比变量和导出对比结果，不能修改触摸屏工程。");

    // Only binding configuration gets this legacy migration. An old run is not proof of a real write.
    public static string NormalizeMode(string? mode) => mode?.Trim().ToLowerInvariant() switch
    {
        null or "" or "simulation" => "auto",
        "auto" or "online" or "offline" or "online_stu" or "offline_mcs" or "online_pro" or "offline_mcp"
            => mode.Trim().ToLowerInvariant(),
        _ => mode.Trim() // A future engine may use a case-sensitive mode ID.
    };

    public static string ForPlatform(string? mode, string hmiPlatform) =>
        (NormalizeMode(mode), hmiPlatform) switch
        {
            ("online" or "online_stu" or "online_pro", "mcgs_stu") => "online_stu",
            ("online" or "online_stu" or "online_pro", "mcgs_pro") => "online_pro",
            ("offline" or "offline_mcs" or "offline_mcp", "mcgs_stu") => "offline_mcs",
            ("offline" or "offline_mcs" or "offline_mcp", "mcgs_pro") => "offline_mcp",
            _ => NormalizeMode(mode)
        };

    internal static DriverCompatibility Compatibility(BindingInfo binding)
    {
        var hint = DriverCatalog.Check(binding.PlcPlatform, binding.HmiPlatform,
            string.IsNullOrWhiteSpace(binding.ResolvedDriver) ? binding.HmiDriver : binding.ResolvedDriver, binding.HmiMode);
        return Capability(binding) is bool real ? hint with
        {
            RealWriteSupported = real, Severity = real ? "ok" : "warning",
            Reason = real ? "服务确认此配置支持写入。" : "服务确认此配置仅支持对比和导出。"
        } : hint;
    }

    private static bool ReadOnlyMode(string? mode) =>
        Clean(mode) is "read_only" or "compare_only" or "readonly" or "simulation" or "dry_run";

    // Distinguish an old response with no capability field from an explicit denial.
    internal static bool? Capability(ExecutionEvidence? source)
    {
        if (source == null) return null;
        if (source.RealWriteSupported == false || ReadOnlyMode(source.ExecutionMode) ||
            ReadOnlyMode(source is BindingInfo ? NormalizeMode(source.HmiMode) : source.HmiMode)) return false;
        var receipt = Capability(source.Receipt);
        return receipt == false ? false : source.RealWriteSupported ?? receipt;
    }

    public static bool CanWrite(BindingInfo binding, ExecutionEvidence? operation = null)
    {
        var configured = Capability(binding);
        var reported = Capability(operation);
        if (configured == false || reported == false) return false;
        return configured ?? reported ?? Compatibility(binding).RealWriteSupported;
    }

    public static bool IsReadOnly(SyncPlan plan) => Capability(plan) == false;

    public static ExecutionBadge ForBinding(BindingInfo binding)
    {
        var check = Compatibility(binding);
        if (!check.Compatible) return new("驱动不匹配", "#FEE9EB", "#A72532", Display.Friendly(check.Reason));
        if (!CanWrite(binding)) return ReadOnly;
        return NormalizeMode(binding.HmiMode) switch
        {
            "auto" => Neutral("自动模式", "触摸屏工程已打开时，直接在组态软件中同步并编译检查。未打开时，备份后写入工程文件。"),
            "online_stu" or "online_pro" => Neutral("在线同步", "请先在组态软件中打开触摸屏工程。同步后可在同步记录中查看编译检查结果。"),
            "offline_mcs" or "offline_mcp" => Neutral("离线写入", "请先关闭触摸屏工程。写入前会自动备份，写入后请打开组态软件编译检查。"),
            var mode => Neutral(mode, "服务提供的写入方式，请核对本次执行结果。")
        };
    }

    private static string? Clean(string? value) =>
        string.IsNullOrWhiteSpace(value) ? null : value.Trim().ToLowerInvariant();

    public static string? ModeOf(ExecutionEvidence? value)
    {
        if (value is BindingInfo binding) return NormalizeMode(binding.HmiMode);
        var outer = Clean(value?.ExecutionMode);
        var inner = Clean(value?.Receipt?.ExecutionMode);
        if (outer is not (null or "auto")) return outer;
        if (inner is not (null or "auto")) return inner;
        return Clean(value?.Receipt?.HmiMode) ?? Clean(value?.HmiMode) ?? outer ?? inner;
    }

    private static string? Route(string? mode) => mode switch
    {
        "online_stu_freetag" => "online_stu",
        "online_pro_freetag" => "online_pro",
        "offline_mcs_freetag" => "offline_mcs",
        "offline_mcp_freetag" => "offline_mcp",
        _ => mode
    };

    private static bool Known(string? mode) =>
        mode is "online_stu" or "online_pro" or "offline_mcs" or "offline_mcp";

    public static bool AcceptsMode(BindingInfo binding, ExecutionEvidence evidence)
    {
        if (!CanWrite(binding, evidence)) return false;
        var requested = Route(Clean(NormalizeMode(binding.HmiMode)));
        string? route = null;
        foreach (var value in new[] { evidence.HmiMode, evidence.ExecutionMode, evidence.Receipt?.HmiMode,
                     evidence.Receipt?.ExecutionMode })
        {
            var current = Route(Clean(value));
            // A new transport may resolve to a familiar native route or vice versa.
            // Only known contradictory routes prove the target or explicit mode changed.
            if (!Known(current)) continue;
            if (ForPlatform(current, binding.HmiPlatform) != current ||
                (Known(requested) && requested != current) || (route != null && route != current))
                return false;
            route = current;
        }
        return true;
    }

    internal static bool Failed(string? status) =>
        Clean(status) is "failed" or "error" or "rejected" or "cancelled" or "canceled";

    internal static bool Preview(string? status) => ReadOnlyMode(status) || Clean(status) == "preview";

    private static bool Unverified(ExecutionEvidence source)
    {
        var status = source switch { ApplyResult a => a.Status, RunInfo r => r.Status, _ => null };
        return Failed(status) || Preview(status);
    }

    public static ExecutionBadge From(ExecutionEvidence? source, ExecutionEvidence? context = null)
    {
        if (source is BindingInfo binding) return ForBinding(binding);
        string? actual = ModeOf(source);
        if (Capability(source) == false || context is BindingInfo b && !CanWrite(b, source))
            return ReadOnly;
        string? mode = actual ?? ModeOf(context);
        if (mode == "auto") return Neutral("自动模式", "本次采用的写入方式将在同步后显示。");
        if (Route(mode) is "offline_mcs" or "offline_mcp")
            return Warning("离线写入 · 需打开软件检查", "请在组态软件中打开触摸屏工程并执行编译检查。");
        if (Route(mode) is "online_stu" or "online_pro")
        {
            bool verified = source != null && actual != null && !Unverified(source) &&
                (source.NativeCompileVerified ?? source.Receipt?.NativeCompileVerified) == true &&
                source.Receipt?.NativeCompileVerified != false &&
                (ModeOf(source.Receipt) is null or "auto" || Route(ModeOf(source.Receipt)) == Route(actual));
            return verified
                ? new("在线同步 · 已编译检查", "#DCF6E8", "#09643A", "组态软件已确认本次编译检查通过。")
                : Warning("在线同步 · 待检查", "尚未确认本次编译是否通过。请在组态软件中检查。");
        }
        return Neutral("请确认写入方式", "无法确定这次是在线同步还是离线写入，请核对同步记录。");
    }

    public static SyncPlan WithEvidence(SyncPlan plan, ExecutionEvidence response)
    {
        // A new write replaces any proof from an earlier scan or partial write.
        bool fresh = response is ApplyResult;
        string? actual = Clean(response.ExecutionMode);
        if (!fresh && actual is null or "auto" && ModeOf(response.Receipt) is null or "auto")
            actual = plan.ExecutionMode ?? actual;
        return plan with
        {
            ExecutionMode = actual,
            HmiMode = response.HmiMode ?? plan.HmiMode,
            RealWriteSupported = Capability(plan) == false ? false : Capability(response) ?? plan.RealWriteSupported,
            NativeCompileVerified = Unverified(response) ? false :
                response.NativeCompileVerified ?? response.Receipt?.NativeCompileVerified ??
                (fresh ? null : plan.NativeCompileVerified),
            Receipt = response.Receipt ?? (fresh ? null : plan.Receipt)
        };
    }
}
