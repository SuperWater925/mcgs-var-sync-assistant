using System;
using System.Linq;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class DriverMatrixTests
{
    public static int Run()
    {
        int checks = 0;
        void Check(bool passed, string label)
        {
            if (!passed) throw new InvalidOperationException("驱动兼容矩阵不一致 · " + label);
            ++checks;
        }

        const string stu = "mcgs_stu", pro = "mcgs_pro";
        foreach (var (plc, recommended) in new[]
        {
            (PlatformOptions.Tia, "siemens_s7plus"), (PlatformOptions.Ifa, "inovance_freetag"),
            (PlatformOptions.Table, "siemens_s7_tcp"), (PlatformOptions.Xml, "codesys_opcua")
        })
        foreach (var hmi in new[] { stu, pro })
        foreach (var mode in new[] { "auto", "offline_mcs", "online_stu", "offline_mcp", "online_pro", "new_mode" })
        foreach (var driver in DriverCatalog.List(hmi).Select(d => d.DriverId).Append("unknown").Append("future.driver"))
        {
            var resolved = driver == "auto" ? recommended : driver;
            var actual = DriverCatalog.Check(plc, hmi, driver, mode);
            Check(actual.Compatible && actual.RecommendedDriver == recommended &&
                actual.ResolvedDriver == resolved && !string.IsNullOrWhiteSpace(actual.Reason),
                $"{plc} / {hmi} / {driver} / {mode} 允许对比");
            foreach (bool writable in new[] { true, false })
            {
                var service = new DriverCompatibility(true, "new_status", driver, resolved, writable, "服务状态");
                Check(DriverSelection.Evaluate(plc, hmi, driver, mode, service) == service,
                    "写入能力只采纳服务判断");
            }
        }

        Check(DriverCatalog.Addressing("symbolic") == "按变量名通信" && DriverCatalog.Addressing("absolute") == "按地址通信" &&
            DriverCatalog.Addressing("hybrid") == "按变量名或地址通信", "通信方式使用现场用语");
        foreach (var hmi in new[] { stu, pro })
        {
            var options = DriverCatalog.List(hmi);
            Check(options.Any(d => d.DriverId == "auto") && options.DistinctBy(d => d.DriverId).Count() == options.Length,
                hmi + " 提供自动推荐并确保目录项唯一");
            Check(options.Single(d => d.DriverId == "siemens_s7plus").SupportsS7PlusDirectionPolicy,
                hmi + " 支持 S7Plus 权限策略");
            Check(options.All(d => d.RealWriteSupported == d.RealWriteHmiPlatforms.Contains(hmi)),
                hmi + " 根据写入平台声明提供离线提示");
            Check(!DriverCatalog.Check(PlatformOptions.Table, hmi, "future.driver").RealWriteSupported,
                "未获服务确认时不声称新驱动可写");
        }

        // Check the form boundary separately from the advisory catalog, without file or device access.
        var optionsForm = new PlatformOptions();
        var original = new BindingInfo
        {
            BindingId = "matrix", Name = "驱动离线校验", PlcPlatform = "tia_portal", PlcCpu = "PLC_1",
            PlcProjectPath = @"D:\试验\测试.ap21", HmiProjectPath = @"D:\试验\测试.MCS", HmiPlatform = stu,
            HmiDevice = "设备0", HmiMode = "auto", S7PlusDirectionPolicy = "tia"
        };
        void Preserve(BindingInfo draft)
        {
            var issue = optionsForm.Prepare(original, draft, out var saved);
            Check(issue == null && saved.HmiDriver == draft.HmiDriver && saved.HmiMode == draft.HmiMode,
                $"保留 {draft.PlcPlatform} / {draft.HmiPlatform} / {draft.HmiDriver} / {draft.HmiMode} 等待服务判断");
        }

        Preserve(original with { HmiDriver = "inovance_freetag" });
        Preserve(original with { HmiDriver = "siemens_smart200" });
        Preserve(original with { HmiDriver = "unknown" });
        Preserve(original with { HmiMode = "online_pro" });
        Preserve(original with { HmiMode = "unexpected" });
        var ifaPro = original with { PlcPlatform = "inovance_ifa", PlcProjectPath = @"D:\试验\测试.inoapp",
            HmiPlatform = pro, HmiProjectPath = @"D:\试验\测试.MCP", HmiDriver = "auto" };
        Preserve(ifaPro with { HmiDriver = "inovance_freetag" });
        Check(optionsForm.Prepare(original, ifaPro, out var comparison) == null &&
            comparison is { HmiDriver: "auto", HmiMode: "auto", S7PlusDirectionPolicy: "tia" },
            "iFA 与 McgsPro 的自动推荐仅可查看对比结果，不能变成显式 FreeTag");
        foreach (var (platform, ext, supported) in new[]
        {
            (stu, "MCS", new[] { "auto", "online_stu", "offline_mcs" }),
            (pro, "MCP", new[] { "auto", "online_pro", "offline_mcp" })
        })
        foreach (string driver in new[] { "modbus_tcp", "siemens_smart200" })
        foreach (string mode in supported)
        {
            var table = original with { PlcPlatform = "tabular_plc", PlcProjectPath = @"D:\试验\变量.csv",
                HmiPlatform = platform, HmiProjectPath = $@"D:\试验\测试.{ext}", HmiDriver = driver, HmiMode = mode };
            Check(optionsForm.Prepare(original, table, out var saved) == null && saved.HmiMode == mode &&
                saved.HmiDriver == driver && saved.S7PlusDirectionPolicy == "tia" &&
                ExecutionBadge.ForBinding(saved).Label.Contains("仅查看对比"), $"{driver} / {mode} 允许保存且标明仅查看对比");
        }
        return checks;
    }
}
