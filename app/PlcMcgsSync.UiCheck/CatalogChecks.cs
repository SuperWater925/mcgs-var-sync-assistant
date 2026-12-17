using System;
using System.IO;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using PlcMcgsSync.App;
using PlcMcgsSync.SelfTest;

namespace PlcMcgsSync.UiCheck;

internal static partial class Program
{
    internal static async Task CheckCatalogAsync()
    {
        var editor = Markup("BindingWindow");
        CheckButton(editor, "InspectButton", "查找设备", "InspectDevices");
        var hint = Named(editor, "DeviceHint");
        Require(hint.Name.LocalName == "TextBlock" && (string?)hint.Attribute("Style") == "{StaticResource Hint}",
            "设备目录说明应显示在设备提示区");

        // Keep the interpolated row and count fields that Source() normally strips.
        using var stream = typeof(Program).Assembly.GetManifestResourceStream("BindingWindow.Drivers.cs")
            ?? throw new InvalidOperationException("缺少设备探测窗口代码");
        using var reader = new StreamReader(stream);
        string source = Regex.Replace(await reader.ReadToEndAsync(), @"//[^\r\n]*|/\*[\s\S]*?\*/", " ");
        string selection = Regex.Match(source, @"\bvoid\s+ShowSelection\(\)\s*\{(?:[^{}]|\{[^{}]*\})*\}").Value;
        Require(source.Contains("ShowDevices(previous);") && Regex.Matches(source, @"\bShowSelection\(\);").Count >= 2 &&
            selection.Contains("{device.DeviceRow}") && selection.Contains("{device.ChannelCount}") &&
            selection.Contains("{_inspection.DeviceCount}") && selection.Contains("_inspection.DeviceCount == 0") &&
            Regex.Matches(selection, @"\bDeviceNote\(").Count == 1 &&
            selection.Contains("DeviceNote(_inspection.CatalogDescription +"),
            "查找后、选中设备及空结果均须在提示中保留目录说明");
        Require(source.Contains("DeviceHint.Text = message;") && source.Contains("DeviceHint.ToolTip = message;"),
            "设备提示和悬停文字应显示同一份目录说明");

        using var wire = new ContractTransport();
        using var http = wire.CreateClient();
        var api = new EngineApiClient(http);
        var report = JsonNode.Parse("""
            {"ok":true,"hmi_project_path":"D:\\离线样本\\目录.MCP","project_family":"Pro","hmi_platform":"mcgs_pro",
             "project_sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
             "device_count":1,"devices":[{"device_row":"1","device_name":"泵","driver_id":"modbus_tcp",
             "driver_display_name":"Modbus TCP","addressing_mode":"absolute","channel_count":3}]}
            """)!.AsObject();
        async Task<string> DescriptionAsync()
        {
            wire.Expect("POST /api/hmi/inspect-devices", report.ToJsonString(),
                """{"hmi_project_path":"D:\\离线样本\\目录.MCP","hmi_platform":"mcgs_pro"}""");
            var result = await api.InspectHmiDevicesAsync(@"D:\离线样本\目录.MCP", "mcgs_pro");
            return result.CatalogDescription;
        }

        string legacy = await DescriptionAsync();
        Require(legacy.Contains("目录来源未提供") && legacy.Contains("快照时间未提供") &&
            !legacy.Contains("指纹已核验") && !legacy.Contains("指纹未核验") && !legacy.Contains("仅供查阅"),
            "旧版仅有工程摘要时不能推断目录来源、时间、指纹核验状态或用途");

        const string savedAt = "2026-12-17T01:23:45.678901+00:00";
        report["catalog_source"] = "saved_snapshot";
        report["snapshot_at"] = savedAt;
        report["fingerprint_verified"] = true;
        report["catalog_only"] = true;
        string saved = await DescriptionAsync();
        Require(saved.Contains("已保存磁盘快照") && saved.Contains(savedAt) &&
            saved.Contains("指纹已核验") && saved.Contains("仅供查阅") && !saved.Contains("在线只读目录"),
            "已核验的磁盘快照仍须标明来源、原始 UTC 时间及只供查阅的用途");

        const string onlineAt = "2026-12-17T01:24:00+00:00";
        report["device_count"] = 0;
        report["devices"] = new JsonArray();
        report["project_sha256"] = "";
        report["catalog_source"] = "online_read_only";
        report["snapshot_at"] = onlineAt;
        report["fingerprint_verified"] = false;
        string online = await DescriptionAsync();
        Require(online.Contains("在线只读目录") && online.Contains(onlineAt) && online.Contains("指纹未核验") &&
            online.Contains("仅供查阅") && !online.Contains("已保存磁盘快照") && !online.Contains("指纹已核验"),
            "在线目录为空时仍须显示本次来源、原始 UTC 时间、未核验状态和用途");

        report["catalog_source"] = "future_source";
        report["snapshot_at"] = " ";
        report["catalog_only"] = false;
        string unknown = await DescriptionAsync();
        Require(unknown.Contains("目录来源未提供") && unknown.Contains("快照时间未提供") &&
            unknown.Contains("指纹未核验") && !unknown.Contains("仅供查阅"),
            "未知来源和空时间不能沿用上次目录说明，明确为假的用途标记不能显示为仅供查阅");
        wire.AssertComplete();
        Console.WriteLine("PASS  P2-13 device catalog hints  |  static wiring + in-memory responses");
    }
}
