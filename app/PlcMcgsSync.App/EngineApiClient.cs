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
public sealed class EngineApiClient : IEngineApi
{
    public const string DefaultUrl = "http://127.0.0.1:18765";
    private const string HealthRoute = "/api/health";
    private readonly HttpClient _http;
    private readonly string _prefix;
    private readonly EngineIdentity? _identity;
    internal const string InstanceHeader = "X-PlcMcgsSync-Instance-Id";
    internal const string RootHeader = "X-PlcMcgsSync-Code-Root";
    private EngineSession _session;
    internal EngineSession CurrentSession => Volatile.Read(ref _session);
    internal bool RequiresReconnect => CurrentSession.RequiresReconnect;

    public EngineApiClient(HttpClient http, StartupOptions? options = null)
    {
        _http = http;
        var endpoint = http.BaseAddress ?? options?.Endpoint ?? new Uri(DefaultUrl);
        _prefix = endpoint.GetLeftPart(UriPartial.Path).TrimEnd('/');
        _identity = EngineIdentity.ForEndpoint(endpoint, options);
        _session = new(null, _identity == null);
    }

    private static readonly JsonSerializerOptions Json = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        NumberHandling = JsonNumberHandling.AllowReadingFromString,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull
    };

    private static string Segment(string id) =>
        string.IsNullOrWhiteSpace(id) || id is "." or ".."
            ? throw new ArgumentException("找不到对应的记录，请刷新后重试。", nameof(id)) : Uri.EscapeDataString(id);

    internal static bool SamePath(string first, string second)
    {
        static string Normalize(string path)
        {
            if (path.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase)) path = @"\\" + path[8..];
            else if (path.StartsWith(@"\\?\", StringComparison.Ordinal)) path = path[4..];
            return Path.TrimEndingDirectorySeparator(Path.GetFullPath(path));
        }
        first = first.Trim().Trim('"');
        second = second.Trim().Trim('"');
        if (string.Equals(first, second, StringComparison.OrdinalIgnoreCase)) return true;
        if (!Path.IsPathFullyQualified(first) || !Path.IsPathFullyQualified(second)) return false;
        try { return string.Equals(Normalize(first), Normalize(second), StringComparison.OrdinalIgnoreCase); }
        catch (Exception ex) when (ex is ArgumentException or IOException or NotSupportedException) { return false; }
    }

    private static string BindingPath(string id) => "/api/bindings/" + Segment(id);

    private static T Read<T>(JsonNode? node) where T : class =>
        node?.Deserialize<T>(Json) ?? throw new JsonException("本地服务返回的信息不完整，请刷新后重试。");

    private static IEnumerable<JsonObject> Rows(JsonObject root, string key)
    {
        var rows = root[key] as JsonArray ?? throw new JsonException("没有收到完整的列表，请刷新后重试。");
        return rows.Select(row => row as JsonObject ?? throw new JsonException("列表中有无法识别的记录，请刷新后重试。"));
    }

    private void Invalidate(EngineSession session, bool changed)
    {
        // A delayed response from A cannot invalidate B, nor can a delayed health
        // response restore the authorization revoked by a concurrent conflict.
        var revoked = session with { Ready = false, RequiresReconnect = changed || session.RequiresReconnect };
        Interlocked.CompareExchange(ref _session, revoked, session);
    }

    private async Task<JsonObject> SendAsync(HttpMethod method, string path, CancellationToken ct, object? body = null,
        EngineSession? expected = null)
    {
        ct.ThrowIfCancellationRequested();
        var session = expected ?? CurrentSession;
        bool probe = path == HealthRoute;
        if (!probe) session.CheckReady();
        if (!ReferenceEquals(session, CurrentSession)) throw EngineIdentityException.Changed();
        using var request = new HttpRequestMessage(method, _prefix + "/" + path.TrimStart('/'));
        if (!probe && session.Bound)
        {
            // Set each header once on this request. Keep the normalized path
            // unescaped in the session, including literal percent signs.
            request.Headers.Add(InstanceHeader, session.Health!.InstanceId);
            request.Headers.Add(RootHeader, Uri.EscapeDataString(session.Health.CodeRoot!));
        }
        request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("application/json"));
        if (body is byte[] raw)
        {
            request.Content = new ByteArrayContent(raw);
            request.Content.Headers.ContentType = new MediaTypeHeaderValue("text/csv");
        }
        else if (body is not null)
            request.Content = new StringContent(JsonSerializer.Serialize(body, Json), Encoding.UTF8, "application/json");

        using var response = await _http.SendAsync(request, ct).ConfigureAwait(false);
        if (response.StatusCode == System.Net.HttpStatusCode.Conflict && (session.Bound || _identity?.Managed == true))
        {
            Invalidate(session, changed: true);
            throw EngineIdentityException.Changed();
        }
        var bytes = await response.Content.ReadAsByteArrayAsync(ct).ConfigureAwait(false);
        JsonObject? root;
        try { root = JsonNode.Parse(bytes) as JsonObject; }
        catch (JsonException) when (!response.IsSuccessStatusCode) { root = null; }
        if (root?["error_code"]?.ToString() == "ENGINE_INSTANCE_MISMATCH")
        {
            Invalidate(session, changed: true);
            throw EngineIdentityException.Changed();
        }
        if (!ReferenceEquals(session, CurrentSession)) throw EngineIdentityException.Changed();
        var error = root?["error"]?.ToString();
        if (!response.IsSuccessStatusCode)
            throw new HttpRequestException($"HTTP {(int)response.StatusCode} · {error ?? response.ReasonPhrase}",
                null, response.StatusCode);
        if (root?["ok"] is not JsonValue flag || !flag.TryGetValue<bool>(out var ok))
            throw new JsonException("本地服务没有说明操作是否成功，请刷新后查看结果。");
        if (!ok) throw new InvalidOperationException(error ?? "本地服务未能完成操作，请核对工程设置。");
        return root;
    }

    public Task<HealthInfo> HealthAsync(CancellationToken ct = default) => HealthAsync(CurrentSession, ct);

    private async Task<HealthInfo> HealthAsync(EngineSession session, CancellationToken ct)
    {
        try
        {
            var response = await SendAsync(HttpMethod.Get, HealthRoute, ct, expected: session).ConfigureAwait(false);
            HealthInfo value;
            try { value = Read<HealthInfo>(response); }
            catch (JsonException ex) when (_identity != null)
            {
                throw new EngineIdentityException("本地服务的身份字段格式错误，可能是版本不兼容。", ex);
            }
            value = EngineIdentity.Verify(value, _identity);
            if (session.Bound && (string.IsNullOrWhiteSpace(value.InstanceId) || string.IsNullOrWhiteSpace(value.CodeRoot)))
                throw new EngineIdentityException("健康检查缺少 instance_id 或 code_root。");
            if (session.Bound && !session.RequiresReconnect && !EngineIdentity.SameInstance(session.Health!, value))
                throw new EngineIdentityException("健康检查返回的实例标识或程序目录（code_root）与原连接不同。");
            ct.ThrowIfCancellationRequested();
            if (!session.Ready || session.Health == null || !EngineIdentity.SameInstance(session.Health, value))
            {
                var verified = new EngineSession(value, true);
                if (!ReferenceEquals(Interlocked.CompareExchange(ref _session, verified, session), session))
                    throw EngineIdentityException.Changed();
            }
            else if (!ReferenceEquals(CurrentSession, session)) throw EngineIdentityException.Changed();
            return value;
        }
        catch (EngineIdentityException ex) when (session.Bound)
        {
            Invalidate(session, changed: true);
            if (!ex.InstanceChanged) throw EngineIdentityException.Changed(ex);
            throw;
        }
        catch
        {
            if (_identity != null || session.Bound) Invalidate(session, changed: false);
            throw;
        }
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
            var root = await SendAsync(HttpMethod.Get, path, ct).ConfigureAwait(false);
            var info = root["compatibility"] as JsonObject;
            // Some catalogs provide only an ID and a write capability. Absence
            // of "compatible" must not turn into an explicit incompatibility.
            if (info != null) info["compatible"] ??= true;
            var result = Read<DriverRegistry>(root);
            if (result.Drivers == null || result.Drivers.Any(d => d == null || string.IsNullOrWhiteSpace(d.DriverId)) ||
                result.Drivers.DistinctBy(d => d.DriverId).Count() != result.Drivers.Length)
                throw new JsonException("驱动列表缺失或有重复项，请重新连接。");
            var resolved = result.Compatibility?.ResolvedDriver ?? hmiDriver;
            var spec = (root["drivers"] as JsonArray)?.OfType<JsonObject>()
                .FirstOrDefault(d => d["driver_id"]?.ToString() == resolved);
            var write = info?["real_write_supported"] ?? spec?["real_write_supported"];
            if (result.Compatibility is { } check && write != null)
                result = result with { Compatibility = check with { RealWriteSupported = write.GetValue<bool>() } };
            return result with { WriteReported = write != null };
        }
        catch (HttpRequestException ex) when (ex.StatusCode == System.Net.HttpStatusCode.NotFound)
        {
            return DriverCatalog.Registry(plcPlatform, hmiPlatform, hmiDriver, hmiMode, fallback: true);
        }
    }

    public async Task<PlcCpuInspection> InspectPlcCpusAsync(string plcPlatform, string plcProjectPath,
        bool allowHeadlessOpen = false, Dictionary<string, JsonElement>? plcFilter = null, CancellationToken ct = default)
    {
        var body = new { plcPlatform, plcProjectPath, allowHeadlessOpen,
            plcFilter = BindingOptions.PublicCopy(plcFilter ?? new(), dropRawRoot: true) };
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
        bool sameProject = plcProjectPath == ""
            ? result.PlcProjectPath == "" && PlatformOptions.IsOpenApi(plcPlatform, body.plcFilter)
            : !string.IsNullOrWhiteSpace(result.PlcProjectPath) && SamePath(result.PlcProjectPath, plcProjectPath);
        if (result.PlcPlatform != plcPlatform || !sameProject)
            throw new JsonException("找到的 CPU 与所选 PLC 工程或软件不匹配，请重新选择工程。");
        if (string.IsNullOrWhiteSpace(result.AccessMode) ||
            (result.AccessMode.Equals("headless", StringComparison.OrdinalIgnoreCase) && !allowHeadlessOpen) || result.ElapsedMs < 0)
            throw new JsonException("查找 CPU 时返回的信息有误，请检查本地服务是否需要更新。");
        if (result.Cpus == null || result.CpuCount != result.Cpus.Length ||
            result.Cpus.Any(c => c == null || string.IsNullOrWhiteSpace(c.Name) ||
                c.DbCount < 0 || c.TagTableCount < 0 || c.UdtCount < 0) ||
            result.Cpus.DistinctBy(c => c.Name.Trim(), StringComparer.Ordinal).Count() != result.CpuCount)
            throw new JsonException("CPU 列表不完整或站点与 CPU 名称重复，请重新查找。");
        // The name already includes the station when needed. A legacy short recommendation
        // may not match any qualified choice and must not discard the valid list.
        var recommended = result.Cpus.FirstOrDefault(c => c.Name == result.RecommendedCpu);
        return result with { RecommendedCpu = recommended?.Name };
    }

    public async Task<HmiInspection> InspectHmiDevicesAsync(string hmiProjectPath, string? hmiPlatform = null,
        string? plcPlatform = null, CancellationToken ct = default)
    {
        try
        {
            var body = new { hmiProjectPath, hmiPlatform, plcPlatform };
            var root = await SendAsync(HttpMethod.Post, "/api/hmi/inspect-devices", ct, body).ConfigureAwait(false);
            if (root["devices"] is JsonArray devices)
                foreach (var device in devices.OfType<JsonObject>())
                    if (device["device_row"] is JsonValue number && number.TryGetValue<long>(out var id))
                        device["device_row"] = id.ToString(System.Globalization.CultureInfo.InvariantCulture);
            var result = Read<HmiInspection>(root);
            if (string.IsNullOrWhiteSpace(result.HmiProjectPath) ||
                !SamePath(result.HmiProjectPath, hmiProjectPath) ||
                (hmiPlatform != null && hmiPlatform != result.HmiPlatform))
                throw new JsonException("找到的设备与所选触摸屏工程或软件不匹配，请重新选择工程。");
            if (result.Devices == null || result.DeviceCount != result.Devices.Length ||
                result.Devices.Any(d => d == null || string.IsNullOrWhiteSpace(d.DeviceRow) ||
                    string.IsNullOrWhiteSpace(d.DriverId) || d.ChannelCount < 0) ||
                result.Devices.DistinctBy(DriverSelection.Identity, StringComparer.OrdinalIgnoreCase).Count() != result.DeviceCount)
                throw new JsonException("设备列表不完整或设备路径重复，请重新查找。");
            for (int i = 0; i < result.Devices.Length; ++i)
                if (root["devices"]![i]!["real_write_supported"] == null)
                    result.Devices[i] = result.Devices[i] with { WriteReported = false };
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
        return value with
        {
            HmiMode = ExecutionBadge.NormalizeMode(value.HmiMode),
            PlcFilter = PlatformOptions.PublicFilter(value),
            HmiOptions = BindingOptions.PublicCopy(value.HmiOptions)
        };
    }

    public async Task<BindingInfo[]> GetBindingsAsync(CancellationToken ct = default) =>
        Rows(await SendAsync(HttpMethod.Get, "/api/bindings", ct).ConfigureAwait(false), "bindings")
            .Select(ReadBinding).ToArray();

    // Older binding responses omit capabilities. Resolve once per combination
    // for this refresh only, so a service upgrade cannot leave a stale decision.
    internal async Task<BindingInfo[]> GetBindingsWithCapabilitiesAsync(CancellationToken ct)
    {
        var bindings = await GetBindingsAsync(ct).ConfigureAwait(false);
        var resolved = new Dictionary<(string, string, string, string?), (string? Driver, bool? Writable)>();
        for (int index = 0; index < bindings.Length; index++)
        {
            var binding = bindings[index];
            if (ExecutionBadge.Capability(binding) != null) continue;
            var key = (binding.PlcPlatform, binding.HmiPlatform, binding.HmiDriver, binding.HmiMode);
            if (!resolved.TryGetValue(key, out var capability))
            {
                try
                {
                    var catalog = await GetDriversAsync(key.PlcPlatform, key.HmiPlatform, key.HmiDriver,
                        key.HmiMode, ct).ConfigureAwait(false);
                    if (catalog.IsFallback)
                    {
                        // A 404 for one driver is not a verdict on unrelated configurations.
                        resolved[key] = default;
                        continue;
                    }
                    var check = DriverSelection.FromCatalog(catalog, key.HmiDriver);
                    bool? writable = check is { Compatible: false } ? false
                        : catalog.WriteReported ? check?.RealWriteSupported : null;
                    capability = (check?.ResolvedDriver, writable);
                }
                catch (Exception ex) when (!ct.IsCancellationRequested && ex is not EngineIdentityException &&
                    ex is JsonException or InvalidOperationException or HttpRequestException or OperationCanceledException)
                {
                    // An unavailable catalog must not prevent browsing or restoring a backup.
                    capability = default;
                }
                resolved[key] = capability;
            }
            bindings[index] = binding with
            {
                RealWriteSupported = capability.Writable,
                ResolvedDriver = binding.ResolvedDriver ?? capability.Driver
            };
        }
        return bindings;
    }

    public Task<BindingInfo> SaveBindingAsync(BindingInfo binding, CancellationToken ct = default) =>
        SaveBindingAsync(binding, CurrentSession, ct);

    internal async Task<BindingInfo> SaveFromEditorAsync(BindingInfo binding, EngineSession opening, CancellationToken ct)
    {
        // Polling pauses during modal editing. An older listener taking the port
        // may ignore headers, so recheck the original session before sending any form data.
        opening.CheckReady();
        if (opening.Bound) await HealthAsync(opening, ct).ConfigureAwait(false);
        return await SaveBindingAsync(binding, opening, ct).ConfigureAwait(false);
    }

    private async Task<BindingInfo> SaveBindingAsync(BindingInfo binding, EngineSession session, CancellationToken ct)
    {
        // An older endpoint may ignore a new field. Require the selected mode in the save receipt.
        var payload = BindingUpsertRequest.From(binding);
        var root = await SendAsync(HttpMethod.Post, "/api/bindings", ct, payload, session).ConfigureAwait(false);
        var saved = root["binding"] as JsonObject ?? throw new JsonException("没有收到保存后的工程设置，请刷新工程列表。");
        if (saved["hmi_mode"]?.ToString() != payload.HmiMode)
            throw new JsonException("无法确认所选的写入方式，请升级本地服务并刷新工程列表。");
        var result = ReadBinding(saved);
        if (!string.IsNullOrWhiteSpace(binding.BindingId) && result.BindingId != binding.BindingId)
            throw new JsonException("保存的工程编号与所选工程不匹配，请刷新工程列表。");
        if (binding.PlcPlatform == PlatformOptions.Ifa)
        {
            var expected = PlatformOptions.FromBinding(binding);
            var actual = PlatformOptions.FromBinding(result);
            if (saved["plc_project_path"] == null || actual.UseOpenApi != expected.UseOpenApi ||
                actual.IfaAddress != expected.IfaAddress ||
                binding.PlcProjectPath == "" && result.PlcProjectPath != "" ||
                !payload.PlcFilter.ContainsKey("raw_root") && !string.IsNullOrWhiteSpace(saved["plc_filter"]?["raw_root"]?.ToString()))
                throw new JsonException("保存后的汇川工程路径、读取方式、接口地址或离线目录与请求不符，请更新本地服务并核对工程设置。");
        }
        if (result.PlcPlatform != binding.PlcPlatform || !SamePath(result.PlcProjectPath, binding.PlcProjectPath) ||
            !string.IsNullOrWhiteSpace(binding.PlcCpu) && !PlcCpuInfo.Matches(result.PlcCpu, binding.PlcCpu))
            throw new JsonException("保存的 PLC 工程或 CPU 与所选站点不匹配，请刷新工程列表后核对。");
        if (result.HmiDriver != binding.HmiDriver || DriverSelection.Row(result) != DriverSelection.Row(binding) ||
            result.HmiDevice != binding.HmiDevice || result.HmiPlatform != binding.HmiPlatform ||
            !SamePath(result.HmiProjectPath, binding.HmiProjectPath) ||
            !DriverSelection.PathOf(result).SequenceEqual(DriverSelection.PathOf(binding), StringComparer.OrdinalIgnoreCase))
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

    // Never infer a device from a page/control object or from its display text.
    // An empty array marks an object without a usable identity, not a legacy string.
    private static string[] ReferenceDevicePath(JsonObject fields)
    {
        if (fields.Any(p => p.Key is not ("window" or "full_path" or "device_name")) ||
            fields["window"] is not JsonValue window || !window.TryGetValue<string>(out var name) ||
            !DiffItem.IsDeviceWindow(name) || fields["full_path"] is not JsonArray { Count: > 0 } path)
            return [];
        var segments = new string[path.Count];
        for (int i = 0; i < path.Count; ++i)
        {
            if (path[i] is not JsonValue part || !part.TryGetValue<string>(out var segment) ||
                string.IsNullOrWhiteSpace(segment)) return [];
            segments[i] = segment;
        }
        if (fields.TryGetPropertyValue("device_name", out var leaf) &&
            (leaf is not JsonValue value || !value.TryGetValue<string>(out var device) ||
             !segments[^1].Equals(device, StringComparison.OrdinalIgnoreCase))) return [];
        return segments;
    }

    private static Dictionary<int, string[]?[]> NormalizePlan(JsonObject plan)
    {
        if (plan["items"] is not JsonArray items || plan["summary"] is not JsonObject)
            throw new JsonException("对比结果缺少变量列表或数量统计，请重新对比。");
        var paths = new Dictionary<int, string[]?[]>();
        for (int index = 0; index < items.Count; ++index)
        {
            if (items[index] is not JsonObject row) throw new JsonException("无法读取变量的改动内容，请重新对比。");
            // Keep the engine's execution tier and scan flags. References are advisory
            // for manual selection and their locations should remain visible.
            if (row["hmi_references"] is not JsonArray refs) continue;
            for (var i = 0; i < refs.Count; ++i)
            {
                if (refs[i] is JsonObject fields)
                {
                    if (!paths.TryGetValue(index, out var rowPaths)) paths[index] = rowPaths = new string[refs.Count][];
                    rowPaths[i] = ReferenceDevicePath(fields);
                    refs[i] = string.Join(" / ", fields.Select(pair => $"{pair.Key}={pair.Value}"));
                }
                else if (refs[i] is null) refs[i] = "未提供使用位置";
            }
        }
        return paths;
    }

    private static void VerifyPlan(SyncPlan plan, string id, string runId, Dictionary<int, string[]?[]> paths)
    {
        if (string.IsNullOrWhiteSpace(runId) || plan.RunId != runId || plan.BindingId != id)
            throw new JsonException("对比结果与工程或记录号不匹配，请重新对比。");
        var ids = new HashSet<string>(StringComparer.Ordinal);
        if (plan.Items.Any(item => string.IsNullOrWhiteSpace(item.ItemId) || !ids.Add(item.ItemId)))
            throw new JsonException("对比结果中有缺少编号或编号重复的变量，请重新对比。");
        foreach (var (index, rowPaths) in paths)
            plan.Items[index] = plan.Items[index] with { ReferenceDevicePaths = rowPaths };
    }

    public async Task<ScanResult> ScanAsync(string id, ScanOptions options, CancellationToken ct = default)
    {
        var root = await SendAsync(HttpMethod.Post, BindingPath(id) + "/scan", ct, options).ConfigureAwait(false);
        var paths = NormalizePlan(root["plan"] as JsonObject ?? throw new JsonException("没有收到变量对比结果，请重新对比。"));
        var result = Read<ScanResult>(root);
        VerifyPlan(result.Plan, id, result.RunId, paths);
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
        if (root.TryGetPropertyValue("binding_id", out var owner) &&
            (owner is not JsonValue field || !field.TryGetValue<string>(out var binding) || binding != id) ||
            value.RunId != request.RunId || string.IsNullOrWhiteSpace(value.Status) ||
            value.AppliedCount < 0 || value.SkippedCount < 0)
            throw new JsonException("同步结果与所选记录不匹配，请刷新同步记录。");
        if (ExecutionBadge.Failed(value.Status) || !request.DryRun &&
            (ExecutionBadge.Preview(value.Status) || ExecutionBadge.Capability(value) == false))
            throw new InvalidOperationException($"服务未确认本次写入，请检查同步记录。{root["error"] ?? value.Status}");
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
            Dictionary<int, string[]?[]> paths = new();
            if (row["plan"] is JsonObject plan)
            {
                if (plan.Count == 0) row["plan"] = null;
                else paths = NormalizePlan(plan);
            }
            var run = Read<RunInfo>(row);
            if (run.BindingId != id) throw new JsonException("同步记录与所选工程不匹配，请刷新同步记录。");
            if (run.Plan is not null) VerifyPlan(run.Plan, id, run.RunId, paths);
            return run with { Summary = run.Summary ?? run.Plan?.Summary,
                Plan = run.Plan == null ? null : ExecutionBadge.WithEvidence(run.Plan, run) };
        }).ToArray();
    }

    internal async Task<(RunInfo[] Runs, string? Warning)> GetHistoryRunsAsync(string id, CancellationToken ct)
    {
        try { return (await GetRunsAsync(id, ct).ConfigureAwait(false), null); }
        catch (Exception ex) when (!ct.IsCancellationRequested && ex is not EngineIdentityException &&
            ex is JsonException or InvalidOperationException or HttpRequestException or OperationCanceledException)
        {
            // Listing backups does not depend on decoding an old run's plan.
            return ([], ex.Message);
        }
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

    internal async Task<JsonArray> ReadAliasesAsync(string id, CancellationToken ct)
    {
        var root = await SendAsync(HttpMethod.Get, BindingPath(id) + "/aliases", ct).ConfigureAwait(false);
        if (root["binding_id"]?.ToString() != id || root["aliases"] is not JsonArray aliases)
            throw new JsonException("变量名称表与所选工程不匹配。");
        return aliases;
    }

    internal async Task<JsonObject> PreviewAliasesAsync(string id, byte[] content, CancellationToken ct)
    {
        var root = await SendAsync(HttpMethod.Post, BindingPath(id) + "/aliases/preview", ct, content).ConfigureAwait(false);
        if (root["binding_id"]?.ToString() != id || root["preview"] is not JsonObject preview ||
            preview["binding_id"]?.ToString() != id || preview["updates"] is not JsonArray)
            throw new JsonException("导入预览与所选工程不匹配。");
        if (root["valid"]?.GetValue<bool>() != true)
            throw new InvalidOperationException("变量名称表无法导入，请核对内容。" + preview["errors"]);
        return preview;
    }

    internal async Task<int> ApplyAliasesAsync(string id, JsonObject preview, CancellationToken ct)
    {
        if (preview["binding_id"]?.ToString() != id) throw new ArgumentException("预览工程已变化，请重新导入。");
        // A preview must match its snapshot. Never edit and replay an unexpected tool setting.
        var snapshot = JsonSerializer.SerializeToElement(preview);
        if (BindingOptions.ContainsIfaSetting(snapshot))
            throw new ArgumentException("导入预览包含服务专用的汇川工具设置，已取消提交。请重新导入。");
        var root = await SendAsync(HttpMethod.Post, BindingPath(id) + "/aliases/apply", ct, new { preview = snapshot }).ConfigureAwait(false);
        if (root["binding_id"]?.ToString() != id || root["applied_count"]?.GetValue<int>() is not int count || count < 0)
            throw new JsonException("请重新导出名称表以核实导入结果。");
        return count;
    }

    internal static void VerifyRestore(BackupInfo backup, RollbackResult result)
    {
        if (string.IsNullOrWhiteSpace(result.BackupId) || result.BackupId != backup.BackupId ||
            string.IsNullOrWhiteSpace(result.Sha256) ||
            !string.Equals(result.Sha256, backup.SourceSha256, StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("恢复结果待核实。备份编号或文件校验码不符，请立即检查工程文件。");

        var source = NormalizeFilePath(backup.SourcePath);
        if (source == null || !source.Equals(NormalizeFilePath(result.RestoredPath), StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("恢复结果待核实。恢复路径无效或与确认的源文件路径不一致，请立即检查工程文件。");
    }

    // Compare Windows file paths lexically. Never resolve relative paths against
    // the desktop's working directory or probe a share named in a receipt.
    internal static string? NormalizeFilePath(string? path)
    {
        if (string.IsNullOrWhiteSpace(path) || path.Length >= 32767) return null;
        bool extended = path.StartsWith(@"\\?\", StringComparison.Ordinal);
        if (extended && path.Contains('/')) return null;
        path = path.Replace('/', '\\');
        bool unc = extended ? path.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase)
                            : path.StartsWith(@"\\", StringComparison.Ordinal);
        if (extended) path = unc ? @"\\" + path[8..] : path[4..];
        if (!unc && (path.Length < 3 || !char.IsAsciiLetter(path[0]) || path[1] != ':' || path[2] != '\\'))
            return null;

        var root = unc ? @"\\" : path[..3];
        var parts = path[root.Length..].Split('\\');
        int protectedParts = unc ? 2 : 0; // UNC server and share cannot be a file or traversed by "..".
        if (parts.Length <= protectedParts || parts[^1] is "." or "..") return null;
        if (unc && parts[1].ToUpperInvariant() is "PIPE" or "MAILSLOT" or "IPC$") return null;

        var invalid = Path.GetInvalidFileNameChars();
        var segments = new List<string>();
        foreach (var part in parts)
        {
            if (part is "." or "..")
            {
                // Extended paths use literal components, without Win32 dot normalization.
                if (extended || segments.Count < protectedParts) return null;
                if (part == "..")
                {
                    if (segments.Count == protectedParts) return null;
                    segments.RemoveAt(segments.Count - 1);
                }
                continue;
            }
            if (part.Length is 0 or > 255 || part[^1] is ' ' or '.' || part.IndexOfAny(invalid) >= 0)
                return null;
            int dot = part.IndexOf('.');
            var stem = (dot < 0 ? part : part[..dot]).TrimEnd(' ').ToUpperInvariant();
            if (stem is "CON" or "PRN" or "AUX" or "NUL" or "CONIN$" or "CONOUT$" ||
                (stem.Length == 4 && (stem[..3] is "COM" or "LPT") && "123456789¹²³".Contains(stem[3])))
                return null;
            segments.Add(part);
        }
        return root + string.Join("\\", segments);
    }

    public Task<RollbackResult> RollbackAsync(string id, string backupId, CancellationToken ct = default) =>
        RollbackAsync(id, backupId, false, ct);

    internal async Task<RollbackResult> RollbackAsync(string id, string backupId, bool force, CancellationToken ct)
    {
        var path = BindingPath(id) + "/rollback/" + Segment(backupId);
        // Only the URL segment is escaped. The confirmation echoes the exact ID shown to the user.
        object body = force ? new { force, confirm_backup_id = backupId } : new { };
        var root = await SendAsync(HttpMethod.Post, path, ct, body).ConfigureAwait(false);
        if (root["restored_path"] is not JsonValue field || !field.TryGetValue<string>(out var rawPath) ||
            NormalizeFilePath(rawPath) is not { } restoredPath)
            throw new JsonException("恢复结果不完整，恢复路径缺失或无效。结果待核实，请检查触摸屏工程文件。");
        var result = Read<RollbackResult>(root);
        if (result.BackupId != backupId || string.IsNullOrWhiteSpace(result.Sha256))
            throw new JsonException("恢复结果不完整，备份编号或文件校验码待核实，请检查触摸屏工程文件。");
        return result with { RestoredPath = restoredPath };
    }
}
