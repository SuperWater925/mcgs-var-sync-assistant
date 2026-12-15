using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;

namespace PlcMcgsSync.App;

/// <summary>The caller owns HttpClient and can override its BaseAddress for a local test server.</summary>
public sealed class EngineApiClient(HttpClient http) : IEngineApi
{
    public const string DefaultUrl = "http://127.0.0.1:18765";
    private static readonly Uri DefaultBase = new(DefaultUrl);
    private static readonly JsonSerializerOptions Json = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull
    };

    private static string Segment(string id) =>
        string.IsNullOrWhiteSpace(id) || id is "." or ".."
            ? throw new ArgumentException("找不到对应的记录，请刷新后重试。", nameof(id)) : Uri.EscapeDataString(id);

    private static string BindingPath(string id) => "/api/bindings/" + Segment(id);

    private static T Read<T>(JsonNode? node) where T : class =>
        node?.Deserialize<T>(Json) ?? throw new JsonException("本地服务返回的信息不完整，请刷新后重试。");

    private static IEnumerable<JsonObject> Rows(JsonObject root, string key)
    {
        var rows = root[key] as JsonArray ?? throw new JsonException("没有收到完整的列表，请刷新后重试。");
        return rows.Select(row => row as JsonObject ?? throw new JsonException("列表中有无法识别的记录，请刷新后重试。"));
    }

    private async Task<JsonObject> SendAsync(HttpMethod method, string path, CancellationToken ct, object? body = null)
    {
        using var request = new HttpRequestMessage(method, new Uri(http.BaseAddress ?? DefaultBase, path));
        request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("application/json"));
        // The Python standard-library server reads Content-Length, not chunked uploads.
        if (body is not null)
            request.Content = new StringContent(JsonSerializer.Serialize(body, Json), Encoding.UTF8, "application/json");

        using var response = await http.SendAsync(request, ct).ConfigureAwait(false);
        var bytes = await response.Content.ReadAsByteArrayAsync(ct).ConfigureAwait(false);
        JsonObject? root;
        try { root = JsonNode.Parse(bytes) as JsonObject; }
        catch (JsonException) when (!response.IsSuccessStatusCode) { root = null; }
        var error = root?["error"]?.ToString();
        if (!response.IsSuccessStatusCode)
            throw new HttpRequestException($"HTTP {(int)response.StatusCode} · {error ?? response.ReasonPhrase}",
                null, response.StatusCode);
        if (root?["ok"] is not JsonValue flag || !flag.TryGetValue<bool>(out var ok))
            throw new JsonException("本地服务没有说明操作是否成功，请刷新后查看结果。");
        if (!ok) throw new InvalidOperationException(error ?? "本地服务未能完成操作，请核对工程设置。");
        return root;
    }

    public async Task<HealthInfo> HealthAsync(CancellationToken ct = default)
    {
        var value = Read<HealthInfo>(await SendAsync(HttpMethod.Get, "/api/health", ct).ConfigureAwait(false));
        if (value.Service != "PlcMcgsSync.Engine" || value.ActiveWatchers is null)
            throw new JsonException("无法确认本地服务是否正常，请检查连接。");
        return value;
    }

    public async Task<DriverRegistry> GetDriversAsync(string? plcPlatform = null, string? hmiPlatform = null,
        string? hmiDriver = null, string? hmiMode = null, CancellationToken ct = default)
    {
        var fields = new (string Key, string? Value)[]
        {
            ("plc_platform", plcPlatform), ("hmi_platform", hmiPlatform),
            ("hmi_driver", hmiDriver), ("hmi_mode", hmiMode)
        };
        var query = string.Join("&", fields.Where(x => !string.IsNullOrWhiteSpace(x.Value))
            .Select(x => x.Key + "=" + Uri.EscapeDataString(x.Value!)));
        try
        {
            var path = query.Length == 0 ? "/api/drivers" : "/api/drivers?" + query;
            var result = Read<DriverRegistry>(await SendAsync(HttpMethod.Get, path, ct).ConfigureAwait(false));
            if (result.Drivers == null || result.Drivers.Any(d => d == null || string.IsNullOrWhiteSpace(d.DriverId)) ||
                result.Drivers.DistinctBy(d => d.DriverId).Count() != result.Drivers.Length)
                throw new JsonException("驱动列表缺失或有重复项，请重新连接。");
            return result;
        }
        catch (HttpRequestException ex) when (ex.StatusCode == System.Net.HttpStatusCode.NotFound)
        {
            return DriverCatalog.Registry(plcPlatform, hmiPlatform, hmiDriver, hmiMode, fallback: true);
        }
    }

    public async Task<PlcCpuInspection> InspectPlcCpusAsync(string plcPlatform, string plcProjectPath,
        bool allowHeadlessOpen = false, Dictionary<string, JsonElement>? plcFilter = null, CancellationToken ct = default)
    {
        var body = new { plcPlatform, plcProjectPath, allowHeadlessOpen, plcFilter = plcFilter ?? new() };
        JsonObject root;
        try
        {
            root = await SendAsync(HttpMethod.Post, "/api/plc/inspect-cpus", ct, body).ConfigureAwait(false);
        }
        catch (HttpRequestException ex) when (ex.StatusCode == System.Net.HttpStatusCode.NotFound)
        {
            return new(false, plcPlatform, plcProjectPath, "", 0, null, [], 0,
                "本地服务暂不支持查找 CPU。请手动填写 CPU 名称，或更新服务后再试。") { IsFallback = true };
        }

        var result = Read<PlcCpuInspection>(root);
        static string FullPath(string path) => Path.TrimEndingDirectorySeparator(Path.GetFullPath(path));
        if (result.PlcPlatform != plcPlatform || string.IsNullOrWhiteSpace(result.PlcProjectPath) ||
            !string.Equals(FullPath(result.PlcProjectPath), FullPath(plcProjectPath), StringComparison.OrdinalIgnoreCase))
            throw new JsonException("找到的 CPU 与所选 PLC 工程或软件不匹配，请重新选择工程。");
        if (result.AccessMode is not ("attach" or "headless" or "offline") ||
            (result.AccessMode == "headless" && !allowHeadlessOpen) || result.ElapsedMs < 0)
            throw new JsonException("查找 CPU 时返回的信息有误，请检查本地服务是否需要更新。");
        if (result.Cpus == null || result.CpuCount != result.Cpus.Length ||
            result.Cpus.Any(c => c == null || string.IsNullOrWhiteSpace(c.Name) ||
                c.DbCount < 0 || c.TagTableCount < 0 || c.UdtCount < 0) ||
            result.Cpus.DistinctBy(c => c.Name.Trim(), StringComparer.OrdinalIgnoreCase).Count() != result.CpuCount ||
            (!string.IsNullOrWhiteSpace(result.RecommendedCpu) &&
                !result.Cpus.Any(c => c.Name == result.RecommendedCpu)))
            throw new JsonException("CPU 列表不完整或名称重复，请重新查找。");
        return result;
    }

    public async Task<HmiInspection> InspectHmiDevicesAsync(string hmiProjectPath, string? hmiPlatform = null,
        string? plcPlatform = null, CancellationToken ct = default)
    {
        try
        {
            var body = new { hmiProjectPath, hmiPlatform, plcPlatform };
            var root = await SendAsync(HttpMethod.Post, "/api/hmi/inspect-devices", ct, body).ConfigureAwait(false);
            var result = Read<HmiInspection>(root);
            if (string.IsNullOrWhiteSpace(result.HmiProjectPath) ||
                !string.Equals(Path.GetFullPath(result.HmiProjectPath), Path.GetFullPath(hmiProjectPath), StringComparison.OrdinalIgnoreCase) ||
                (hmiPlatform != null && hmiPlatform != result.HmiPlatform))
                throw new JsonException("找到的设备与所选触摸屏工程或软件不匹配，请重新选择工程。");
            if (result.Devices == null || result.DeviceCount != result.Devices.Length ||
                result.Devices.Any(d => d == null || string.IsNullOrWhiteSpace(d.DeviceRow) ||
                    string.IsNullOrWhiteSpace(d.DriverId) || d.ChannelCount < 0) ||
                result.Devices.DistinctBy(d => d.DeviceRow).Count() != result.DeviceCount)
                throw new JsonException("设备列表不完整或有重复的行号，请重新查找。");
            return result;
        }
        catch (HttpRequestException ex) when (ex.StatusCode == System.Net.HttpStatusCode.NotFound)
        {
            // The built-in catalog can classify drivers but cannot attest to the contents of a project.
            return new(hmiProjectPath, "", hmiPlatform ?? "", "", 0, []) { IsFallback = true };
        }
    }

    // Registry rows may contain SQLite JSON text or a decoded object under either field name.
    private static void Unpack(JsonObject row, string key)
    {
        if (row[key] is null && row.Remove(key + "_json", out var field)) row[key] = field;
        if (row[key] is JsonValue value && value.TryGetValue<string>(out var text))
            row[key] = string.IsNullOrWhiteSpace(text) ? null : JsonNode.Parse(text);
    }

    private static BindingInfo ReadBinding(JsonObject row)
    {
        Unpack(row, "plc_filter");
        row["plc_filter"] ??= new JsonObject();
        Unpack(row, "hmi_options");
        row["hmi_options"] ??= new JsonObject();
        row["hmi_driver"] ??= "auto";
        if (row["auto_watch_enabled"] is JsonValue flag && flag.TryGetValue<int>(out var n))
            row["auto_watch_enabled"] = n != 0;
        var value = Read<BindingInfo>(row);
        if (string.IsNullOrWhiteSpace(value.BindingId)) throw new JsonException("缺少工程编号，请刷新工程列表。");
        return value with { HmiMode = ExecutionBadge.NormalizeMode(value.HmiMode) };
    }

    public async Task<BindingInfo[]> GetBindingsAsync(CancellationToken ct = default) =>
        Rows(await SendAsync(HttpMethod.Get, "/api/bindings", ct).ConfigureAwait(false), "bindings")
            .Select(ReadBinding).ToArray();

    public async Task<BindingInfo> SaveBindingAsync(BindingInfo binding, CancellationToken ct = default)
    {
        var check = DriverCatalog.Check(binding.PlcPlatform, binding.HmiPlatform, binding.HmiDriver,
            ExecutionBadge.NormalizeMode(binding.HmiMode));
        if (!check.Compatible || check.Severity == "error") throw new InvalidOperationException(check.Reason);
        // An older endpoint may ignore a new field. Require the selected mode in the save receipt.
        var payload = BindingUpsertRequest.From(binding);
        var root = await SendAsync(HttpMethod.Post, "/api/bindings", ct, payload).ConfigureAwait(false);
        var saved = root["binding"] as JsonObject ?? throw new JsonException("没有收到保存后的工程设置，请刷新工程列表。");
        if (saved["hmi_mode"]?.ToString() != payload.HmiMode)
            throw new JsonException("无法确认所选的写入方式，请升级本地服务并刷新工程列表。");
        var result = ReadBinding(saved);
        if (!string.IsNullOrWhiteSpace(binding.BindingId) && result.BindingId != binding.BindingId)
            throw new JsonException("保存的工程编号与所选工程不匹配，请刷新工程列表。");
        if (result.HmiDriver != binding.HmiDriver || DriverSelection.Row(result) != DriverSelection.Row(binding) ||
            result.HmiDevice != binding.HmiDevice || result.HmiPlatform != binding.HmiPlatform ||
            !string.Equals(result.HmiProjectPath, binding.HmiProjectPath, StringComparison.OrdinalIgnoreCase))
            throw new JsonException("无法确认保存的工程、驱动或设备是否正确，请刷新工程列表后核对。");
        return result;
    }

    public async Task<string> DeleteBindingAsync(string id, CancellationToken ct = default)
    {
        var root = await SendAsync(HttpMethod.Delete, BindingPath(id), ct).ConfigureAwait(false);
        var deleted = Read<string>(root["deleted_id"]);
        if (deleted != id) throw new JsonException("移除的工程编号与选择的不匹配，请刷新工程列表。");
        return deleted;
    }

    public async Task<AdoptBaselineResult> AdoptBaselineAsync(string bindingId, CancellationToken ct = default)
    {
        JsonObject root;
        try
        {
            root = await SendAsync(HttpMethod.Post, BindingPath(bindingId) + "/adopt-baseline", ct, new { })
                .ConfigureAwait(false);
        }
        catch (HttpRequestException ex) when (ex.StatusCode == System.Net.HttpStatusCode.NotFound)
        {
            throw new InvalidOperationException("本地服务可能不支持识别已有变量，或该工程已被移除。请刷新工程列表并检查服务是否需要更新。", ex);
        }
        var data = root["result"] as JsonObject ?? root;
        foreach (var key in new[] { "adopted", "skipped" })
            if (data[key + "_count"] == null && data[key] is JsonValue field && field.TryGetValue<int>(out var n))
                data[key + "_count"] = n;
        var value = Read<AdoptBaselineResult>(data);
        if ((value.BindingId != null && value.BindingId != bindingId) ||
            (root["binding_id"] != null && root["binding_id"]!.ToString() != bindingId) ||
            value.AdoptedCount < 0 || value.SkippedCount < 0)
            throw new JsonException("识别已有变量的结果与当前工程不符或数量有误，请核对同步记录。");
        return value with { BindingId = bindingId, CountReported = data["adopted_count"] != null };
    }

    private static void NormalizePlan(JsonObject plan)
    {
        if (plan["items"] is not JsonArray items || plan["summary"] is not JsonObject)
            throw new JsonException("对比结果缺少变量列表或数量统计，请重新对比。");
        foreach (var item in items)
        {
            if (item is not JsonObject row) throw new JsonException("无法读取变量的改动内容，请重新对比。");
            // Keep the engine's execution tier and scan flags. References are advisory
            // for manual selection and their locations should remain visible.
            if (row["hmi_references"] is not JsonArray refs) continue;
            for (var i = 0; i < refs.Count; ++i)
            {
                if (refs[i] is JsonObject fields)
                    refs[i] = string.Join(" / ", fields.Select(pair => $"{pair.Key}={pair.Value}"));
                else if (refs[i] is null) refs[i] = "未提供使用位置";
            }
        }
    }

    private static void VerifyPlan(SyncPlan plan, string id, string runId)
    {
        if (string.IsNullOrWhiteSpace(runId) || plan.RunId != runId || plan.BindingId != id)
            throw new JsonException("对比结果与工程或记录号不匹配，请重新对比。");
        var ids = new HashSet<string>(StringComparer.Ordinal);
        if (plan.Items.Any(item => string.IsNullOrWhiteSpace(item.ItemId) || !ids.Add(item.ItemId)))
            throw new JsonException("对比结果中有缺少编号或编号重复的变量，请重新对比。");
    }

    public async Task<ScanResult> ScanAsync(string id, ScanOptions options, CancellationToken ct = default)
    {
        var root = await SendAsync(HttpMethod.Post, BindingPath(id) + "/scan", ct, options).ConfigureAwait(false);
        NormalizePlan(root["plan"] as JsonObject ?? throw new JsonException("没有收到变量对比结果，请重新对比。"));
        var result = Read<ScanResult>(root);
        VerifyPlan(result.Plan, id, result.RunId);
        var plan = ExecutionBadge.WithEvidence(result.Plan, result);
        if (root["auto_applied_result"] is JsonObject automatic)
            plan = ExecutionBadge.WithEvidence(plan, Read<ExecutionEvidence>(automatic));
        return result with { Plan = plan };
    }

    public async Task<ApplyResult> ApplyAsync(string id, ApplyRequest request, CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(request.RunId) || request.ItemIds.Length == 0 ||
            request.ItemIds.Any(string.IsNullOrWhiteSpace))
            throw new ArgumentException("请先打开对比结果，勾选要同步的变量。", nameof(request));
        var root = await SendAsync(HttpMethod.Post, BindingPath(id) + "/apply", ct, request).ConfigureAwait(false);
        var value = Read<ApplyResult>(root);
        if (value.RunId != request.RunId || string.IsNullOrWhiteSpace(value.Status))
            throw new JsonException("同步结果与所选记录不匹配，请刷新同步记录。");
        return value;
    }

    public async Task<RunInfo[]> GetRunsAsync(string id, CancellationToken ct = default)
    {
        var root = await SendAsync(HttpMethod.Get, BindingPath(id) + "/runs", ct).ConfigureAwait(false);
        return Rows(root, "runs").Select(row =>
        {
            row["binding_id"] ??= id;
            Unpack(row, "summary");
            Unpack(row, "plan");
            if (row["plan"] is JsonObject plan)
            {
                if (plan.Count == 0) row["plan"] = null;
                else NormalizePlan(plan);
            }
            var run = Read<RunInfo>(row);
            if (run.BindingId != id) throw new JsonException("同步记录与所选工程不匹配，请刷新同步记录。");
            if (run.Plan is not null) VerifyPlan(run.Plan, id, run.RunId);
            return run with { Summary = run.Summary ?? run.Plan?.Summary,
                Plan = run.Plan == null ? null : ExecutionBadge.WithEvidence(run.Plan, run) };
        }).ToArray();
    }

    public async Task<EngineEvent[]> GetEventsAsync(long sinceId, CancellationToken ct = default)
    {
        var path = FormattableString.Invariant($"/api/events?since_id={sinceId}");
        var root = await SendAsync(HttpMethod.Get, path, ct).ConfigureAwait(false);
        return Rows(root, "events").Select(row =>
        {
            row["run_id"] ??= "";
            return Read<EngineEvent>(row);
        }).ToArray();
    }

    public async Task<WatchResult> SetWatchAsync(string id, bool start, CancellationToken ct = default)
    {
        var path = BindingPath(id) + (start ? "/watch/start" : "/watch/stop");
        var root = await SendAsync(HttpMethod.Post, path, ct, new { }).ConfigureAwait(false);
        var result = Read<WatchResult>(root);
        if (result.BindingId != id || root["watching"] is null)
            throw new JsonException("无法确认所选工程的监控状态，请刷新工程列表。");
        return result;
    }

    public async Task<BackupInfo[]> GetBackupsAsync(string id, CancellationToken ct = default)
    {
        var root = await SendAsync(HttpMethod.Get, BindingPath(id) + "/backups", ct).ConfigureAwait(false);
        return Rows(root, "backups").Select(row =>
        {
            row["binding_id"] ??= id;
            var backup = Read<BackupInfo>(row);
            if (backup.BindingId != id || string.IsNullOrWhiteSpace(backup.BackupId))
                throw new JsonException("缺少备份编号或备份与所选工程不匹配，请刷新备份列表。");
            return backup;
        }).ToArray();
    }

    public async Task<RollbackResult> RollbackAsync(string id, string backupId, CancellationToken ct = default)
    {
        var path = BindingPath(id) + "/rollback/" + Segment(backupId);
        var root = await SendAsync(HttpMethod.Post, path, ct, new { }).ConfigureAwait(false);
        var result = Read<RollbackResult>(root);
        if (result.BackupId != backupId || string.IsNullOrWhiteSpace(result.Sha256) ||
            string.IsNullOrWhiteSpace(result.RestoredPath))
            throw new JsonException("恢复结果不完整，请检查触摸屏工程文件。");
        return result;
    }
}
