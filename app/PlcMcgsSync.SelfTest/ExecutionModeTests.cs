using System;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class ExecutionModeTests
{
    public static int Run()
    {
        int checks = 0;
        void Check(bool condition, string reason)
        {
            if (!condition) throw new InvalidOperationException("执行回执校验失败 · " + reason);
            checks++;
        }
        static ExecutionEvidence Mode(string value) => new() { ExecutionMode = value };
        foreach (var (platform, online, offline, other) in new[]
        {
            ("mcgs_stu", "online_stu", "offline_mcs", "online_pro"),
            ("mcgs_pro", "online_pro", "offline_mcp", "offline_mcs")
        })
        {
            var binding = new BindingInfo { HmiPlatform = platform };
            var forced = binding with { HmiMode = online };
            Check(ExecutionBadge.AcceptsMode(binding, Mode(online)) && ExecutionBadge.AcceptsMode(binding, Mode(offline)),
                platform + " 自动选择本平台在线或离线");
            Check(!ExecutionBadge.AcceptsMode(binding, Mode(other)) &&
                ExecutionBadge.AcceptsMode(binding, Mode("new_route")), platform + " 校验目标平台且允许新增执行模式");
            Check(!ExecutionBadge.AcceptsMode(forced, Mode(offline)) &&
                !ExecutionBadge.AcceptsMode(binding with { HmiMode = offline }, Mode(online)),
                platform + " 强制模式禁止切换");
            Check(ExecutionBadge.AcceptsMode(forced, Mode(online) with { HmiMode = "auto" }) &&
                !ExecutionBadge.AcceptsMode(forced, Mode(online) with { Receipt = Mode(offline) }),
                platform + " 执行层和原厂回执要一致");
            Check(!ExecutionBadge.AcceptsMode(binding, Mode(online) with { Receipt = new() { RealWriteSupported = false } }),
                platform + " 回执中只读能力不能被绑定覆盖");
            var plan = new SyncPlan("r", "b", "option_a", "t", new(0, 0, 0), []) { HmiMode = "auto" };
            var run = new RunInfo("r", "b", "manual", "option_a", "applied", "t", Plan: plan)
            {
                ExecutionMode = "auto", Receipt = new() { ExecutionMode = online, NativeCompileVerified = true }
            };
            Check(new RunRow(run).Badge.Label == "在线同步 · 已编译检查", platform + " 历史按当次回执显示");
            Check(new RunRow(run with { NativeCompileVerified = false }).Badge.Label == "在线同步 · 待检查",
                platform + " 外层未验证优先");
            Check(new RunRow(run with { Status = "dry_run" }).Badge.Label == "在线同步 · 待检查",
                platform + " 预检不能当作原厂检查通过");
            Check(new RunRow(run with { Status = "failed" }).Badge.Label == "在线同步 · 待检查",
                platform + " 失败记录不能误报成功");
            Check(new RunRow(run with { Receipt = null, Plan = plan with { ExecutionMode = offline } })
                .Badge.Label == "离线写入 · 需打开软件检查", platform + " 顶层自动配置不覆盖计划内实际路线");
            Check(new RunRow(run with { Receipt = Mode(offline) }).Badge.Label == "离线写入 · 需打开软件检查",
                platform + " 历史离线不冒充原厂 F4");
            var verified = ExecutionBadge.WithEvidence(plan, run);
            var next = new ApplyResult("r", "partial", 1, 1) { ExecutionMode = online };
            Check(ExecutionBadge.From(ExecutionBadge.WithEvidence(verified, next)).Label == "在线同步 · 待检查",
                platform + " 分批写入不继承上一批的通过凭据");
            Check(ExecutionBadge.From(next with { NativeCompileVerified = true,
                Receipt = Mode(online) with { NativeCompileVerified = false } }).Label == "在线同步 · 待检查",
                platform + " 内层未验证优先");
            Check(new BindingRow(forced with { NativeCompileVerified = true }, false).Badge.Label == "在线同步",
                platform + " 配置列独立于运行结果");
        }
        Check(!ExecutionBadge.AcceptsMode(new BindingInfo(), Mode("read_only")), "只读比对不能写入");
        Check(ExecutionBadge.From(new ExecutionEvidence { NativeCompileVerified = true }).Label == "请确认写入方式",
            "无执行方式时不能仅靠 F4 标志推断在线成功");
        return checks;
    }
}
