using System;
using System.Net;
using System.Net.Http;
using System.Text.Json;
using System.Threading.Tasks;
using PlcMcgsSync.App;
using PlcMcgsSync.SelfTest;

if (args.Length != 0) throw new ArgumentException("离线自检无需启动参数。");

int legacy = 0;
void Check(bool condition, string field)
{
    if (!condition) throw new Exception("回读失败 " + field);
    ++legacy;
}

async Task Reject<T>(Func<Task> operation, string expected) where T : Exception
{
    try { await operation(); }
    catch (T ex) when (ex.Message.Contains(expected, StringComparison.Ordinal)) { ++legacy; return; }
    throw new Exception("未拦截异常响应 " + expected);
}

using var wire = new ContractTransport(EngineApiClient.DefaultUrl);
using var http = new HttpClient(wire);
var direct = new EngineApiClient(http);
await Reject<EngineIdentityException>(() => direct.GetBindingsAsync(), "尚未确认");
wire.Expect("GET /api/health",
    """{"ok":true,"service":"PlcMcgsSync.Engine","version":"0.1.0","active_watchers":["b1"]}""");
await Reject<EngineIdentityException>(() => direct.HealthAsync(), "code_root");
await Reject<EngineIdentityException>(() => direct.SaveBindingAsync(new BindingInfo()), "尚未确认");
IEngineApi api = new EngineApiClient(http, new StartupOptions(EngineRoot: AppContext.BaseDirectory));
wire.Expect("GET /api/health", JsonSerializer.Serialize(new
{
    ok = true, service = "PlcMcgsSync.Engine", version = "0.1.0", active_watchers = new[] { "b1" },
    code_root = AppContext.BaseDirectory, db_path = @"D:\Mock\main.sqlite3", pid = 21,
    instance_id = "engine-21", python_executable = @"D:\Mock\python.exe", process_started_at = "2026-12-15T01:00:01Z"
}));
var health = await api.HealthAsync();
Check(health.Version == "0.1.0" && health.ActiveWatchers is ["b1"], "health");
Check(Display.VersionSummary("0.1.3", health) == "桌面发行版 v0.1.3    ·    引擎接口版本 0.1.0" &&
    Display.VersionSummary("0.1.3", health with { Version = "" }).EndsWith("未获取"), "N29 发行版与接口版本独立");
Check(EngineIdentity.SameInstance(health, health with { ActiveWatchers = [] }) &&
    !EngineIdentity.SameInstance(health, health with { InstanceId = "replacement" }) &&
    !EngineIdentity.SameInstance(health, health with { Pid = 22 }) &&
    !EngineIdentity.SameInstance(health, health with { ProcessStartedAt = "2026-12-15T02:00:01Z" }) &&
    !EngineIdentity.SameInstance(health, health with { DbPath = @"D:\Mock\other.sqlite3" }) &&
    !EngineIdentity.SameInstance(health, health with { PythonExecutable = @"D:\Mock\other.exe" }),
    "相同端口、相同进程号仍需核对实例、启动时间、台账和解释器");

const string fields = """
    "name":"试验台","plc_platform":"tia_portal","plc_project_path":"D:\\测试.ap21","plc_cpu":"PLC_1",
    "plc_filter":{"db":["DB_工艺"]},"hmi_platform":"mcgs_stu","hmi_project_path":"D:\\测试.MCS",
    "hmi_device":"设备1","hmi_mode":"auto","sync_policy":"option_b","s7plus_direction_policy":"tia","auto_watch_enabled":true
    """;
const string saved = """{"binding_id":"b1",""" + fields + "}";
const string receipt = """{"ok":true,"binding":""" + saved + "}";
var binding = new BindingInfo
{
    Name = "试验台", PlcProjectPath = @"D:\测试.ap21", PlcCpu = "PLC_1",
    PlcFilter = new() { ["db"] = JsonSerializer.SerializeToElement(new[] { "DB_工艺" }) },
    HmiProjectPath = @"D:\测试.MCS", HmiDevice = "设备1", SyncPolicy = "option_b",
    S7PlusDirectionPolicy = "tia", AutoWatchEnabled = true
};
wire.Expect("POST /api/bindings", receipt, "{" + fields + "}");
var created = await api.SaveBindingAsync(binding);
Check(created.BindingId == "b1" && created.S7PlusDirectionPolicy == "tia" && created.AutoWatchEnabled, "binding");
wire.Expect("POST /api/bindings", receipt, saved);
await api.SaveBindingAsync(created);
wire.Expect("GET /api/bindings", """{"ok":true,"bindings":[""" + saved + """
    ,{"binding_id":"b2","plc_filter_json":"{\"mode\":\"raw\"}","auto_watch_enabled":1}]}
    """);
var list = await api.GetBindingsAsync();
Check(list.Length == 2 && list[0].HmiProjectPath == binding.HmiProjectPath &&
    list[1].PlcFilter["mode"].GetString() == "raw" && list[1].AutoWatchEnabled, "bindings / plc_filter_json");
wire.Expect("DELETE /api/bindings/a%2Fb%20%23", """{"ok":true,"deleted_id":"a/b #"}""");
Check(await api.DeleteBindingAsync("a/b #") == "a/b #", "deleted_id");

const string summary = """
    {"total_items":3,"auto_apply_count":1,"require_confirm_count":2,"by_action":{"ADD":1,"RENAME_CANDIDATE":1,"DELETE":1}}
    """;
const string plan = """
    {"run_id":"r1","binding_id":"b1","policy":"option_a","generated_at":"2026-12-12T04:40:00Z","summary":
    """ + summary + """
    ,"items":[
      {"item_id":"i1","action":"ADD","execution_tier":"auto_apply","symbolic_path":"DB_工艺.A","hmi_references":[]},
      {"item_id":"i2","action":"RENAME_CANDIDATE","execution_tier":"require_confirm",
       "canonical_key":"tia::DB_工艺.T","symbolic_path":"DB_工艺.T","old_symbolic_path":"DB_工艺.T1",
       "hmi_var_name":"温度","alias_locked":true,"old_type":"Int16","new_type":"Int16","old_comment":"旧",
       "new_comment":"新","old_access":"RW","new_access":"RO","confidence":0.95,"requires_reference_check":false,"reason":"PLC 路径相似"},
      {"item_id":"i3","action":"DELETE","execution_tier":"require_confirm","requires_reference_check":true,
       "reference_checked":true,"hmi_references":["总览",{"page":"工艺画面","control":"数值框"}]}
    ]}
    """;
const string scan = """{"ok":true,"run_id":"r1","plan":""" + plan + ""","auto_applied_result":null}""";
const string manual = """{"trigger":"manual","force_full":false,"auto_execute_safe":false}""";
wire.Expect("POST /api/bindings/b1/scan", scan, manual);
var result = await api.ScanAsync("b1", new());
var diff = result.Plan.Items;
Check(result.AutoAppliedResult is null && diff.Length == 3 && result.Plan.Summary.ByAction?["ADD"] == 1 &&
    result.Plan.Summary.RequireConfirmCount == 2 && result.Plan.Summary.AutoApplyCount == 1, "SyncPlan.summary");
Check(diff[0].HmiReferences is [] && diff[1].HmiReferences is null &&
    diff[2].RequiresReferenceCheck && diff[2].ReferenceChecked == true && diff[2].HmiReferences is ["总览", var detail] &&
    detail.Contains("工艺画面") && detail.Contains("数值框"), "hmi_references");
Check(diff[1] is { AliasLocked: true, Action: "RENAME_CANDIDATE", ExecutionTier: "require_confirm",
    Confidence: 0.95, OldSymbolicPath: "DB_工艺.T1", SymbolicPath: "DB_工艺.T", HmiVarName: "温度",
    OldType: "Int16", NewType: "Int16", OldAccess: "RW", NewAccess: "RO",
    OldComment: "旧", NewComment: "新", Reason: "PLC 路径相似" }, "DiffItem");
wire.Expect("POST /api/bindings/b1/scan", scan.Replace("null", """{"applied_count":1}"""),
    """{"trigger":"watch","raw_root":"D:\\缓存","force_full":true,"auto_execute_safe":true}""");
var watched = await api.ScanAsync("b1", new("watch", @"D:\缓存", true, true));
Check(watched.AutoAppliedResult?.GetProperty("applied_count").GetInt32() == 1, "auto_applied_result");

wire.Expect("POST /api/bindings/b1/apply",
    """{"ok":true,"run_id":"r1","status":"dry_run","applied_count":0,"skipped_count":0,"backup_id":null,"details":[]}""",
    """{"run_id":"r1","item_ids":["i2"],"rename_modes":{"i2":"keep_hmi_alias"},"dry_run":true}""");
var dry = await api.ApplyAsync("b1", ReviewRow.Request("r1", [new ReviewRow(diff[1], true, false) { Selected = true }], true));
Check(dry.Status == "dry_run" && dry.BackupId is null, "dry_run");
wire.Expect("POST /api/bindings/b1/apply",
    """{"ok":true,"binding_id":"other","run_id":"r1","status":"dry_run","applied_count":0,"skipped_count":0}""",
    """{"run_id":"r1","item_ids":["i1"],"rename_modes":{},"dry_run":true}""");
await Reject<JsonException>(() => api.ApplyAsync("b1", new("r1", ["i1"], new(), true)), "不匹配");
wire.Expect("POST /api/bindings/b1/apply",
    """{"ok":true,"run_id":"r1","status":"applied","applied_count":2,"skipped_count":0,"backup_id":"s1","details":[{"item_id":"i2"}]}""",
    """{"run_id":"r1","item_ids":["i1","i2"],"rename_modes":{"i2":"keep_hmi_alias"},"dry_run":false}""");
var apply = await api.ApplyAsync("b1", new("r1", ["i1", "i2"], new() { ["i2"] = "keep_hmi_alias" }, false));
Check(apply is { Status: "applied", AppliedCount: 2, SkippedCount: 0, BackupId: "s1" }
    && apply.Details?[0].GetProperty("item_id").GetString() == "i2", "apply");

const string history = """
    {"ok":true,"runs":[{"run_id":"r1","binding_id":"b1","trigger":"watch","policy":"option_a",
    "status":"pending_confirmation","applied_ids":["i1"],"started_at":"2026-12-12T04:40:00Z",
    """;
foreach (var payload in new[]
{
    "\"plan\":" + plan,
    "\"plan_json\":" + JsonSerializer.Serialize(plan) + ",\"summary_json\":" + JsonSerializer.Serialize(summary),
    "\"plan_json\":" + plan + ",\"summary_json\":" + summary
})
{
    wire.Expect("GET /api/bindings/b1/runs", history + payload + "}]}");
    var runs = await api.GetRunsAsync("b1");
    Check(runs is [{ RunId: "r1", Status: "pending_confirmation", Summary.TotalItems: 3, Plan.Items.Length: 3, AppliedIds: ["i1"] }],
        "runs / plan_json");
}

// Exercise both plan readers. Only the first object unambiguously identifies this device.
const string devicePlan = """
    {"run_id":"r1","binding_id":"b1","policy":"option_a","summary":{"total_items":2},
     "items":[{"item_id":"first","action":"ADD","hmi_references":[]},
       {"item_id":"second","action":"DELETE","execution_tier":"auto_apply","blocked_by_references":true,
        "hmi_references":[
          {"window":"设备窗口","full_path":["TCP","Dev","2"],"device_name":"2"},
          "MCGS.设备窗口.TCP.Dev.2",
          {"window":"设备窗口","full_path":["TCP.Dev","2"]},
          {"window":"设备窗口","full_path":["TCP","Dev.2"]},
          {"window":"画面","full_path":["TCP","Dev","2"]},
          {"window":"设备窗口","full_path":["TCP","Dev","2"],"device_name":"3"},
          {"window":"设备窗口","full_path":["TCP","Dev",2]},
          {"window":"设备窗口","full_path":["TCP","Dev","2"],"script":"运行"}]}]}
    """;
wire.Expect("POST /api/bindings/b1/scan", """{"ok":true,"run_id":"r1","plan":""" + devicePlan + "}", manual);
wire.Expect("GET /api/bindings/b1/runs", history + "\"plan_json\":" + JsonSerializer.Serialize(devicePlan) + "}]}");
foreach (var received in new[] { (await api.ScanAsync("b1", new())).Plan, (await api.GetRunsAsync("b1"))[0].Plan! })
{
    var resolved = ReviewRow.ForDevice(received, "2", ["TCP", "Dev", "2"]);
    var reviewed = new ReviewRow(resolved.Items[1], true, false);
    Check(reviewed is { OwnDeviceBinding: true, ReferenceCount: 7, Safe: false, Selected: false } &&
        reviewed.Item.HmiReferences![0] == "MCGS.设备窗口.TCP.Dev.2" && reviewed.ReferenceLines.Length == 8,
        "扫描与历史只扣除完整匹配的结构化设备，保留扁平、异父、画面、脚本和无效身份");
    var switched = ReviewRow.ForDevice(resolved, "2", ["TCP.Dev", "2"]);
    Check(switched.Items[1].HmiReferences is { Length: 7 } refs &&
        refs[0] == received.Items[1].HmiReferences![0] && refs[1] == "MCGS.设备窗口.TCP.Dev.2" &&
        ReviewRow.ForDevice(switched, null).Items[1].HmiReferences is { Length: 8 },
        "切换设备时恢复原始分段及顺序，始终保留同文扁平引用");
}

wire.Expect("GET /api/events?since_id=4200000000", """
    {"ok":true,"events":[
      {"id":4200000001,"binding_id":"b1","run_id":"r1","kind":"auto_synced","title":"自动同步","message":"1 项","created_at":"t"},
      {"id":4200000002,"binding_id":"b1","run_id":"r1","kind":"confirm_required","title":"确认","message":"2 项","created_at":"t"},
      {"id":4200000003,"binding_id":"b1","run_id":null,"kind":"watch_error","title":"监控失败","message":"不可读","created_at":"t"}
    ]}
    """);
var events = await api.GetEventsAsync(4200000000);
Check(events is [{ Id: 4200000001, Kind: "auto_synced" }, { RunId: "r1", Kind: "confirm_required" },
    { RunId: "", Kind: "watch_error", Message: "不可读" }], "events");

const string original = "监控失败\r\n  第一行\r第二行\n\n第三行\u2028第四行\u2029";
var alert = events[2] with { Message = original };
Check(Display.SingleLine(alert.Message) == "监控失败 第一行 第二行 第三行 第四行" && alert.Message == original,
    "活动和状态栏折叠换行，保留提示框原文");
Check(Display.SingleLine("工程 A    ·    已扫描") == "工程 A    ·    已扫描", "保留单行内的分隔空白");
Check(Display.SingleLine("\t\r\n") == "" && Display.SingleLine(null) == "", "空活动消息");
string longMessage = new string('警', 10000);
Check(Display.SingleLine(longMessage + "\n详情") == longMessage + " 详情", "长消息仅在界面按可用宽度省略");
var connected = new DateTimeOffset(2026, 12, 14, 9, 0, 0, TimeSpan.FromHours(8));
bool Live(string stamp, int elapsedSeconds = 3) => Display.IsLiveEvent(alert with { CreatedAt = stamp },
    connected, connected.AddSeconds(elapsedSeconds));
Check(!Live("2026-12-14T06:00:00+08:00"), "数小时前的监控错误仅供查看");
Check(!Live("2026-12-14T00:59:59Z"), "连接前一秒的事件也属于历史");
Check(Live("2026-12-14T01:00:01Z") && Live("2026-12-14T09:00:02+08:00"), "当前会话实时监控错误");
Check(!Live("2026-12-14T09:00:01+08:00", 7200), "延迟回放不覆盖当前操作结果");
Check(!Live("t") && !Live("2026-12-14T01:00:05Z"), "时间未知或异常时不报实时错误");

wire.Expect("POST /api/bindings/b1/watch/start", """{"ok":true,"binding_id":"b1","watching":true}""", "{}");
Check(await api.SetWatchAsync("b1", true) == new WatchResult("b1", true), "watch/start");
wire.Expect("POST /api/bindings/b1/watch/stop", """{"ok":true,"binding_id":"b1","watching":false}""", "{}");
Check(await api.SetWatchAsync("b1", false) == new WatchResult("b1", false), "watch/stop");

wire.Expect("GET /api/bindings/b1/backups", """
    {"ok":true,"backups":[{"backup_id":"s1","binding_id":"b1","source_path":"D:\\测试.MCS","backup_path":"D:\\快照.MCS",
    "source_sha256":"ff01","bak_path":"D:\\测试.bak","created_at":"2026-12-12T04:40:00Z","restored_at":null}]}
    """);
Check(await api.GetBackupsAsync("b1") is [{ BackupId: "s1", SourceSha256: "ff01", BakPath: @"D:\测试.bak",
    CreatedAt: "2026-12-12T04:40:00Z", RestoredAt: null }], "backups");
wire.Expect("POST /api/bindings/b1/rollback/s%231",
    """{"ok":true,"backup_id":"s#1","restored_path":"D:\\测试.MCS","sha256":"ff01"}""", "{}");
Check(await api.RollbackAsync("b1", "s#1") == new RollbackResult("s#1", @"D:\测试.MCS", "ff01"), "rollback");

wire.Expect("POST /api/bindings/b1/scan", scan.Replace("b1", "other"), manual);
await Reject<JsonException>(() => api.ScanAsync("b1", new()), "不匹配");
wire.Expect("POST /api/bindings/b1/scan", scan.Replace("i2", "i1"), manual);
await Reject<JsonException>(() => api.ScanAsync("b1", new()), "重复");
wire.Expect("GET /api/bindings/b1/backups", """{"ok":true,"backups":[{"binding_id":"other","backup_id":"s1"}]}""");
await Reject<JsonException>(() => api.GetBackupsAsync("b1"), "不匹配");
wire.Expect("POST /api/bindings/b1/rollback/s1", """{"ok":true,"backup_id":"s2"}""", "{}");
await Reject<JsonException>(() => api.RollbackAsync("b1", "s1"), "恢复结果不完整");
await Reject<ArgumentException>(() => api.ApplyAsync("b1", new("r1", [], new(), false)), "勾选要同步的变量");
wire.Expect("GET /api/health", """{"ok":false,"error":"暂不可用"}""");
await Reject<InvalidOperationException>(() => api.HealthAsync(), "暂不可用");
await Reject<EngineIdentityException>(() => api.GetBindingsAsync(), "尚未确认");
wire.Expect("GET /api/health", """{"ok":false,"error":"引擎忙"}""", code: HttpStatusCode.ServiceUnavailable);
await Reject<HttpRequestException>(() => api.HealthAsync(), "引擎忙");
wire.Expect("GET /api/health", "unavailable", code: HttpStatusCode.BadGateway);
await Reject<HttpRequestException>(() => api.HealthAsync(), "502");
wire.Expect("GET /api/health", "{}");
await Reject<JsonException>(() => api.HealthAsync(), "操作是否成功");
wire.AssertComplete();
Console.WriteLine($"PASS  §6.2  12/12 routes  |  {wire.Count} mock HTTP exchanges  |  no network");
var notifications = NotificationTests.Run();
Console.WriteLine($"PASS  notification preferences + tray menu and balloons  |  {notifications} checks");
var alwaysOnTop = AlwaysOnTopTests.Run();
Console.WriteLine($"PASS  always on top + shared preferences and tray  |  {alwaysOnTop} checks");
var launcher = EngineLauncherTests.Run() + await ServiceConnectionTests.RunAsync();
Console.WriteLine($"PASS  portable Python + service startup  |  {launcher} checks  |  no network or service process");
var flexible = await DesktopCompatibilityTests.RunAsync();
var wording = WordingTests.Run();
Console.WriteLine($"PASS  plain Chinese and service messages  |  {wording} checks");
var platforms = PlatformTests.Run();
var modes = await ModeTests.RunAsync();
var execution = ExecutionModeTests.Run();
var reports = ReportTests.Run();
var product = await UpgradeTests.RunAsync();
var races = await SessionRaceTests.RunAsync(Check);
Console.WriteLine($"PASS  N13 delayed probes, conflicts and stale forms  |  {races} mock HTTP exchanges");
var tray = await TrayBaselineTests.RunAsync();
var driverApi = await DriverApiTests.RunAsync();
var cpus = await PlcCpuTests.RunAsync();
var reviewPolicy = await ReviewPolicyTests.RunAsync();
var workflow = await ScanWorkflowTests.RunAsync();
var reviewSelection = ReviewSelectionTests.Run();
var views = await ViewIdentityTests.RunAsync();
var restores = await RestoreHistoryTests.RunAsync();
Console.WriteLine($"PASS  N22 restore history  |  {restores.Checks} checks  |  {restores.Exchanges} mock HTTP exchanges");
Console.WriteLine($"PASS  P2-17 + N22 delayed review, selection and page changes  |  {views.Checks} checks  |  {views.Exchanges} mock HTTP exchanges");
var matrix = DriverMatrixTests.Run();
var selection = DriverSelectionTests.Run();
Console.WriteLine($"PASS  v1 {legacy} | platforms {platforms} | reports {reports} | modes + port + 8 bindings {product.Checks}");
Console.WriteLine($"PASS  tray + orphan cleanup + adopt-baseline {tray.Checks} checks");
Console.WriteLine($"PASS  §6.3  2/2 routes  |  HTTP {driverApi.Checks}  |  matrix {matrix}  |  device selection {selection}");
Console.WriteLine($"PASS  §6.4  CPU inspection + optional CPU names  |  {cpus.Checks} checks  |  {cpus.Exchanges} mock HTTP exchanges");
Console.WriteLine($"PASS  §6.5 + §6.8  review, references and native names  |  {reviewPolicy.Checks} checks  |  {reviewPolicy.Exchanges} mock HTTP exchange");
Console.WriteLine($"PASS  §6.6  execution modes + driver capability + native F4  |  {modes.Checks} checks  |  {modes.Exchanges} mock HTTP exchanges");
Console.WriteLine($"PASS  §6.6  execution evidence  |  {execution} checks");
Console.WriteLine($"PASS  §6.8  preview and one-click sync  |  {workflow.Checks} checks  |  {workflow.Exchanges} mock HTTP exchanges");
Console.WriteLine($"PASS  review selection and filtered header states  |  {reviewSelection} checks");
Console.WriteLine($"PASS  offline {legacy + flexible.Checks + platforms + modes.Checks + execution + reports + product.Checks + tray.Checks + driverApi.Checks + matrix + selection + cpus.Checks + reviewPolicy.Checks + workflow.Checks + reviewSelection + wording + notifications + alwaysOnTop + launcher + views.Checks + restores.Checks} checks  |  {wire.Count + flexible.Exchanges + product.Exchanges + tray.Exchanges + driverApi.Exchanges + cpus.Exchanges + reviewPolicy.Exchanges + modes.Exchanges + workflow.Exchanges + views.Exchanges + restores.Exchanges + races} mock HTTP exchanges");
