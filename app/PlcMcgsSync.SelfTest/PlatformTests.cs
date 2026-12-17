using System;
using System.Linq;
using System.Text.Json;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class PlatformTests
{
    public static int Run()
    {
        int assertions = 0;
        void Check(bool condition, string name)
        {
            if (!condition) throw new InvalidOperationException($"平台表单校验失败 · {name}");
            assertions++;
        }

        var tia = new BindingInfo
        {
            BindingId = "b1", Name = "温度", PlcProjectPath = @"D:\试验\加热炉.ap21", PlcCpu = "PLC_1",
            HmiProjectPath = @"D:\试验\加热炉.MCS", HmiDevice = "设备1", S7PlusDirectionPolicy = "tia",
            PlcFilter = new()
            {
                ["raw_root"] = JsonSerializer.SerializeToElement(@"D:\试验\离线"),
                ["include_containers"] = JsonSerializer.SerializeToElement(new[] { "DB_工艺" }),
                ["extra"] = JsonSerializer.SerializeToElement(new { custom = true })
            }
        };
        BindingInfo Save(BindingInfo original, BindingInfo draft, PlatformOptions? options = null)
        {
            var issue = (options ?? new PlatformOptions()).Prepare(original, draft, out var saved);
            Check(issue == null, $"{draft.PlcPlatform} / {draft.HmiPlatform} {issue?.Message}");
            return saved;
        }
        void Reject(BindingInfo draft, string field, PlatformOptions? options = null)
        {
            var issue = (options ?? new PlatformOptions()).Prepare(tia, draft, out var saved);
            Check(issue?.Field == field && ReferenceEquals(saved, tia), $"应拒绝 {field} 并保留原工程设置");
        }

        foreach (var (platform, extensions) in new (string, string)[]
        {
            ("tia_portal", "*.ap*"), ("inovance_ifa", "*.fasln;*.inoapp"),
            ("tabular_plc", "*.csv;*.tsv;*.txt;*.xlsx;*.xlsm"), ("codesys_plcopen", "*.xml"),
            ("mcgs_stu", "*.MCS"), ("mcgs_pro", "*.MCP")
        })
            Check(PlatformOptions.FileFilter(platform).Contains("|" + extensions, StringComparison.Ordinal) &&
                PlatformOptions.FileFilter(platform).EndsWith("|*.*", StringComparison.Ordinal), platform);

        Check(PlatformOptions.FileFilter(PlatformOptions.Xml).StartsWith("PLC 变量文件（XML）", StringComparison.Ordinal) &&
            PlatformOptions.Hint(PlatformOptions.Xml).Contains("PLC 变量文件（XML）"), "文件选择与说明使用同一 XML 名称");
        Check(new PlatformOptions().Prepare(tia, tia with { Name = "" }, out _)?.Message == "请填写工程名称。" &&
            new PlatformOptions().Prepare(tia, tia with { S7PlusDirectionPolicy = "other" }, out _)?.Message == "请选择读写权限设置。" &&
            new PlatformOptions().Prepare(tia, tia with { SyncPolicy = "other" }, out _)?.Message == "请选择自动同步或手动确认。",
            "表单错误提示与字段名称一致");
        var edit = Save(tia, tia with { Name = "  新名称  ", HmiPlatform = "mcgs_pro", HmiProjectPath = @"D:\试验\HMI.mcp" });
        Check(edit.BindingId == "b1" && edit.Name == "新名称" && edit.S7PlusDirectionPolicy == "tia", "修改设置保留工程标识和读写权限");
        Check(edit.HmiMode == "auto", "添加工程未指定写入方式时使用自动模式");
        foreach (var (choice, stu, pro) in new[] { ("auto", "auto", "auto"), ("online", "online_stu", "online_pro"),
            ("offline", "offline_mcs", "offline_mcp") })
        {
            Check(ExecutionBadge.ForPlatform(choice, "mcgs_stu") == stu &&
                ExecutionBadge.ForPlatform(choice, "mcgs_pro") == pro, $"下拉模式按平台映射 {choice}");
            Check(Save(tia, tia with { HmiMode = stu }).HmiMode == stu &&
                Save(edit, edit with { HmiMode = pro }).HmiMode == pro, $"两平台保存写入方式 {choice}");
        }
        Check(PlatformOptions.HasRawRoot(edit) && edit.PlcFilter["include_containers"][0].GetString() == "DB_工艺",
            "修改触摸屏设置保留离线文件和变量分组");
        Check(!PlatformOptions.HasRawRoot(Save(tia, tia with { PlcCpu = "PLC_2" })), "修改 CPU 解除离线目录");
        Check(!PlatformOptions.HasRawRoot(Save(tia, tia with { PlcProjectPath = @"D:\试验\旧工程.AP20" })), "修改工程解除离线目录");
        Check(PlatformOptions.HasRawRoot(tia) && !ReferenceEquals(edit.PlcFilter, tia.PlcFilter), "编辑不影响原过滤器");
        Reject(tia with { Name = " " }, "Name");
        var automatic = Save(tia, tia with { PlcCpu = "   " });
        Check(automatic.PlcCpu == "" && !PlatformOptions.HasRawRoot(automatic),
            "清空指定 CPU 改为自动识别时解除原离线目录");
        Reject(tia with { PlcPlatform = "unknown" }, "PlcPlatform");
        Reject(tia with { PlcProjectPath = "相对路径.ap21" }, "PlcProjectPath");
        Reject(tia with { PlcProjectPath = @"D:\x\*.ap21" }, "PlcProjectPath");
        Save(tia, tia with { PlcProjectPath = @"D:\x\foo.apx" });
        Save(tia, tia with { HmiPlatform = "mcgs_pro" });
        Reject(tia with { HmiPlatform = "other" }, "HmiPlatform");
        Save(tia, tia with { HmiProjectPath = @"D:\x\wrong.mcp" });
        Save(tia, tia with { HmiDevice = "" });
        Reject(tia with { S7PlusDirectionPolicy = "other" }, "S7PlusDirectionPolicy");
        Reject(tia with { SyncPolicy = "other" }, "SyncPolicy");

        var ifaDraft = tia with { PlcPlatform = "inovance_ifa", PlcProjectPath = @"D:\试验\项目.fasln", PlcCpu = "" };
        var ifa = Save(tia, ifaDraft, new(Gvls: " GVL_工艺，GVL_温度; gvl_工艺  ",
            Vendor: "modbus", Prefixes: "忽略"));
        Check(ifa.PlcCpu == "" && ifa.S7PlusDirectionPolicy == "tia", "iFA 支持自动识别且保留独立的驱动权限设置");
        Check(!PlatformOptions.HasRawRoot(ifa) && !ifa.PlcFilter.ContainsKey("include_containers"), "切换时解除旧工程筛选");
        Check(ifa.PlcFilter["extra"].GetProperty("custom").GetBoolean(), "保留自定义扩展");
        Check(ifa.PlcFilter["include_gvls"].EnumerateArray().Select(x => x.GetString())
            .SequenceEqual(new[] { "GVL_工艺", "GVL_温度" }), "GVL 去重与分隔符");
        Check(ifa.PlcFilter["ifa_addr"].GetString() == "http://127.0.0.1:9000" &&
            ifa.PlcFilter["ifa_mode"].GetString() == "offline", "默认离线及地址");
        Check(!ifa.PlcFilter.ContainsKey("vendor") && !ifa.PlcFilter.ContainsKey("include_prefixes"), "忽略隐藏输入");
        var online = Save(ifa, ifa, new(UseOpenApi: true, IfaAddress: "http://localhost:9000/"));
        Check(PlatformOptions.FromBinding(online) == new PlatformOptions(UseOpenApi: true, IfaAddress: "http://localhost:9000/"),
            "启用 OpenApi 并清除 GVL");
        foreach (string path in new[] { @"D:\项目\内容.INOAPP", @"D:\项目\目录", @"D:\项目\目录.v1\" })
            Save(tia, ifaDraft with { PlcProjectPath = path });
        Save(tia, ifaDraft with { PlcProjectPath = @"D:\项目\错误.csv" });
        foreach (string address in new[] { "http://127.0.0.1:9001", "http://192.0.2.10:9000", "https://api.example:8443/CaseSensitive/" })
            Check(Save(tia, ifaDraft, new(UseOpenApi: true, IfaAddress: address)).PlcFilter["ifa_addr"].GetString() == address,
                "在线地址保留端口和大小写");
        foreach (string address in new[] { "ftp://localhost:9000", "invalid" })
            Reject(ifaDraft, "IfaAddress", new(UseOpenApi: true, IfaAddress: address));

        var table = Save(ifa, ifa with { PlcPlatform = "tabular_plc", PlcProjectPath = @"D:\试验\表.XLSX" },
            new(Vendor: "siemens", Prefixes: "DB10., DB11.;DB10."));
        Check(!table.PlcFilter.ContainsKey("ifa_addr") && !table.PlcFilter.ContainsKey("include_gvls"), "移除汇川筛选");
        Check(PlatformOptions.FromBinding(table) == new PlatformOptions(Vendor: "siemens", Prefixes: "DB10., DB11."),
            "厂商与过滤前缀");
        foreach (string ext in new[] { ".csv", ".tsv" })
            Save(tia, table with { PlcProjectPath = @"D:\现场\数据" + ext });
        Save(tia, table with { PlcProjectPath = @"D:\现场\旧表.xls" });
        var xml = Save(table, table with { PlcPlatform = "codesys_plcopen", PlcProjectPath = @"D:\试验\工程.XML" },
            new(Vendor: "codesys", Prefixes: "GVL."));
        Check(xml.PlcFilter["vendor"].GetString() == "codesys" &&
            xml.PlcFilter["include_prefixes"][0].GetString() == "GVL.", "XML 厂商和前缀");
        Save(tia, xml with { PlcProjectPath = @"D:\x\wrong.csv" });

        var legacy = table with
        {
            PlcFilter = new()
            {
                ["include_vendors"] = JsonSerializer.SerializeToElement(new[] { "mitsubishi", "xinje" }),
                ["prefix"] = JsonSerializer.SerializeToElement("GVL1."),
                ["custom"] = JsonSerializer.SerializeToElement(42)
            }
        };
        Check(PlatformOptions.VendorLabel(PlatformOptions.FromBinding(legacy).Vendor) == "三菱、信捷" &&
            PlatformOptions.VendorLabel("Custom-PLC") == "Custom-PLC", "旧工程可显示中文厂商名并保留未知型号");
        var legacyEdit = Save(legacy, legacy, PlatformOptions.FromBinding(legacy));
        Check(legacyEdit.PlcFilter["include_vendors"].GetArrayLength() == 2 &&
            legacyEdit.PlcFilter["prefix"].GetString() == "GVL1.", "保留旧别名及值类型");
        var cleared = Save(legacy, legacy);
        Check(cleared.PlcFilter.Count == 1 && cleared.PlcFilter["custom"].GetInt32() == 42, "清除旧别名，不影响其他属性");
        return assertions;
    }
}
