using System;
using System.Collections.Generic;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class PlcCpuTests
{
    public static async Task<(int Checks, int Exchanges)> RunAsync()
    {
        int checks = 0;
        void Check(bool value, string step)
        {
            if (!value) throw new InvalidOperationException("查找 CPU 自检失败 · " + step);
            ++checks;
        }

        using var wire = new ContractTransport();
        using var http = wire.CreateClient();
        IEngineApi api = new EngineApiClient(http);

        foreach (var (platform, extension) in new[]
        {
            ("tia_portal", "ap21"), ("inovance_ifa", "inoapp"), ("tabular_plc", "csv"), ("codesys_plcopen", "xml")
        })
        {
            var draft = new BindingInfo
            {
                Name = "自动识别", PlcPlatform = platform, PlcProjectPath = $@"D:\自检\温控.{extension}",
                PlcCpu = "  ", HmiProjectPath = @"D:\自检\温控.MCS", HmiDevice = "设备0"
            };
            var options = new PlatformOptions();
            Check(options.Prepare(new BindingInfo(), draft, out var valid) == null && valid.PlcCpu == "",
                platform + " 新建时允许留空");
            object filter = platform == "inovance_ifa" ? new { ifa_mode = "offline", ifa_addr = PlatformOptions.LocalAddress } : new { };
            var request = JsonSerializer.Serialize(new
            {
                name = "自动识别", plc_platform = platform, plc_project_path = draft.PlcProjectPath,
                plc_cpu = "", plc_filter = filter, hmi_platform = "mcgs_stu", hmi_project_path = draft.HmiProjectPath,
                hmi_device = "设备0", hmi_mode = "auto", sync_policy = "option_a", s7plus_direction_policy = "native", auto_watch_enabled = false
            });
            var saved = request[..^1] + ""","binding_id":"auto"}""";
            wire.Expect("POST /api/bindings", """{"ok":true,"binding":""" + saved + "}", request);
            var actual = await api.SaveBindingAsync(valid);
            Check(actual.PlcCpu == "" && new BindingRow(actual, false).Plc.Contains("自动识别"),
                platform + " 提交空字符串并显示自动识别");
            Check(options.Prepare(actual, actual with { PlcCpu = "  CPU_B  " }, out var selected) == null
                && selected.PlcCpu == "CPU_B" && new BindingRow(selected, false).Plc.Contains("CPU_B"),
                platform + " 编辑时保留明确选择");
            Check(options.Prepare(selected, selected with { PlcCpu = "" }, out var cleared) == null
                && cleared.PlcCpu == "" && cleared.BindingId == "auto", platform + " 编辑时可清空 CPU 名称");
        }

        const string route = "POST /api/plc/inspect-cpus";
        const string path = @"D:\自检\温控.ap21";
        var original = new BindingInfo
        {
            PlcFilter = new()
            {
                ["raw_root"] = JsonSerializer.SerializeToElement(@"D:\自检\导出"),
                ["--collector-path"] = JsonSerializer.SerializeToElement("local"),
                ["include_containers"] = JsonSerializer.SerializeToElement(new[] { "DB_工艺" })
            }
        };
        var optionsTia = new PlatformOptions();
        Check(optionsTia.PrepareCpuInspection(original, PlatformOptions.Tia, $" \"{path}\" ", out var source) == null &&
            source.PlcProjectPath == path && !source.PlcFilter.ContainsKey("--collector-path") && !source.PlcFilter.ContainsKey("raw_root") &&
            source.PlcFilter["include_containers"][0].GetString() == "DB_工艺" && original.PlcFilter.Count == 3,
            "无需填写工程名称和触摸屏设置即可查找 CPU，不提交服务私有采集器和回放路径，不改变原工程设置");
        Check(optionsTia.PrepareCpuInspection(original, PlatformOptions.Tia, "x.ap21", out _)?.Field ==
            nameof(BindingInfo.PlcProjectPath), "查找 CPU 前核对工程路径");
        var optionsIfa = new PlatformOptions(Gvls: "GVL_A, GVL_B", UseOpenApi: true);
        Check(optionsIfa.PrepareCpuInspection(original, PlatformOptions.Ifa, @"D:\自检\工程.v1\", out var offline) == null &&
            offline.PlcFilter["ifa_addr"].GetString() == PlatformOptions.LocalAddress && offline.PlcFilter["ifa_mode"].GetString() == "openapi" &&
            offline.PlcFilter["include_gvls"].GetArrayLength() == 2 && optionsIfa.UseOpenApi,
            "iFA 查找 CPU 使用配置的接口地址和当前全局变量表，保留监控采集设置");
        var optionsCsv = new PlatformOptions(Vendor: "modbus", Prefixes: "泵");
        Check(optionsCsv.PrepareCpuInspection(original, PlatformOptions.Table, @"D:\自检\变量.csv", out var table) == null &&
            !table.PlcFilter.ContainsKey("--collector-path") && table.PlcFilter["vendor"].GetString() == "modbus" &&
            table.PlcFilter["include_prefixes"][0].GetString() == "泵", "从变量表查找时使用当前厂商和变量名开头");
        const string attach = """
            {"plc_platform":"tia_portal","plc_project_path":"D:\\自检\\温控.ap21","allow_headless_open":false,"plc_filter":{}}
            """;
        const string single = """
            {"ok":true,"plc_platform":"tia_portal","plc_project_path":"D:\\自检\\温控.ap21","access_mode":"attach",
             "cpu_count":1,"recommended_cpu":"PLC_1","elapsed_ms":1820,"note":"",
             "cpus":[{"name":"PLC_1","db_count":12,"tag_table_count":1,"udt_count":5,"summary":"12 个 DB · 1 个变量表 · 5 个 UDT"}]}
            """;
        wire.Expect(route, single, attach);
        var one = await api.InspectPlcCpusAsync("tia_portal", path);
        Check(one is { Ok: true, IsFallback: false, AccessMode: "attach", PlcPlatform: "tia_portal",
            PlcProjectPath: path, CpuCount: 1, RecommendedCpu: "PLC_1", ElapsedMs: 1820 }, "默认连接到已打开的博图工程查找单台 CPU");
        Check(one.Cpus is [{ Name: "PLC_1", DbCount: 12, TagTableCount: 1, UdtCount: 5,
            Summary: "12 个 DB · 1 个变量表 · 5 个 UDT" }], "CPU 名称与统计字段");
        const string description = "12 个数据块 · 1 个变量表 · 5 个自定义类型";
        Check(one.InitialSelection("旧 CPU")?.Name == "PLC_1" &&
            (one.Cpus[0] with { Summary = "" }).Description == description,
            "唯一 CPU 自动回填并能从计数生成中文说明");
        Check(one.Cpus[0].Description == description, "服务返回的 CPU 统计按中文显示，原始摘要保留");
        wire.Expect(route, single.Replace("\"note\":\"\"", "\"note\":\"请在博图中保存后再扫描。\""), attach);
        Check((await api.InspectPlcCpusAsync("tia_portal", path)).Note == "请在博图中保存后再扫描。",
            "查找单台 CPU 保留未保存工程提示");

        const string multiple = """
            {"ok":true,"plc_platform":"tia_portal","plc_project_path":"D:\\自检\\温控.ap21","access_mode":"headless",
             "cpu_count":2,"recommended_cpu":"","elapsed_ms":32500,"note":"请指定一台 CPU",
             "cpus":[{"name":"PLC_1","db_count":2,"tag_table_count":1,"udt_count":0,"summary":"2 个 DB"},
                     {"name":"PLC_2","db_count":7,"tag_table_count":2,"udt_count":3,"summary":"7 个 DB"}]}
            """;
        const string headless = """
            {"plc_platform":"tia_portal","plc_project_path":"D:\\自检\\温控.ap21","allow_headless_open":true,
             "plc_filter":{"include_containers":["DB_工艺"]}}
            """;
        wire.Expect(route, multiple, headless);
        var many = await api.InspectPlcCpusAsync("tia_portal", path, true,
            new() { ["include_containers"] = JsonSerializer.SerializeToElement(new[] { "DB_工艺" }) });
        Check(many is { CpuCount: 2, AccessMode: "headless", Note: "请指定一台 CPU" } &&
            string.IsNullOrEmpty(many.RecommendedCpu) && many.Cpus is [{ Name: "PLC_1" }, { Name: "PLC_2", DbCount: 7 }],
            "明确允许后台只读打开后查找，并保留多个选项");
        Check(many.InitialSelection("") == null && many.InitialSelection("旧 CPU") == null &&
            many.InitialSelection("  PLC_2 ") == many.Cpus[1], "多台不默认选第一项，编辑时可匹配原选择");
        wire.Expect(route, """
            {"ok":true,"plc_platform":"tia_portal","plc_project_path":"D:\\自检\\温控.ap21","access_mode":"attach",
             "cpu_count":0,"recommended_cpu":"","cpus":[],"elapsed_ms":23,"note":"未识别到 CPU"}
            """, attach);
        var empty = await api.InspectPlcCpusAsync("tia_portal", path);
        Check(empty.InitialSelection("") == null && empty.Note == "未识别到 CPU" && !empty.IsFallback,
            "零台时显示本地服务提示，不回填名称");

        wire.Expect(route, "Not Found", attach, HttpStatusCode.NotFound);
        var fallback = await api.InspectPlcCpusAsync("tia_portal", path);
        Check(fallback is { Ok: false, IsFallback: true, CpuCount: 0, Cpus: [], Note: { } note } &&
            note.Contains("更新服务") && note.Contains("手动填写 CPU 名称"), "旧版服务提示手动填写，不虚构 CPU");

        async Task ExpectFailure<T>(string payload, string reason, Func<T, bool> matches,
            HttpStatusCode code = HttpStatusCode.OK) where T : Exception
        {
            wire.Expect(route, payload, attach, code);
            try { await api.InspectPlcCpusAsync("tia_portal", path); }
            catch (T ex) { Check(matches(ex), reason); return; }
            throw new InvalidOperationException("未拒绝异常 CPU 回执 · " + reason);
        }
        await ExpectFailure<InvalidOperationException>("""{"ok":false,"error":"请在博图打开该工程"}""",
            "保留本地服务建议", ex => ex.Message.Contains("请在博图打开该工程"));
        await ExpectFailure<HttpRequestException>("""{"ok":false,"error":"探测服务正忙"}""",
            "非 404 不降级", ex => ex.StatusCode == HttpStatusCode.ServiceUnavailable && ex.Message.Contains("探测服务正忙"),
            HttpStatusCode.ServiceUnavailable);
        await ExpectFailure<JsonException>(single.Replace("温控.ap21", "其他.ap21"), "回执工程不匹配", _ => true);
        await ExpectFailure<JsonException>(single.Replace("tia_portal", "inovance_ifa"), "回执平台不匹配", _ => true);
        await ExpectFailure<JsonException>(single.Replace("\"cpu_count\":1", "\"cpu_count\":2"), "数量与清单不符", _ => true);
        await ExpectFailure<JsonException>(multiple.Replace("headless", "attach").Replace("PLC_2", "PLC_1"),
            "重复 CPU 名称", _ => true);
        await ExpectFailure<JsonException>(single.Replace("PLC_1", "  "), "空 CPU 名称", _ => true);
        await ExpectFailure<JsonException>(single.Replace("attach", "headless"), "未允许后台打开时拒绝相关回执", _ => true);
        await ExpectFailure<JsonException>(single.Replace("\"db_count\":12", "\"db_count\":-1"), "无效 DB 数量", _ => true);

        async Task RejectProbe(string platform, string mode, string requested, string returned, string reason,
            string? replyPlatform = null)
        {
            var filter = new Dictionary<string, JsonElement>();
            if (mode.Length != 0) filter["ifa_mode"] = JsonSerializer.SerializeToElement(mode);
            if (mode == "openapi") filter["ifa_addr"] = JsonSerializer.SerializeToElement(PlatformOptions.LocalAddress);
            var request = JsonSerializer.Serialize(new
            {
                plc_platform = platform, plc_project_path = requested, allow_headless_open = false, plc_filter = filter
            });
            var response = JsonSerializer.Serialize(new
            {
                ok = true, plc_platform = replyPlatform ?? platform, plc_project_path = returned,
                access_mode = mode == "openapi" ? "openapi" : "offline", cpu_count = 1, cpus = new[] { new { name = "CPU_A" } }
            });
            wire.Expect(route, response, request);
            try { await api.InspectPlcCpusAsync(platform, requested, plcFilter: filter); }
            catch (JsonException) { ++checks; return; }
            throw new InvalidOperationException("未拒绝异常 CPU 回执 · " + reason);
        }

        const string ifaPath = @"D:\自检\生产线.inoapp";
        await RejectProbe(PlatformOptions.Ifa, "openapi", ifaPath, "", "指定了 iFA 工程却返回空路径");
        await RejectProbe(PlatformOptions.Ifa, "openapi", "", ifaPath, "空路径 iFA 请求却返回其他工程");
        await RejectProbe(PlatformOptions.Ifa, "openapi", "", "\"\"", "带引号的空值不能冒充明确的空路径");
        await RejectProbe(PlatformOptions.Ifa, "openapi", "", "", "空路径 iFA 回执平台不匹配", PlatformOptions.Tia);
        await RejectProbe(PlatformOptions.Ifa, "offline", "", "", "离线 iFA 请求与回执路径均为空");
        await RejectProbe(PlatformOptions.Ifa, "", "", "", "未指定 OpenApi 的 iFA 空路径回执");
        await RejectProbe(PlatformOptions.Tia, "openapi", "", "", "其他平台携带 iFA 模式不能接受空路径回执");

        foreach (var (platform, project, expected) in new[]
        {
            ("inovance_ifa", @"D:\自检\生产线.inoapp", "EVO521_Main"),
            ("tabular_plc", @"D:\自检\变量表.csv", "分组1"),
            ("codesys_plcopen", @"D:\自检\控制器.xml", "Controller_A")
        })
        {
            var request = JsonSerializer.Serialize(new
            {
                plc_platform = platform, plc_project_path = project, allow_headless_open = false, plc_filter = new { }
            });
            var response = JsonSerializer.Serialize(new
            {
                ok = true, plc_platform = platform, plc_project_path = project, access_mode = "offline",
                cpu_count = 1, recommended_cpu = expected, elapsed_ms = 100, note = "",
                cpus = new[] { new { name = expected, db_count = 0, tag_table_count = 2, udt_count = 0, summary = "2 个表" } }
            });
            wire.Expect(route, response, request);
            var inventory = await api.InspectPlcCpusAsync(platform, project);
            Check(inventory is { Ok: true, AccessMode: "offline", CpuCount: 1 } && inventory.RecommendedCpu == expected
                && inventory.Cpus.Single().Name == expected, platform + " 离线 CPU 清单");
            Check(inventory.InitialSelection("")?.Name == expected, platform + " 单设备回填");
        }
        wire.AssertComplete();

        using var cancelled = new HttpClient(new CancelledProbe());
        try
        {
            await new EngineApiClient(cancelled).InspectPlcCpusAsync("tia_portal", path, ct: new CancellationToken(true));
            throw new InvalidOperationException("查找 CPU 未响应取消");
        }
        catch (OperationCanceledException) { ++checks; }
        return (checks, wire.Count);
    }

    private sealed class CancelledProbe : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            ct.ThrowIfCancellationRequested();
            throw new InvalidOperationException("取消查找信号未传入 HTTP 请求。");
        }
    }
}
