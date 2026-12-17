using System;
using System.Net;
using System.Net.Http;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class SessionRaceTests
{
    private sealed class DelayNext(ContractTransport wire) : DelegatingHandler(wire)
    {
        internal TaskCompletionSource? Gate;

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            var gate = Interlocked.Exchange(ref Gate, null);
            var response = await base.SendAsync(request, ct);
            if (gate != null) await gate.Task.WaitAsync(ct);
            return response;
        }
    }

    internal static async Task<int> RunAsync(Action<bool, string> check)
    {
        var local = new StartupOptions(28746, EngineRoot: AppContext.BaseDirectory);
        var wire = new ContractTransport(local.Address);
        var delayed = new DelayNext(wire);
        using var http = new HttpClient(delayed) { BaseAddress = local.Endpoint, Timeout = TimeSpan.FromSeconds(10) };
        var api = new EngineApiClient(http, local);
        void ExpectHealth(string instance) =>
            wire.Expect("GET /api/health", JsonSerializer.Serialize(new
            {
                ok = true, service = "PlcMcgsSync.Engine", version = "0.1.0", active_watchers = Array.Empty<string>(),
                code_root = local.EngineRoot, db_path = @"D:\Mock\state.db", pid = 11, instance_id = instance,
                python_executable = @"D:\Mock\python.exe", process_started_at = "2026-12-17T02:00:00Z"
            }));
        Task<HealthInfo> Probe(string instance)
        {
            ExpectHealth(instance);
            return api.HealthAsync();
        }
        async Task Reject(Task request, string label)
        {
            try { await request; }
            catch (EngineIdentityException ex)
            {
                check(ex.InstanceChanged, label);
                return;
            }
            throw new InvalidOperationException(label);
        }

        await Probe("a");
        var editor = api.CurrentSession;
        await Probe("a");
        check(ReferenceEquals(editor, api.CurrentSession), "同一实例轮询不应使编辑中的表单失效");
        const string draft = """
            {"binding_id":"b","name":"Demo","plc_platform":"tia_portal","plc_project_path":"D:\\demo.ap21","plc_cpu":"",
             "plc_filter":{},"hmi_platform":"mcgs_stu","hmi_project_path":"D:\\demo.MCS","hmi_device":"设备",
             "sync_policy":"option_a","s7plus_direction_policy":"native","auto_watch_enabled":false,"hmi_mode":"auto"}
            """;
        ExpectHealth("a");
        wire.Expect("POST /api/bindings", """{"ok":true,"binding":""" + draft + "}", draft);
        var original = new BindingInfo { BindingId = "b", Name = "Demo", PlcProjectPath = @"D:\demo.ap21",
            HmiProjectPath = @"D:\demo.MCS", HmiDevice = "设备" };
        check((await api.SaveFromEditorAsync(original, editor, default)).BindingId == "b",
            "长时间编辑后复核原实例再提交表单");
        var release = delayed.Gate = new(TaskCreationOptions.RunContinuationsAsynchronously);
        var oldHealth = Probe("a");
        check(!oldHealth.IsCompleted && delayed.Gate == null, "已收到旧探测，暂缓交付回执");
        wire.Expect("GET /api/bindings/b/runs", "conflict", code: HttpStatusCode.Conflict);
        await Reject(api.GetHistoryRunsAsync("b", default), "历史接口不得把实例冲突降级为读取警告");
        release.SetResult();
        await Reject(oldHealth, "旧探测不能恢复已撤销会话");
        check(api.RequiresReconnect, "必须重新核验");
        await Reject(api.SetWatchAsync("b", true), "复核前不发送写请求");
        await Probe("b");
        await Reject(api.SaveFromEditorAsync(new BindingInfo(), editor, default), "重连后原表单仍不可提交");
        check(!api.RequiresReconnect, "拒绝旧表单不撤销新会话");

        release = delayed.Gate = new(TaskCreationOptions.RunContinuationsAsynchronously);
        wire.Expect("GET /api/bindings", "", code: HttpStatusCode.Conflict);
        var oldConflict = api.GetBindingsAsync();
        check(!oldConflict.IsCompleted && delayed.Gate == null, "暂缓旧实例冲突回执");
        await Reject(Probe("c"), "主动探测发现实例更换");
        await Probe("c");
        var current = api.CurrentSession;
        release.SetResult();
        await Reject(oldConflict, "延迟冲突只撤销原实例");
        check(ReferenceEquals(api.CurrentSession, current) && !api.RequiresReconnect, "新实例仍有效");
        wire.Expect("GET /api/bindings", """{"ok":true,"bindings":[]}""");
        check((await api.GetBindingsAsync()).Length == 0, "新实例允许读取");
        wire.Expect("GET /api/health",
            """{"ok":true,"service":"PlcMcgsSync.Engine","version":"0.1.2","active_watchers":[]}""");
        await Reject(api.SaveFromEditorAsync(new BindingInfo(), current, default), "旧版服务接手端口时，表单提交前即拦截");
        check(api.RequiresReconnect, "不向忽略身份头的旧监听进程发送表单");
        wire.AssertComplete();
        return wire.Count;
    }
}
