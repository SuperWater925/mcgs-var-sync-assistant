using System;
using System.Net;
using System.Net.Http;
using System.Text.Json;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

// §6.3 wire contract only. ContractTransport verifies the method, URI, UTF-8 headers and full JSON body.
internal static class DriverApiTests
{
    public static async Task<(int Checks, int Exchanges)> RunAsync()
    {
        int checks = 0;
        void Check(bool value, string step)
        {
            if (!value) throw new InvalidOperationException("驱动接口检查失败 · " + step);
            ++checks;
        }

        async Task ExpectError(Func<Task> request, HttpStatusCode code, string message)
        {
            try { await request(); }
            catch (HttpRequestException ex)
            {
                Check(ex.StatusCode == code && ex.Message.Contains(message), "保留 HTTP 状态和引擎错误");
                return;
            }
            throw new InvalidOperationException($"HTTP {(int)code} 不应按旧版接口降级。");
        }

        async Task ExpectInvalidReceipt(Func<Task> request, string step)
        {
            try { await request(); }
            catch (JsonException) { ++checks; return; }
            throw new InvalidOperationException("不应接受不一致的驱动回执 · " + step);
        }

        using var transport = new ContractTransport();
        using var http = new HttpClient(transport);
        var api = new EngineApiClient(http);
        const string drivers = "GET /api/drivers";
        const string inspect = "POST /api/hmi/inspect-devices";
        const string catalog = """
            {"ok":true,"drivers":[
              {"driver_id":"siemens_s7plus","display_name":"西门子 S7Plus","ui_patterns":["S7plus*.ui","S7Plus_Tag.ui"],
               "addressing_mode":"symbolic","supported_hmi_platforms":["mcgs_stu","mcgs_pro"],
               "compatible_plc_platforms":["tia_portal"],"real_write_hmi_platforms":["mcgs_stu"],
               "real_write_supported":true,"supports_s7plus_direction_policy":true,"notes":"支持 G2 方向策略"},
              {"driver_id":"modbus_tcp","display_name":"Modbus TCP","ui_patterns":["Modbus*.ui"],
               "addressing_mode":"absolute","supported_hmi_platforms":["mcgs_stu","mcgs_pro"],
               "compatible_plc_platforms":["tabular_plc"],"real_write_hmi_platforms":[],
               "real_write_supported":false,"supports_s7plus_direction_policy":false,"notes":"仅供规划"}],
             "compatibility":
            """;
        const string compatible = """
            {"compatible":true,"severity":"ok","recommended_driver":"siemens_s7plus",
             "resolved_driver":"siemens_s7plus","real_write_supported":true,"reason":"符号驱动匹配"}}
            """;
        transport.Expect(drivers + "?plc_platform=tia_portal&hmi_platform=mcgs_stu&hmi_driver=auto&hmi_mode=online_stu",
            catalog + compatible);
        var registry = await api.GetDriversAsync("tia_portal", "mcgs_stu", "auto", "online_stu");
        Check(!registry.IsFallback && registry.Drivers is [_, _], "查询真实注册表");
        var s7 = registry.Drivers[0];
        Check(s7 is { DriverId: "siemens_s7plus", DisplayName: "西门子 S7Plus", AddressingMode: "symbolic",
            UiPatterns: ["S7plus*.ui", "S7Plus_Tag.ui"], Notes: "支持 G2 方向策略" }, "驱动标识、模块及说明");
        Check(s7 is { SupportedHmiPlatforms: ["mcgs_stu", "mcgs_pro"], CompatiblePlcPlatforms: ["tia_portal"],
            RealWriteHmiPlatforms: ["mcgs_stu"], RealWriteSupported: true, SupportsS7PlusDirectionPolicy: true },
            "平台范围、真实写入与 G2 策略");
        Check(registry.Drivers[1] is { DriverId: "modbus_tcp", AddressingMode: "absolute",
            RealWriteHmiPlatforms: [], RealWriteSupported: false, SupportsS7PlusDirectionPolicy: false }, "保留只读能力");
        Check(registry.Compatibility is { Compatible: true, Severity: "ok", RecommendedDriver: "siemens_s7plus",
            ResolvedDriver: "siemens_s7plus", RealWriteSupported: true, Reason: "符号驱动匹配" }, "自动解析结果");
        transport.Expect(drivers + "?plc_platform=tabular_plc&hmi_platform=mcgs_stu&hmi_driver=modbus_tcp&hmi_mode=auto",
            catalog + """
            {"compatible":true,"severity":"warning","recommended_driver":"siemens_s7_tcp",
             "resolved_driver":"modbus_tcp","real_write_supported":false,"reason":"只读比对，该驱动暂不支持自动写入"}}
            """);
        var compare = await api.GetDriversAsync("tabular_plc", "mcgs_stu", "modbus_tcp", "auto");
        Check(compare.Compatibility is { Compatible: true, Severity: "warning", RealWriteSupported: false,
            ResolvedDriver: "modbus_tcp" }, "协议匹配时保留只读比对能力");

        transport.Expect(drivers, catalog + "null}");
        var unfiltered = await api.GetDriversAsync();
        Check(!unfiltered.IsFallback && unfiltered.Compatibility is null, "无参数时不附加问号");
        transport.Expect(drivers + "?plc_platform=tia_portal&hmi_driver=modbus_tcp", catalog + """
            {"compatible":false,"severity":"error","recommended_driver":"siemens_s7plus",
             "resolved_driver":"modbus_tcp","real_write_supported":false,"reason":"寻址方式不符"}}
            """);
        var incompatible = await api.GetDriversAsync("tia_portal", hmiDriver: "modbus_tcp");
        Check(incompatible.Compatibility is { Compatible: false, Severity: "error", RecommendedDriver: "siemens_s7plus",
            ResolvedDriver: "modbus_tcp", RealWriteSupported: false, Reason: "寻址方式不符" }, "省略缺值并保留不兼容解释");
        transport.Expect(drivers + "?hmi_platform=mcgs_stu&hmi_mode=online_stu", catalog + "null}");
        Check(!(await api.GetDriversAsync("", "mcgs_stu", null, "online_stu")).IsFallback, "省略空值和中间缺省项");
        transport.Expect(drivers, catalog.Replace("modbus_tcp", "siemens_s7plus") + "null}");
        await ExpectInvalidReceipt(() => api.GetDriversAsync(), "重复驱动编号");

        const string path = @"D:\离线样本\车间 A.MCS";
        const string justPath = """{"hmi_project_path":"D:\\离线样本\\车间 A.MCS"}""";
        const string arguments = """
            {"hmi_project_path":"D:\\离线样本\\车间 A.MCS","hmi_platform":"mcgs_stu","plc_platform":"tia_portal"}
            """;
        const string inspection = """
            {"ok":true,"hmi_project_path":"D:\\离线样本\\车间 A.MCS","project_family":"Stu","hmi_platform":"mcgs_stu",
             "project_sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
             "device_count":2,"devices":[
               {"device_row":"1","device_name":"设备0","driver_id":"siemens_s7plus","driver_display_name":"西门子 S7Plus",
                "ui_module":"Siemens_S7plus_1200_1500_Tag.ui","ui_path":"C:\\驱动\\Siemens_S7plus_1200_1500_Tag.ui",
                "addressing_mode":"symbolic","channel_count":7329,"real_write_supported":true,
                "compatible":true,"compatibility_severity":"ok","compatibility_reason":"可用"},
               {"device_row":"17","device_name":"设备1","driver_id":"modbus_tcp","driver_display_name":"Modbus TCP",
                "ui_module":"Modbus_TCP.ui","ui_path":"C:\\驱动\\Modbus_TCP.ui","addressing_mode":"absolute",
                "channel_count":34,"real_write_supported":false,"compatible":false,
                "compatibility_severity":"error","compatibility_reason":"不支持符号寻址"}]}
            """;
        transport.Expect(inspect, inspection, arguments);
        var found = await api.InspectHmiDevicesAsync(path, "mcgs_stu", "tia_portal");
        Check(found is { IsFallback: false, HmiProjectPath: path, ProjectFamily: "Stu", HmiPlatform: "mcgs_stu",
            DeviceCount: 2, Devices: [_, _],
            ProjectSha256: "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef" }, "工程归属及摘要");
        var first = found.Devices[0];
        Check(first is { DeviceRow: "1", DeviceName: "设备0", DriverId: "siemens_s7plus",
            DriverDisplayName: "西门子 S7Plus", UiModule: "Siemens_S7plus_1200_1500_Tag.ui",
            UiPath: @"C:\驱动\Siemens_S7plus_1200_1500_Tag.ui" }, "首设备身份与 UI 路径");
        Check(first is { AddressingMode: "symbolic", ChannelCount: 7329, RealWriteSupported: true, Compatible: true,
            CompatibilitySeverity: "ok", CompatibilityReason: "可用" }, "首设备兼容判定");
        Check(found.Devices[1] is { DeviceRow: "17", DeviceName: "设备1", DriverId: "modbus_tcp",
            DriverDisplayName: "Modbus TCP", AddressingMode: "absolute", ChannelCount: 34, RealWriteSupported: false,
            Compatible: false, CompatibilitySeverity: "error", CompatibilityReason: "不支持符号寻址" }, "同一工程多驱动独立判定");
        foreach (var invalid in new[]
        {
            inspection.Replace("车间 A.MCS", "车间 B.MCS"),
            inspection.Replace("mcgs_stu", "mcgs_pro"),
            inspection.Replace("\"device_count\":2", "\"device_count\":3"),
            inspection.Replace("\"device_row\":\"17\"", "\"device_row\":\"1\"").Replace("设备1", "设备0")
        })
        {
            transport.Expect(inspect, invalid, arguments);
            await ExpectInvalidReceipt(() => api.InspectHmiDevicesAsync(path, "mcgs_stu", "tia_portal"),
                "工程或平台不对应、设备数量不符或设备身份重复");
        }

        const string fields = """
            "binding_id":"b1","name":"试验台","plc_platform":"tia_portal","plc_project_path":"D:\\试验台.ap21",
            "plc_cpu":"PLC_1","plc_filter":{},"hmi_platform":"mcgs_stu","hmi_project_path":"D:\\离线样本\\车间 A.MCS",
            "hmi_device":"设备0","sync_policy":"option_a","s7plus_direction_policy":"native","auto_watch_enabled":false
            """;
        const string old = "{" + fields + "}";
        const string auto = "{" + fields + ""","hmi_mode":"auto"}""";
        const string selected = "{" + fields + ""","hmi_mode":"auto","hmi_driver":"siemens_s7plus","hmi_options":{"device_row":"1"}}""";
        transport.Expect("GET /api/bindings", """{"ok":true,"bindings":[""" + old + "]}");
        var legacy = (await api.GetBindingsAsync())[0];
        Check(legacy is { HmiMode: "auto", HmiDriver: "auto", HmiOptions.Count: 0 }, "旧绑定补齐默认值");
        transport.Expect("POST /api/bindings", """{"ok":true,"binding":""" + auto + "}", auto);
        Check(await api.SaveBindingAsync(legacy) is { HmiMode: "auto", HmiDriver: "auto", HmiOptions.Count: 0 },
            "自动模式显式提交，省略默认驱动和空设备选项");
        transport.Expect("POST /api/bindings", """{"ok":true,"binding":""" + selected + "}", selected);
        var saved = await api.SaveBindingAsync(legacy with
        {
            HmiDriver = first.DriverId,
            HmiOptions = new() { ["device_row"] = JsonSerializer.SerializeToElement(first.DeviceRow) }
        });
        Check(saved.HmiDriver == "siemens_s7plus" && saved.HmiOptions["device_row"].GetString() == "1",
            "显式驱动和字符串设备行保存");
        transport.Expect("GET /api/bindings", """{"ok":true,"bindings":[""" + selected + "]}");
        var reloaded = (await api.GetBindingsAsync())[0];
        Check(reloaded.HmiDriver == saved.HmiDriver && reloaded.HmiOptions["device_row"].GetString() == first.DeviceRow,
            "重新读取绑定保留选定设备");
        transport.Expect("GET /api/bindings", """
            {"ok":true,"bindings":[{"binding_id":"legacy","hmi_options_json":"{\"device_row\":\"17\"}"}]}
            """);
        var stored = (await api.GetBindingsAsync())[0];
        Check(stored.HmiDriver == "auto" && stored.HmiOptions["device_row"].GetString() == "17", "旧台账设备行回读");
        foreach (var stale in new[] { auto, selected.Replace("\"device_row\":\"1\"", "\"device_row\":\"17\""),
            selected.Replace("设备0", "设备1"), selected.Replace("车间 A.MCS", "车间 B.MCS") })
        {
            transport.Expect("POST /api/bindings", """{"ok":true,"binding":""" + stale + "}", selected);
            await ExpectInvalidReceipt(() => api.SaveBindingAsync(saved), "显式驱动被丢弃或设备行被更换");
        }
        var station = selected.Replace("PLC_1", "North/CPU-02");
        transport.Expect("POST /api/bindings", """{"ok":true,"binding":""" + station.Replace("North/", "South/") + "}", station);
        await ExpectInvalidReceipt(() => api.SaveBindingAsync(saved with { PlcCpu = "North/CPU-02" }),
            "同名 CPU 不能被静默保存为另一个站点");
        foreach (var id in new[] { "inovance_freetag", "future.driver" })
        {
            var cross = selected.Replace("siemens_s7plus", id);
            transport.Expect("POST /api/bindings", """{"ok":true,"binding":""" + cross + "}", cross);
            Check((await api.SaveBindingAsync(saved with { HmiDriver = id })).HmiDriver == id, "跨协议与新驱动由服务判断");
        }

        foreach (var missing in new[] { """{"ok":false,"error":"未知接口"}""", "<html>404</html>" })
        {
            transport.Expect(drivers, missing, code: HttpStatusCode.NotFound);
            Check(await api.GetDriversAsync() is { IsFallback: true, Drivers: [_, ..] }, "旧版驱动目录降级");
            transport.Expect(inspect, missing, justPath, HttpStatusCode.NotFound);
            Check(await api.InspectHmiDevicesAsync(path) is { IsFallback: true, Devices: [], DeviceCount: 0 },
                "旧版设备探测不伪造数据");
        }
        transport.Expect(drivers + "?plc_platform=tia_portal&hmi_platform=mcgs_stu&hmi_driver=siemens_smart200",
            "404", code: HttpStatusCode.NotFound);
        Check(await api.GetDriversAsync("tia_portal", "mcgs_stu", "siemens_smart200") is
            { IsFallback: true, Compatibility: { Compatible: true, Severity: "warning", RealWriteSupported: false, RecommendedDriver: "siemens_s7plus" } },
            "旧引擎下保留博图与 SMART 对比能力");
        transport.Expect(drivers + "?hmi_driver=other%2B%26%23", """{"ok":false,"error":"无效驱动参数"}""",
            code: HttpStatusCode.BadRequest);
        await ExpectError(() => api.GetDriversAsync(hmiDriver: "other+&#"), HttpStatusCode.BadRequest, "无效驱动参数");
        transport.Expect(inspect, """{"ok":false,"error":"工程已变化"}""", arguments, HttpStatusCode.Conflict);
        await ExpectError(() => api.InspectHmiDevicesAsync(path, "mcgs_stu", "tia_portal"),
            HttpStatusCode.Conflict, "工程已变化");
        transport.AssertComplete();
        return (checks, transport.Count);
    }
}
