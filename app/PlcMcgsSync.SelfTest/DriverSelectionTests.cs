using System;
using System.Text.Json;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class DriverSelectionTests
{
    public static int Run()
    {
        var checks = 0;
        void Check(bool condition, string message)
        {
            if (!condition) throw new InvalidOperationException("设备回填检查失败 · " + message);
            ++checks;
        }
        var original = new BindingInfo
        {
            HmiDevice = "同名设备", HmiProjectPath = @"D:\试验\多驱动.mcs",
            HmiOptions = new()
            {
                ["device_row"] = JsonSerializer.SerializeToElement("2"),
                ["naming_rules"] = JsonSerializer.SerializeToElement(new { prefix = "X_" })
            }
        };
        var device = new HmiDeviceInfo("17", "设备 2", "siemens_s7plus", "西门子 S7Plus", "S7Plus.ui",
            @"D:\drivers\S7Plus.ui", "symbolic", 370, true, true, "ok", "支持同步");
        var chosen = DriverSelection.Target(original, original, device);
        Check(chosen is { HmiDriver: "siemens_s7plus", HmiDevice: "设备 2" } &&
              chosen.HmiOptions["device_row"].GetString() == "17", "设备名、驱动与真实行号");
        Check(DriverSelection.Row(original) == "2" && chosen.HmiOptions["naming_rules"].GetProperty("prefix").GetString() == "X_",
            "保留命名规则，不修改原对象");
        Check(DriverSelection.Row(DriverSelection.Target(original, original with { Name = "已改工程名" }, null)) == "2",
            "仅修改工程名称保留行号");
        foreach (var changed in new[]
        {
            original with { HmiProjectPath = @"D:\试验\新工程.mcs" }, original with { HmiPlatform = "mcgs_pro" },
            original with { HmiDriver = device.DriverId }, original with { HmiDevice = "设备0" }
        })
        {
            var saved = DriverSelection.Target(original, changed, null);
            Check(DriverSelection.Row(saved) == null && saved.HmiOptions.ContainsKey("naming_rules"), "切换目标清除旧行");
        }

        DriverCompatibility Evaluate(DriverCompatibility? remote, HmiDeviceInfo? found, string mode = "auto") =>
            DriverSelection.Evaluate("tia_portal", "mcgs_stu", "siemens_s7plus", mode, remote, found);
        var local = Evaluate(null, device);
        Check(local is { Compatible: true, Severity: "ok", RealWriteSupported: true }, "内置驱动表");
        Check(!Evaluate(local with { Compatible = false, Severity = "error" }, device).Compatible, "本地服务明确拒绝");
        Check(Evaluate(local with { ResolvedDriver = "future.driver" }, null).ResolvedDriver == "future.driver", "服务解析结果优先");
        Check(!Evaluate(local, device with { DriverId = "siemens_smart200" }).Compatible, "拒绝绕过选定设备驱动");
        Check(!Evaluate(local, device with { Compatible = false, CompatibilityReason = "模块不合规" }).Compatible, "设备拒绝优先");
        Check(Evaluate(local, device with { DeviceName = "" }) is { Compatible: false, Reason: "缺少设备名称或行号，请检查触摸屏工程后重新查找。" },
            "缺少设备名称时提示下一步操作");
        Check(!Evaluate(local, device with { DeviceRow = "" }).Compatible, "空行号");
        Check(DriverSelection.Evaluate("tia_portal", "mcgs_stu", "auto", "auto",
            device: device with { DriverId = "auto" }).Compatible, "允许自动推荐");
        foreach (var mode in new[] { "auto", "online_stu", "offline_mcs" })
        {
            Check(Evaluate(local, device with { RealWriteSupported = false }, mode)
                is { Compatible: true, Severity: "warning", RealWriteSupported: false }, $"{mode} 设备仅可查看对比结果");
            Check(Evaluate(local with { RealWriteSupported = false }, device, mode)
                is { Compatible: true, Severity: "warning", RealWriteSupported: false }, $"{mode} 本地服务仅可查看对比结果");
        }
        var row = new BindingRow(chosen, false);
        Check(row.Driver.Contains("S7Plus") && row.DriverHint.Contains("17"), "主窗驱动和行号");
        Check(new BindingRow(original, false).DriverHint.Contains("自动"), "旧配置显示自动匹配");
        var press = new BindingInfo
        {
            PlcPlatform = "inovance_ifa", HmiDriver = "inovance_freetag",
            PlcFilter = new() { ["ifa_mode"] = JsonSerializer.SerializeToElement("offline"),
                ["ifa_addr"] = JsonSerializer.SerializeToElement(PlatformOptions.LocalAddress) }
        };
        Check(BindingUpsertRequest.From(press).PlcFilter["ifa_addr"].GetString() == PlatformOptions.LocalAddress && press.PlcFilter.ContainsKey("ifa_addr"),
            "离线 FreeTag 提交已保存的接口地址，保留表单原值");
        return checks;
    }
}
