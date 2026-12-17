using System;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class InstanceBindingTests
{
    // Check the actual request, independently of the client's header constants and session state.
    private sealed class HeaderProbe(ContractTransport wire, Action<bool, string> check) : DelegatingHandler(wire)
    {
        internal (string Id, string EncodedRoot)? Expected { get; set; }
        internal int Attempts { get; private set; }

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            Attempts++;
            var uri = request.RequestUri!;
            var expected = uri.AbsolutePath == "/api/health" ? null : Expected;
            void Header(string name, string? value)
            {
                bool found = request.Headers.TryGetValues(name, out var values);
                check(value == null ? !found : found && !string.IsNullOrWhiteSpace(value) &&
                    value.All(char.IsAscii) && values!.SequenceEqual([value]),
                    $"{request.Method} {uri.PathAndQuery} · {name} 应为 {value ?? "无此头"}");
            }
            Header("X-PlcMcgsSync-Instance-Id", expected?.Id);
            Header("X-PlcMcgsSync-Code-Root", expected?.EncodedRoot);
            return base.SendAsync(request, ct);
        }
    }

    internal static async Task<int> RunAsync(Action<bool, string> check)
    {
        // A pre-existing ASCII directory even when the test binaries are under a Chinese path.
        string root = Environment.SystemDirectory;
        var local = new StartupOptions(28341, EngineRoot: root);
        var wire = new ContractTransport(local.Address);
        var probe = new HeaderProbe(wire, check);
        using var http = new HttpClient(probe) { BaseAddress = local.Endpoint };
        var managed = new EngineApiClient(http, local);
        var legacy = new { ok = true, service = "PlcMcgsSync.Engine", version = "0.1.2", active_watchers = Array.Empty<string>() };
        var first = new
        {
            legacy.ok, legacy.service, version = "0.1.3", legacy.active_watchers,
            code_root = root + "/", db_path = @"D:\Mock\state.db", instance_id = "instance-a", pid = 123,
            python_executable = @"D:\Mock\python.exe", process_started_at = "2026-01-02T03:04:05Z"
        };
        var next = first with { instance_id = "instance-b" };
        const string health = "GET /api/health";
        const string list = "GET /api/bindings";
        const string empty = """{"ok":true,"bindings":[]}""";
        const string conflict = """{"ok":false,"error":"普通冲突"}""";

        async Task Connect(EngineApiClient client, object reply, string id, string directory)
        {
            wire.Expect(health, JsonSerializer.Serialize(reply));
            var verified = await client.HealthAsync();
            check(verified.InstanceId == id && verified.CodeRoot == directory, "重新核对实例和规范化目录 · " + id);
            probe.Expected = (id, Uri.EscapeDataString(directory));
        }

        async Task Reject(Func<Task> operation, string label, bool changed = true)
        {
            try { await operation(); }
            catch (EngineIdentityException ex)
            {
                check(changed ? ex.Message.Contains("本地服务实例已变更") && ex.Message.Contains("重新连接")
                    : ex.Message.Contains("尚未确认"), label);
                return;
            }
            throw new InvalidOperationException("未拦截服务身份异常 · " + label);
        }

        async Task Blocked(EngineApiClient client, string label, bool changed = true)
        {
            wire.AssertComplete();
            int before = probe.Attempts;
            await Reject(() => client.GetBindingsAsync(), label + " · 读取", changed);
            await Reject(() => client.SaveBindingAsync(new BindingInfo()), label + " · 保存", changed);
            await Reject(() => client.DeleteBindingAsync("b"), label + " · 删除", changed);
            check(probe.Attempts == before, label + " · 复核前不得向 HTTP 处理器发出任何请求");
        }

        await Blocked(managed, "首次健康检查前", changed: false);
        wire.Expect(health, "Conflict", code: HttpStatusCode.Conflict);
        await Reject(() => managed.HealthAsync(), "托管服务在取得身份前返回非 JSON 的 409");
        await Blocked(managed, "首次健康检查冲突后");
        await Connect(managed, first, first.instance_id, root);
        await CheckRoutesAsync(managed, wire);
        await Connect(managed, first with { active_watchers = new[] { "b" } }, first.instance_id, root);

        // Neither the HTTP status nor the error code may depend on the other being present.
        wire.Expect(list, conflict, code: HttpStatusCode.Conflict);
        await Reject(() => managed.GetBindingsAsync(), "托管服务普通 409");
        await Blocked(managed, "409 后");
        await Connect(managed, first, first.instance_id, root);
        wire.Expect("DELETE /api/bindings/b",
            """{"ok":true,"deleted_id":"b","error_code":"ENGINE_INSTANCE_MISMATCH"}""");
        await Reject(() => managed.DeleteBindingAsync("b"), "200 成功回执中的实例冲突码优先");
        await Blocked(managed, "200 冲突后");
        await Connect(managed, first, first.instance_id, root);
        wire.Expect(health, JsonSerializer.Serialize(next));
        await Reject(() => managed.HealthAsync(), "相同目录、进程号和启动时间，仅实例标识改变");
        await Blocked(managed, "健康检查切换实例后");
        await Connect(managed, next, next.instance_id, root);
        wire.Expect(list, empty);
        await managed.GetBindingsAsync();
        wire.Expect(health, JsonSerializer.Serialize(next with { code_root = Path.GetFullPath(Path.Combine(root, "..")) }));
        await Reject(() => managed.HealthAsync(), "同一实例标识不能跨托管目录");
        await Blocked(managed, "托管目录改变后");

        // Include a literal percent, plus and space to catch double escaping and form encoding.
        var folder = Directory.CreateTempSubdirectory("中文 目录+100%");
        try
        {
            var client = new EngineApiClient(http, local with { EngineRoot = folder.FullName });
            var chinese = first with { code_root = folder.FullName + @"\.\", instance_id = "engine+7" };
            await Connect(client, chinese, chinese.instance_id, folder.FullName);
            const string escaped = "%E4%B8%AD%E6%96%87%20%E7%9B%AE%E5%BD%95%2B100%25";
            check(probe.Expected!.Value.EncodedRoot.Contains(escaped, StringComparison.Ordinal),
                "中文安装目录按 UTF-8 百分号编码，空格、加号、百分号分别转义");
            // Per-request headers must override defaults, never append stale values.
            http.DefaultRequestHeaders.Add("X-PlcMcgsSync-Instance-Id", "previous");
            http.DefaultRequestHeaders.Add("X-PlcMcgsSync-Code-Root", "previous");
            wire.Expect(list, empty);
            await client.GetBindingsAsync();
            http.DefaultRequestHeaders.Remove("X-PlcMcgsSync-Instance-Id");
            http.DefaultRequestHeaders.Remove("X-PlcMcgsSync-Code-Root");
            wire.Expect("POST /api/bindings/b/watch/start",
                """{"ok":false,"error_code":"ENGINE_INSTANCE_MISMATCH","error":"实例已变更"}""",
                "{}", HttpStatusCode.Conflict);
            await Reject(() => client.SetWatchAsync("b", true), "中文目录收到 409 ENGINE_INSTANCE_MISMATCH");
            check(client.RequiresReconnect, "冲突立即撤销已核验状态并要求重连");
            await Blocked(client, "中文目录实例冲突后");
            await Connect(client, chinese with { instance_id = "engine+8" }, "engine+8", folder.FullName);
            wire.Expect(list, empty);
            await client.GetBindingsAsync();
        }
        finally { folder.Delete(); }

        // Share HttpClient to detect headers accidentally retained in DefaultRequestHeaders.
        var custom = new EngineApiClient(http, new StartupOptions(local.Port, Url: local.Address));
        probe.Expected = null;
        wire.Expect(health, JsonSerializer.Serialize(legacy));
        check((await custom.HealthAsync()).InstanceId == null, "旧自定义服务允许无身份回执");
        wire.Expect(list, conflict, code: HttpStatusCode.Conflict);
        try
        {
            await custom.GetBindingsAsync();
            throw new InvalidOperationException("旧自定义服务的普通 409 不应被忽略");
        }
        catch (HttpRequestException ex)
        {
            check(ex.StatusCode == HttpStatusCode.Conflict && ex.Message.Contains("普通冲突"), "旧服务保留 HTTP 409 详情");
        }
        wire.Expect(list, empty);
        await custom.GetBindingsAsync();
        wire.Expect("POST /api/bindings/b/watch/stop", """{"ok":true,"binding_id":"b","watching":false}""", "{}");
        await custom.SetWatchAsync("b", false);
        wire.Expect("DELETE /api/bindings/b", """{"ok":true,"deleted_id":"b"}""");
        await custom.DeleteBindingAsync("b");

        // A custom endpoint that supplies an identity must also stay bound to it.
        const string unicode = @"D:\离线 演练\同步";
        var identified = first with { code_root = unicode + @"\.\", instance_id = "custom-a" };
        await Connect(custom, identified, identified.instance_id, unicode);
        // Independent expected bytes, including the drive colon and both directory separators.
        probe.Expected = (identified.instance_id, "D%3A%5C%E7%A6%BB%E7%BA%BF%20%E6%BC%94%E7%BB%83%5C%E5%90%8C%E6%AD%A5");
        wire.Expect(list, conflict, code: HttpStatusCode.Conflict);
        await Reject(() => custom.GetBindingsAsync(), "已有身份的自定义服务普通 409");
        await Blocked(custom, "已绑定自定义服务冲突后");
        await Connect(custom, identified, identified.instance_id, unicode);
        wire.Expect(health, JsonSerializer.Serialize(identified with { code_root = unicode + "-other" }));
        await Reject(() => custom.HealthAsync(), "无本机目录配置也需识别同编号换根");
        await Blocked(custom, "自定义服务换根后");
        await Connect(custom, identified, identified.instance_id, unicode);
        wire.Expect(health, JsonSerializer.Serialize(legacy));
        await Reject(() => custom.HealthAsync(), "已绑定服务不能降级为无身份服务");
        await Blocked(custom, "身份消失后");
        check(probe.Attempts == wire.Count, "每次进入 HTTP 处理器都应有对应的模拟回执");
        return wire.Count;
    }

    private static async Task CheckRoutesAsync(EngineApiClient api, ContractTransport wire)
    {
        wire.Expect("GET /api/drivers?plc_platform=tia_portal", """{"ok":true,"drivers":[]}""");
        await api.GetDriversAsync("tia_portal");
        wire.Expect("GET /api/events?since_id=42", """{"ok":true,"events":[]}""");
        await api.GetEventsAsync(42);
        wire.Expect("GET /api/bindings", """{"ok":true,"bindings":[]}""");
        await api.GetBindingsAsync();
        wire.Expect("GET /api/bindings/b/runs", """{"ok":true,"runs":[]}""");
        await api.GetRunsAsync("b");
        wire.Expect("GET /api/bindings/b/backups", """{"ok":true,"backups":[]}""");
        await api.GetBackupsAsync("b");
        wire.Expect("GET /api/bindings/b/aliases", """{"ok":true,"binding_id":"b","aliases":[]}""");
        await api.ReadAliasesAsync("b", default);

        wire.Expect("POST /api/plc/inspect-cpus",
            """{"ok":true,"plc_platform":"tia_portal","plc_project_path":"D:\\p.ap21","access_mode":"attach","cpu_count":0,"cpus":[]}""",
            """{"plc_platform":"tia_portal","plc_project_path":"D:\\p.ap21","allow_headless_open":false,"plc_filter":{}}""");
        await api.InspectPlcCpusAsync("tia_portal", @"D:\p.ap21");
        wire.Expect("POST /api/hmi/inspect-devices",
            """{"ok":true,"hmi_project_path":"D:\\p.MCS","hmi_platform":"mcgs_stu","device_count":0,"devices":[]}""",
            """{"hmi_project_path":"D:\\p.MCS","hmi_platform":"mcgs_stu"}""");
        await api.InspectHmiDevicesAsync(@"D:\p.MCS", "mcgs_stu");
        const string binding = """
            {"binding_id":"b","name":"Demo","plc_platform":"tia_portal","plc_project_path":"D:\\p.ap21","plc_cpu":"",
             "plc_filter":{},"hmi_platform":"mcgs_stu","hmi_project_path":"D:\\p.MCS","hmi_device":"HMI",
             "sync_policy":"option_a","s7plus_direction_policy":"native","auto_watch_enabled":false,"hmi_mode":"auto"}
            """;
        wire.Expect("POST /api/bindings", """{"ok":true,"binding":""" + binding + "}", binding);
        await api.SaveBindingAsync(new BindingInfo { BindingId = "b", Name = "Demo", PlcProjectPath = @"D:\p.ap21",
            HmiProjectPath = @"D:\p.MCS", HmiDevice = "HMI" });
        wire.Expect("POST /api/bindings/b/adopt-baseline", """{"ok":true,"binding_id":"b","adopted_count":0}""", "{}");
        await api.AdoptBaselineAsync("b");
        wire.Expect("POST /api/bindings/b/scan", """
            {"ok":true,"run_id":"r","plan":{"run_id":"r","binding_id":"b","policy":"option_a","generated_at":"t",
             "summary":{"total_items":1,"auto_apply_count":1,"require_confirm_count":0},
             "items":[{"item_id":"x","action":"ADD","execution_tier":"auto_apply","hmi_references":[]}]}}
            """, """{"trigger":"manual","force_full":false,"auto_execute_safe":false}""");
        var scan = await api.ScanAsync("b", new());
        wire.Expect("POST /api/bindings/b/apply",
            """{"ok":true,"run_id":"r","status":"applied","applied_count":1,"skipped_count":0}""",
            """{"run_id":"r","item_ids":["x"],"rename_modes":{},"dry_run":false}""");
        await api.ApplyAsync("b", new(scan.RunId, [scan.Plan.Items.Single().ItemId], new(), false));
        wire.Expect("POST /api/bindings/b/watch/start", """{"ok":true,"binding_id":"b","watching":true}""", "{}");
        await api.SetWatchAsync("b", true);
        wire.Expect("POST /api/bindings/b/watch/stop", """{"ok":true,"binding_id":"b","watching":false}""", "{}");
        await api.SetWatchAsync("b", false);
        const string restored = """{"ok":true,"backup_id":"s","restored_path":"D:\\p.MCS","sha256":"abc"}""";
        wire.Expect("POST /api/bindings/b/rollback/s", restored, "{}");
        await api.RollbackAsync("b", "s");
        wire.Expect("POST /api/bindings/b/rollback/s", restored, """{"force":true,"confirm_backup_id":"s"}""");
        await api.RollbackAsync("b", "s", true, default);

        byte[] csv = "canonical_key,hmi_var_name\nx,X"u8.ToArray();
        const string preview = """{"binding_id":"b","updates":[],"snapshot":"v1"}""";
        wire.Expect("POST /api/bindings/b/aliases/preview",
            """{"ok":true,"binding_id":"b","valid":true,"preview":""" + preview + "}", Convert.ToBase64String(csv));
        var result = await api.PreviewAliasesAsync("b", csv, default);
        wire.Expect("POST /api/bindings/b/aliases/apply", """{"ok":true,"binding_id":"b","applied_count":0}""",
            """{"preview":""" + preview + "}");
        await api.ApplyAliasesAsync("b", result, default);
        wire.Expect("DELETE /api/bindings/b", """{"ok":true,"deleted_id":"b"}""");
        await api.DeleteBindingAsync("b");
        wire.AssertComplete();
    }
}
