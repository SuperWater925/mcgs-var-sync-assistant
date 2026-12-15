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

        // Independent expected results from engine/adapters/hmi/driver_registry.py.
        // Each character corresponds to one driver in this order. O = writable, W = compare only, X = incompatible.
        string[] drivers =
        [
            "auto", "siemens_s7plus", "inovance_freetag", "siemens_s7_tcp", "siemens_smart200",
            "modbus_tcp", "mitsubishi_mc", "xinje_plc", "codesys_opcua", "unknown"
        ];
        const string stu = "mcgs_stu", pro = "mcgs_pro";
        const string none = "XXXXXXXXXX";
        string[] modes = ["auto", "offline_mcs", "online_stu", "offline_mcp", "online_pro"];
        (string Plc, string Hmi, string Recommended, string[] Verdicts)[] cases =
        [
            ("tia_portal",      stu, "siemens_s7plus",   ["OOXXXXXXXX", "OOXXXXXXXX", "OOXXXXXXXX", none, none]),
            ("tia_portal",      pro, "siemens_s7plus",   ["OOXXXXXXXX", none, none, "OOXXXXXXXX", "OOXXXXXXXX"]),
            ("inovance_ifa",    stu, "inovance_freetag", ["OXOXXXXXXX", "OXOXXXXXXX", "OXOXXXXXXX", none, none]),
            ("inovance_ifa",    pro, "inovance_freetag", ["WXXXXXXXXX", none, none, "WXXXXXXXXX", "WXXXXXXXXX"]),
            ("tabular_plc",     stu, "siemens_s7_tcp",   ["WXXWWWWWXX", "WXXWWWWWXX", "WXXWWWWWXX", none, none]),
            ("tabular_plc",     pro, "siemens_s7_tcp",   ["WXXWWWWWXX", none, none, "WXXWWWWWXX", "WXXWWWWWXX"]),
            ("codesys_plcopen", stu, "codesys_opcua",    ["WXXXXXXXWX", "WXXXXXXXWX", "WXXXXXXXWX", none, none]),
            ("codesys_plcopen", pro, "codesys_opcua",    ["WXXXXXXXWX", none, none, "WXXXXXXXWX", "WXXXXXXXWX"])
        ];

        foreach (var (plc, hmi, recommended, verdicts) in cases)
        for (int mode = 0; mode < modes.Length; ++mode)
        for (int column = 0; column < drivers.Length; ++column)
        {
            var driver = drivers[column];
            var resolved = driver == "auto" ? recommended : driver;
            var expected = verdicts[mode][column] switch
            {
                'O' => "ok", 'W' => "warning", 'X' => "error",
                _ => throw new InvalidOperationException("矩阵列无效。")
            };
            var actual = DriverCatalog.Check(plc, hmi, driver, modes[mode]);
            Check(actual.Severity == expected && actual.Compatible == (expected != "error") &&
                actual.RealWriteSupported == (expected == "ok") && actual.RecommendedDriver == recommended &&
                actual.ResolvedDriver == resolved && !string.IsNullOrWhiteSpace(actual.Reason),
                $"{plc} / {hmi} / {driver} / {modes[mode]} 应为 {expected}，实际 {actual}");
        }

        Check(DriverCatalog.Addressing("symbolic") == "按变量名通信" && DriverCatalog.Addressing("absolute") == "按地址通信" &&
            DriverCatalog.Addressing("hybrid") == "按变量名或地址通信", "通信方式使用现场用语");
        Check(DriverCatalog.Check(PlatformOptions.Tia, stu, "auto", "online_pro").Reason ==
            "写入方式与 McgsStu 不匹配，请重新选择。", "错误提示保留软件名称，不显示内部模式值");
        foreach (var hmi in new[] { stu, pro })
        {
            var options = DriverCatalog.List(hmi);
            Check(options.Select(d => d.DriverId).Order(StringComparer.Ordinal)
                .SequenceEqual(drivers[..^1].Order(StringComparer.Ordinal)), hmi + " 仅列出自动与八个显式驱动");
            Check(options.Where(d => d.SupportsS7PlusDirectionPolicy).Select(d => d.DriverId)
                .SequenceEqual(["siemens_s7plus"]), hmi + " 仅 S7Plus 允许设置读写权限");
            var writable = options.Where(d => d.RealWriteSupported).Select(d => d.DriverId).Order(StringComparer.Ordinal);
            string[] expected = hmi == stu ? ["inovance_freetag", "siemens_s7plus"] : ["siemens_s7plus"];
            Check(writable.SequenceEqual(expected), hmi + " 原生写入能力");
            Check(options.Single(d => d.DriverId == "inovance_freetag").SupportedHmiPlatforms is [stu],
                hmi + " 显式 FreeTag 仅支持 McgsStu");
        }

        // Check the form boundary separately from the advisory catalog, without file or device access.
        var optionsForm = new PlatformOptions();
        var original = new BindingInfo
        {
            BindingId = "matrix", Name = "驱动离线校验", PlcPlatform = "tia_portal", PlcCpu = "PLC_1",
            PlcProjectPath = @"D:\试验\测试.ap21", HmiProjectPath = @"D:\试验\测试.MCS", HmiPlatform = stu,
            HmiDevice = "设备0", HmiMode = "auto", S7PlusDirectionPolicy = "tia"
        };
        void Reject(BindingInfo draft)
        {
            var issue = optionsForm.Prepare(original, draft, out var saved);
            Check(issue?.Field == nameof(BindingInfo.HmiDriver) && ReferenceEquals(saved, original),
                $"应拒绝 {draft.PlcPlatform} / {draft.HmiPlatform} / {draft.HmiDriver} / {draft.HmiMode} 并保留原工程设置");
        }

        Reject(original with { HmiDriver = "inovance_freetag" });
        Reject(original with { HmiDriver = "siemens_smart200" });
        Reject(original with { HmiDriver = "unknown" });
        Reject(original with { HmiMode = "online_pro" });
        Reject(original with { HmiMode = "unexpected" });
        var ifaPro = original with { PlcPlatform = "inovance_ifa", PlcProjectPath = @"D:\试验\测试.inoapp",
            HmiPlatform = pro, HmiProjectPath = @"D:\试验\测试.MCP", HmiDriver = "auto" };
        Reject(ifaPro with { HmiDriver = "inovance_freetag" });
        Check(optionsForm.Prepare(original, ifaPro, out var comparison) == null &&
            comparison is { HmiDriver: "auto", HmiMode: "auto", S7PlusDirectionPolicy: "native" },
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
                saved.HmiDriver == driver && saved.S7PlusDirectionPolicy == "native" &&
                ExecutionBadge.ForBinding(saved).Label.Contains("仅查看对比"), $"{driver} / {mode} 允许保存且标明仅查看对比");
        }
        return checks;
    }
}
