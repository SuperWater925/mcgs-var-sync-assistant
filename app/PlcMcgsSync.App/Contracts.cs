using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;

namespace PlcMcgsSync.App;

// All HTTP property names use JsonNamingPolicy.SnakeCaseLower.
// Nullable flags preserve the distinction between an old engine and an explicit negative receipt.
public record ExecutionEvidence
{
    public string? HmiMode { get; init; }
    public string? ExecutionMode { get; init; }
    public bool? RealWriteSupported { get; init; }
    public bool? NativeCompileVerified { get; init; }
    public ExecutionEvidence? Receipt { get; init; }
}

public sealed record BindingInfo : ExecutionEvidence
{
    public BindingInfo() => HmiMode = "auto";

    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public string? BindingId { get; init; }
    public string Name { get; init; } = "";
    public string PlcPlatform { get; init; } = "tia_portal";
    public string PlcProjectPath { get; init; } = "";
    public string PlcCpu { get; init; } = "";
    public Dictionary<string, JsonElement> PlcFilter { get; init; } = new();
    public string HmiPlatform { get; init; } = "mcgs_stu";
    public string HmiProjectPath { get; init; } = "";
    public string HmiDevice { get; init; } = "";
    public string HmiDriver { get; init; } = "auto";
    public string? ResolvedDriver { get; init; }
    public Dictionary<string, JsonElement> HmiOptions { get; init; } = new();
    public string SyncPolicy { get; init; } = "option_a";
    [JsonPropertyName("s7plus_direction_policy")]
    public string S7PlusDirectionPolicy { get; init; } = "native";
    public bool AutoWatchEnabled { get; init; }
}

// Legacy bindings can contain process-owner settings. Keep them out of the editor
// and filter again at the HTTP boundary for callers supplying their own dictionaries.
internal static class BindingOptions
{
    private static string Normalize(string key) => key.Trim().TrimStart('-').Replace('-', '_').ToLowerInvariant();

    private static bool IsIfaSetting(string normalizedKey) => normalizedKey is
        "ifa_tool" or "ifa_tool_path" or "ifa_tool_sha256" or "mcgs_ifa_tool" or "mcgs_ifa_tool_sha256";

    public static bool ContainsIfaSetting(JsonElement value) => value.ValueKind switch
    {
        JsonValueKind.Object => value.EnumerateObject().Any(p => IsIfaSetting(Normalize(p.Name)) || ContainsIfaSetting(p.Value)),
        JsonValueKind.Array => value.EnumerateArray().Any(ContainsIfaSetting),
        _ => false
    };

    private static JsonElement WithoutIfaSettings(JsonElement value) => value.ValueKind switch
    {
        JsonValueKind.Object => JsonSerializer.SerializeToElement(value.EnumerateObject()
            .Where(p => !IsIfaSetting(Normalize(p.Name))).ToDictionary(p => p.Name, p => WithoutIfaSettings(p.Value))),
        JsonValueKind.Array => JsonSerializer.SerializeToElement(value.EnumerateArray().Select(WithoutIfaSettings)),
        _ => value
    };

    public static Dictionary<string, JsonElement> PublicCopy(Dictionary<string, JsonElement> options, bool dropRawRoot = false)
    {
        var result = new Dictionary<string, JsonElement>();
        foreach (var (key, value) in options)
        {
            var name = Normalize(key);
            if (IsIfaSetting(name) || name is "tool" or "tool_path" or "collector_path" or "skill_root" ||
                (dropRawRoot && name == "raw_root")) continue;
            result[key] = ContainsIfaSetting(value) ? WithoutIfaSettings(value) : value;
        }
        return result;
    }
}

// Only send editable configuration. In particular, never replay a run's execution evidence.
internal sealed record BindingUpsertRequest(
    string? BindingId, string Name, string PlcPlatform, string PlcProjectPath, string PlcCpu,
    Dictionary<string, JsonElement> PlcFilter, string HmiPlatform, string HmiProjectPath,
    string HmiDevice, string SyncPolicy,
    [property: JsonPropertyName("s7plus_direction_policy")] string S7PlusDirectionPolicy,
    bool AutoWatchEnabled, string HmiMode, string? HmiDriver, Dictionary<string, JsonElement>? HmiOptions)
{
    public static BindingUpsertRequest From(BindingInfo b)
    {
        var filter = PlatformOptions.PublicFilter(b);
        var hmiOptions = BindingOptions.PublicCopy(b.HmiOptions);
        return new(b.BindingId, b.Name, b.PlcPlatform, b.PlcProjectPath, b.PlcCpu, filter,
            b.HmiPlatform, b.HmiProjectPath, b.HmiDevice, b.SyncPolicy, b.S7PlusDirectionPolicy,
            b.AutoWatchEnabled, ExecutionBadge.NormalizeMode(b.HmiMode), b.HmiDriver == "auto" ? null : b.HmiDriver,
            hmiOptions.Count == 0 ? null : hmiOptions);
    }
}

public sealed record DriverSpec(string DriverId, string DisplayName, string[] UiPatterns,
    string AddressingMode, string[] SupportedHmiPlatforms, string[] CompatiblePlcPlatforms,
    string[] RealWriteHmiPlatforms, bool RealWriteSupported,
    [property: JsonPropertyName("supports_s7plus_direction_policy")] bool SupportsS7PlusDirectionPolicy,
    string Notes);
public sealed record DriverCompatibility(bool Compatible, string Severity, string RecommendedDriver,
    string ResolvedDriver, bool RealWriteSupported, string Reason);
public sealed record DriverRegistry(DriverSpec[] Drivers, DriverCompatibility? Compatibility)
{
    [JsonIgnore] public bool IsFallback { get; init; }
    [JsonIgnore] internal bool WriteReported { get; init; } = true;
}
public sealed record HmiDeviceInfo(string DeviceRow, string DeviceName, string DriverId, string DriverDisplayName,
    string UiModule, string UiPath, string AddressingMode, int ChannelCount, bool RealWriteSupported,
    bool? Compatible, string? CompatibilitySeverity, string? CompatibilityReason)
{
    public string[] FullPath { get; init; } = [];
    [JsonIgnore] internal bool WriteReported { get; init; } = true;
    [JsonIgnore] public string Location => FullPath is { Length: > 0 } ? string.Join(" / ", FullPath) : DeviceName;
}
public sealed record HmiInspection(string HmiProjectPath, string ProjectFamily, string HmiPlatform,
    string ProjectSha256, int DeviceCount, HmiDeviceInfo[] Devices)
{
    public string? CatalogSource { get; init; }
    public string? SnapshotAt { get; init; }
    public bool? FingerprintVerified { get; init; }
    public bool? CatalogOnly { get; init; }
    [JsonIgnore] public bool IsFallback { get; init; }

    internal string CatalogDescription
    {
        get
        {
            string source = CatalogSource switch
            {
                "saved_snapshot" => "已保存磁盘快照",
                "online_read_only" => "在线只读目录",
                _ => "目录来源未提供"
            };
            string time = string.IsNullOrWhiteSpace(SnapshotAt) ? "快照时间未提供" : $"快照时间 {SnapshotAt}";
            string fingerprint = FingerprintVerified switch
            {
                true => "，指纹已核验", false => "，指纹未核验", _ => ""
            };
            return $"{source}，{time}{fingerprint}" + (CatalogOnly == true ? "，仅供查阅" : "");
        }
    }
}

public sealed record PlcCpuInfo(string Name, int DbCount, int TagTableCount, int UdtCount, string Summary)
{
    internal static bool Matches(string? qualifiedName, string selected) =>
        !string.IsNullOrWhiteSpace(qualifiedName) &&
        (qualifiedName.Equals(selected, System.StringComparison.OrdinalIgnoreCase) ||
            !selected.Contains('/') && qualifiedName.Contains('/') &&
            qualifiedName.Split('/', 2).Contains(selected, System.StringComparer.OrdinalIgnoreCase));

    [JsonIgnore] public string Description => string.IsNullOrWhiteSpace(Summary)
        ? $"{DbCount} 个数据块 · {TagTableCount} 个变量表 · {UdtCount} 个自定义类型" : Display.Friendly(Summary);
}
public sealed record PlcCpuInspection(bool Ok, string PlcPlatform, string PlcProjectPath, string AccessMode,
    int CpuCount, string? RecommendedCpu, PlcCpuInfo[] Cpus, long ElapsedMs, string Note)
{
    [JsonIgnore] public bool IsFallback { get; init; }

    // Preserve exact station identity. A legacy short name may identify one
    // station or CPU, but must never silently choose between namesakes.
    internal PlcCpuInfo? InitialSelection(string currentName)
    {
        if (!Ok || Cpus.Length == 0) return null;
        if (Cpus.Length == 1) return Cpus[0];
        var name = currentName.Trim();
        if (name.Length == 0) return null;
        var exact = Cpus.FirstOrDefault(c => c.Name == name);
        if (exact != null) return exact;
        var matches = Cpus.Where(c => PlcCpuInfo.Matches(c.Name, name)).Take(2).ToArray();
        return matches.Length == 1 ? matches[0] : null;
    }
}

public record HealthInfo(string Service, string Version, string[] ActiveWatchers) : ExecutionEvidence
{
    public string? CodeRoot { get; init; }
    [JsonNumberHandling(JsonNumberHandling.Strict)]
    public int? Pid { get; init; }
    public string? InstanceId { get; init; }
    public string? PythonExecutable { get; init; }
    public string? ProcessStartedAt { get; init; }
    public string? StateDir { get; init; }
    public string? DbPath { get; init; }
    public string? LogPath { get; init; }
}
public record WatchResult(string BindingId, bool Watching);
public record AdoptBaselineResult(string? BindingId = null, int AdoptedCount = 0, int SkippedCount = 0,
    string? Message = null) : ExecutionEvidence
{
    public string? RunId { get; init; }
    public bool CountReported { get; init; } = true;
}
public record ScanOptions(string Trigger = "manual", string? RawRoot = null, bool ForceFull = false, bool AutoExecuteSafe = false);
public record ScanResult(string RunId, SyncPlan Plan, JsonElement? AutoAppliedResult = null) : ExecutionEvidence;
public record ApplyRequest(string RunId, string[] ItemIds, Dictionary<string, string> RenameModes, bool DryRun);
public record ApplyResult(string RunId, string Status, int AppliedCount, int SkippedCount, string? BackupId = null,
    JsonElement[]? Details = null) : ExecutionEvidence;
public record RollbackResult(string BackupId, string RestoredPath, string Sha256) : ExecutionEvidence;
public record EngineEvent(long Id, string BindingId, string RunId, string Kind, string Title, string Message, string CreatedAt)
    : ExecutionEvidence;
public record BackupInfo(string BackupId, string BindingId, string SourcePath, string BackupPath, string SourceSha256,
    string CreatedAt, string? BakPath = null, string? RestoredAt = null);
public record RunInfo(string RunId, string BindingId, string Trigger, string Policy, string Status, string StartedAt,
    string? FinishedAt = null, string? BackupId = null, string? ErrorMessage = null, SyncPlan? Plan = null,
    PlanSummary? Summary = null, string[]? AppliedIds = null) : ExecutionEvidence;
public record SyncPlan(string RunId, string BindingId, string Policy, string GeneratedAt, PlanSummary Summary, DiffItem[] Items)
    : ExecutionEvidence;
public record PlanSummary(int TotalItems, int AutoApplyCount, int RequireConfirmCount, Dictionary<string, int>? ByAction = null);

public sealed record DiffItem
{
    public string ItemId { get; init; } = "";
    public string Action { get; init; } = "";
    public string ExecutionTier { get; init; } = "";
    public string CanonicalKey { get; init; } = "";
    public string SymbolicPath { get; init; } = "";
    public string? OldSymbolicPath { get; init; }
    public string? NativeChannelPath { get; init; }
    public string HmiVarName { get; init; } = "";
    public long? HmiVarId { get; init; }
    public bool AliasLocked { get; init; }
    public string? OldType { get; init; }
    public string? NewType { get; init; }
    public string? OldAccess { get; init; }
    public string? NewAccess { get; init; }
    public string? OldComment { get; init; }
    public string? NewComment { get; init; }
    public double Confidence { get; init; }
    public bool RequiresReferenceCheck { get; init; }
    public bool? ReferenceChecked { get; init; }
    public bool? ScanComplete { get; init; }
    public bool BlockedByReferences { get; init; }
    public bool Blocked { get; init; }
    public bool HasConflict { get; init; }
    public bool IsSystem { get; init; }
    public int? ChIndex { get; init; }
    public long? StatusVariableId { get; init; }
    public string[]? BoundChannels { get; init; }
    public string[]? ApprovedChannelPaths { get; init; }
    public string? CleanupMode { get; init; }
    // Missing evidence and an explicitly empty reference scan have different meanings.
    public string[]? HmiReferences { get; init; }
    // Use original positions, since an ambiguous and a verified reference can display identical text.
    [JsonIgnore] internal (string[] All, bool[] Own)? FilteredReferences { get; init; }
    [JsonIgnore] internal string[]?[]? ReferenceDevicePaths { get; init; }
    internal static bool IsDeviceWindow(string window) => window.ToLowerInvariant() is
        "设备窗口" or "設備窗口" or "devicewindow" or "device window" or "device_window" or "devices" or "device";
    public string Reason { get; init; } = "";
}

public interface IEngineApi
{
    Task<HealthInfo> HealthAsync(CancellationToken ct = default);
    Task<PlcCpuInspection> InspectPlcCpusAsync(string plcPlatform, string plcProjectPath,
        bool allowHeadlessOpen = false, Dictionary<string, JsonElement>? plcFilter = null, CancellationToken ct = default);
    Task<DriverRegistry> GetDriversAsync(string? plcPlatform = null, string? hmiPlatform = null,
        string? hmiDriver = null, string? hmiMode = null, CancellationToken ct = default);
    Task<HmiInspection> InspectHmiDevicesAsync(string hmiProjectPath, string? hmiPlatform = null,
        string? plcPlatform = null, CancellationToken ct = default);
    Task<BindingInfo[]> GetBindingsAsync(CancellationToken ct = default);
    Task<BindingInfo> SaveBindingAsync(BindingInfo binding, CancellationToken ct = default);
    Task<string> DeleteBindingAsync(string id, CancellationToken ct = default);
    Task<AdoptBaselineResult> AdoptBaselineAsync(string bindingId, CancellationToken ct = default);
    Task<ScanResult> ScanAsync(string id, ScanOptions options, CancellationToken ct = default);
    Task<ApplyResult> ApplyAsync(string id, ApplyRequest request, CancellationToken ct = default);
    Task<RunInfo[]> GetRunsAsync(string id, CancellationToken ct = default);
    Task<EngineEvent[]> GetEventsAsync(long sinceId, CancellationToken ct = default);
    Task<WatchResult> SetWatchAsync(string id, bool start, CancellationToken ct = default);
    Task<BackupInfo[]> GetBackupsAsync(string id, CancellationToken ct = default);
    Task<RollbackResult> RollbackAsync(string id, string backupId, CancellationToken ct = default);
}
