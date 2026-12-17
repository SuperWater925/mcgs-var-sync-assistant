using System;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class WordingTests
{
    public static int Run()
    {
        int checks = 0;
        void Check(bool condition, string name)
        {
            if (!condition) throw new InvalidOperationException("界面文案检查失败 · " + name);
            checks++;
        }

        foreach (var (source, expected) in new[]
        {
            ("HTTP 409 · 目标工程已变更", "目标工程已变更"),
            ("HTTP 400 · {\"message\":\"请检查HMI工程\"}", "请检查触摸屏工程"),
            ("HTTP 409 · Conflict", "当前状态不允许此操作，请刷新后重试。 Conflict"),
            ("HTTP 503 · Service Unavailable", "本地服务暂时不可用，请重新连接。 Service Unavailable"),
            ("sqlite3.OperationalError: database is locked", "同步记录正在使用中，请稍后重试。"),
            ("HTTP 409 · ObjData和WndDevice不一致", "触摸屏变量表和触摸屏设备设置不一致"),
            ("SHA-256 摘要不一致，请回滚", "文件校验码不一致，请恢复"),
            ("方案 A · 已静默同步 3 项", "自动同步 · 已自动同步 3 项"),
            ("方案 B · 仅扫描 Diff", "手动确认 · 仅对比查看"),
            ("同步引擎 · 采纳存量基线", "本地服务 · 识别已有变量"),
            ("在线热写 · F4 已验证", "在线同步 · 已编译检查"),
            ("在线热写 · F4 未验证", "在线同步 · 待检查"),
            ("离线安全写入 · 待原厂 F4", "离线写入 · 需打开软件检查"),
            ("有 6 处画面/策略引用", "画面或脚本用到 6 处"),
            ("有 2 处引用", "画面或脚本用到 2 处"),
            ("西门子 S7Plus 符号驱动 (1200/1500)", "西门子 S7Plus（1200/1500）"),
            ("汇川 Inovance FreeTag 符号驱动", "汇川 Inovance FreeTag"),
            ("西门子 S7 TCP 绝对地址驱动", "西门子 S7 TCP"),
            ("不支持符号寻址", "不支持按变量名通信"),
            ("绝对寻址", "按地址通信"),
            ("DB.HMI_1", "DB.HMI_1"),
            ("\t=1", "\t=1")
        })
            Check(Display.Friendly(source) == expected, source);

        Check(Display.FriendlyError("Failed to connect to 127.0.0.1:18765").Contains("重新连接"), "隐藏服务地址");
        Check(Display.FriendlyError("Unhandled failure").Contains("Unhandled failure"), "未识别的英文异常");
        Check(Display.FriendlyError("PROJECT_UNSAVED").Contains("保存工程"), "保存后再试");
        Check(Display.ReferenceLocation("page=DB.HMI / control=温度=1") == "画面 DB.HMI / 控件 温度=1",
            "不翻译画面和控件名称");
        var project = new BindingInfo { SyncPolicy = "option_b", S7PlusDirectionPolicy = "native",
            Name = "HMI_1", HmiDevice = "设备0" };
        var view = new BindingRow(project, false);
        Check(view.Policy == "手动确认" && view.Direction == "全部可读写（默认）" &&
              project is { SyncPolicy: "option_b", S7PlusDirectionPolicy: "native", Name: "HMI_1" }, "配置与展示分开");
        Check(!view.DriverDetail.Contains("siemens_s7plus") && view.DriverDetail.Contains("S7Plus"), "驱动显示名称");
        var record = new RunInfo("r", "b", "rollback", "option_a", "restored", "t",
            ErrorMessage: "HTTP 409 · 目标工程已变更");
        var history = new RunRow(record);
        Check(history is { State: "已恢复", Trigger: "恢复", Policy: "自动同步", Note: "目标工程已变更" } &&
            record.ErrorMessage!.StartsWith("HTTP 409"), "记录使用中文，诊断保留原文");
        Check(new RunRow(record with { Status = "future_state", Trigger = "future_trigger" })
            is { State: "状态未知", Trigger: "其他" }, "未识别的内部代号不直接显示");
        return checks;
    }
}
