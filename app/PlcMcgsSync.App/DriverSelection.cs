using System;
using System.Collections.Generic;
using System.Text.Json;
using System.Linq;

namespace PlcMcgsSync.App;

// The project owns the row number. It must never follow a renamed device into another project.
internal static class DriverSelection
{
    public static string? Row(BindingInfo binding) =>
        binding.HmiOptions.TryGetValue("device_row", out var id) ? id.ToString() : null;

    public static string[] PathOf(BindingInfo? binding) =>
        binding != null && binding.HmiOptions.TryGetValue("full_path", out var path) &&
        path.ValueKind == JsonValueKind.Array ? path.EnumerateArray().Select(p => p.ToString()).ToArray() : [];

    internal static string Identity(HmiDeviceInfo device) =>
        device.DeviceRow + "\0" + (device.FullPath is { Length: > 0 }
            ? string.Join("\0", device.FullPath) : device.DeviceName);

    internal static bool SameDevice(HmiDeviceInfo candidate, HmiDeviceInfo? previous) =>
        previous != null && StringComparer.OrdinalIgnoreCase.Equals(Identity(candidate), Identity(previous));

    internal static HmiDeviceInfo? SavedDevice(BindingInfo saved, HmiInspection inspection)
    {
        if (saved.HmiPlatform != inspection.HmiPlatform ||
            !EngineApiClient.SamePath(saved.HmiProjectPath, inspection.HmiProjectPath) ||
            Row(saved) is not { } row) return null;
        var path = PathOf(saved);
        var matches = inspection.Devices.Where(d => d.DeviceRow == row &&
            string.Equals(d.DeviceName, saved.HmiDevice, StringComparison.OrdinalIgnoreCase) &&
            (path.Length == 0 || d.FullPath != null && path.SequenceEqual(d.FullPath, StringComparer.OrdinalIgnoreCase)))
            .Take(2).ToArray();
        return matches.Length == 1 ? matches[0] : null;
    }

    internal static DriverCompatibility? FromCatalog(DriverRegistry catalog, string driver)
    {
        if (catalog.Compatibility != null) return catalog.Compatibility;
        var spec = catalog.Drivers.FirstOrDefault(d => d.DriverId == driver);
        return spec == null || driver == "auto" ? null :
            new(true, spec.RealWriteSupported ? "ok" : "warning", spec.DriverId,
                spec.DriverId, spec.RealWriteSupported, spec.Notes);
    }

    public static BindingInfo Target(BindingInfo original, BindingInfo draft, HmiDeviceInfo? device,
        bool emptyInspection = false)
    {
        var options = new Dictionary<string, JsonElement>(draft.HmiOptions);
        if (device != null)
        {
            options["device_row"] = JsonSerializer.SerializeToElement(device.DeviceRow);
            if (device.FullPath is { Length: > 0 })
                options["full_path"] = JsonSerializer.SerializeToElement(device.FullPath);
            else options.Remove("full_path");
            return draft with { HmiDevice = device.DeviceName, HmiDriver = device.DriverId, HmiOptions = options };
        }
        if (emptyInspection || !EngineApiClient.SamePath(original.HmiProjectPath, draft.HmiProjectPath)
            || original.HmiPlatform != draft.HmiPlatform || original.HmiDevice != draft.HmiDevice.Trim()
            || original.HmiDriver != draft.HmiDriver)
        {
            options.Remove("device_row");
            options.Remove("full_path");
        }
        return draft with { HmiOptions = options };
    }

    public static DriverCompatibility Evaluate(string plc, string hmi, string driver, string? mode,
        DriverCompatibility? engine = null, HmiDeviceInfo? device = null)
    {
        var status = engine ?? DriverCatalog.Check(plc, hmi, driver, mode);
        DriverCompatibility Error(string reason) => status with
            { Compatible = false, Severity = "error", Reason = reason, RealWriteSupported = false };
        if (!status.Compatible) return Error(status.Reason);
        if (device != null)
        {
            if (string.IsNullOrWhiteSpace(device.DeviceName) || string.IsNullOrWhiteSpace(device.DeviceRow))
                return Error("缺少设备名称或行号，请检查触摸屏工程后重新查找。");
            if (driver != "auto" && !string.Equals(driver, device.DriverId, StringComparison.OrdinalIgnoreCase))
                return Error($"第 {device.DeviceRow} 行使用“{device.DriverDisplayName}”。请选用此驱动或改选其他设备。");
            if (device.Compatible == false)
                return Error(device.CompatibilityReason ?? "所选设备与当前 PLC 不匹配。");
        }

        if (device == null) return status;
        bool real = device.WriteReported ? device.RealWriteSupported && engine?.RealWriteSupported != false
            : engine?.RealWriteSupported == true;
        return status with
        {
            ResolvedDriver = device.DriverId,
            Severity = !real ? "warning" : device.CompatibilitySeverity ?? status.Severity,
            RealWriteSupported = real,
            Reason = device.CompatibilityReason ?? engine?.Reason ??
                (real ? "设备支持同步，请核对工程。" : "此设备仅可查看并导出对比结果，暂不支持写入。")
        };
    }
}
