using System;
using System.Collections.Generic;
using System.Text.Json;

namespace PlcMcgsSync.App;

// The project owns the row number. It must never follow a renamed device into another project.
internal static class DriverSelection
{
    public static string? Row(BindingInfo binding) =>
        binding.HmiOptions.TryGetValue("device_row", out var id) ? id.ToString() : null;

    public static BindingInfo Target(BindingInfo original, BindingInfo draft, HmiDeviceInfo? device)
    {
        var options = new Dictionary<string, JsonElement>(draft.HmiOptions);
        if (device != null)
        {
            options["device_row"] = JsonSerializer.SerializeToElement(device.DeviceRow);
            return draft with { HmiDevice = device.DeviceName, HmiDriver = device.DriverId, HmiOptions = options };
        }
        if (!string.Equals(original.HmiProjectPath, draft.HmiProjectPath.Trim().Trim('"'), StringComparison.OrdinalIgnoreCase)
            || original.HmiPlatform != draft.HmiPlatform || original.HmiDevice != draft.HmiDevice.Trim()
            || original.HmiDriver != draft.HmiDriver)
            options.Remove("device_row");
        return draft with { HmiOptions = options };
    }

    public static DriverCompatibility Evaluate(string plc, string hmi, string driver, string? mode,
        DriverCompatibility? engine = null, HmiDeviceInfo? device = null)
    {
        var local = DriverCatalog.Check(plc, hmi, driver, mode);
        DriverCompatibility Error(string reason) => local with
            { Compatible = false, Severity = "error", Reason = reason, RealWriteSupported = false };
        if (!local.Compatible) return local;
        if (engine != null)
        {
            if (!engine.Compatible || engine.Severity == "error") return Error(engine.Reason);
            if (engine.ResolvedDriver != local.ResolvedDriver || engine.Severity is not ("ok" or "warning"))
                return Error("本地服务与内置驱动表的结果不同。请核对驱动或更新软件。");
        }
        if (device != null)
        {
            if (string.IsNullOrWhiteSpace(device.DeviceName) || string.IsNullOrWhiteSpace(device.DeviceRow))
                return Error("缺少设备名称或行号，请检查触摸屏工程后重新查找。");
            if (device.DriverId is "auto" or "unknown" || string.IsNullOrWhiteSpace(device.DriverId))
                return Error("未识别出通信驱动，请检查触摸屏工程的设备设置。");
            if (driver != device.DriverId)
                return Error($"第 {device.DeviceRow} 行使用“{device.DriverDisplayName}”。请选用此驱动或改选其他设备。");
            if (device.Compatible == false || device.CompatibilitySeverity == "error")
                return Error(device.CompatibilityReason ?? "所选设备与当前 PLC 不匹配。");
        }

        bool real = local.RealWriteSupported && engine?.RealWriteSupported != false && device?.RealWriteSupported != false;
        if (!real || engine?.Severity == "warning" || device?.CompatibilitySeverity == "warning")
            return local with
            {
                Severity = "warning", RealWriteSupported = real,
                Reason = device?.CompatibilitySeverity == "warning" ? device.CompatibilityReason ?? "请核对设备是否支持同步。"
                    : engine?.Severity == "warning" ? engine.Reason
                    : local.Severity == "warning" ? local.Reason : "此设备仅可查看并导出对比结果，暂不支持写入。"
            };
        return engine ?? local;
    }
}
