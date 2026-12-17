using System;
using System.Text.RegularExpressions;

namespace PlcMcgsSync.UiCheck;

internal static partial class Program
{
    internal static void CheckRetry()
    {
        // Source strips comments and literals. Balance nested blocks and calls
        // so an unrelated dispatcher call cannot cover a direct control update.
        static int End(string text, Match header, char open, char close)
        {
            if (!header.Success) throw new InvalidOperationException("缺少健康探测或重试分支");
            int depth = 1;
            for (int i = header.Index + header.Length; i < text.Length; i++)
            {
                if (text[i] == open) depth++;
                if (text[i] == close && --depth == 0) return i;
            }
            throw new InvalidOperationException("健康探测或重试分支括号不完整");
        }

        static string Method(string text, string name)
        {
            var header = Regex.Match(text, @"\b" + name + @"\s*\([^;{}]*\)\s*\{");
            return text[(header.Index + header.Length)..End(text, header, '{', '}')];
        }

        string window = Source("MainWindow.xaml.cs");
        string probe = Method(window, "CheckHealth");
        Require(Regex.IsMatch(window, @"\bnew\s+EngineLauncher\s*\([^;]*\bCheckHealth\b") &&
            Regex.IsMatch(probe, @"\bawait\s+_api\s*\.\s*HealthAsync\s*\("),
            "启动器应调用主窗口的异步健康探测");
        var handler = Regex.Match(probe, @"\bcatch\b[^;{}]*\{");
        string failure = probe[handler.Index..End(probe, handler, '{', '}')];
        var dispatch = Regex.Match(failure, @"\bawait\s+(?:this\s*\.\s*)?Dispatcher\s*\.\s*InvokeAsync\s*\(");
        Require(dispatch.Success, "健康探测失败时必须等待窗口 Dispatcher 执行");
        int end = End(failure, dispatch, '(', ')');
        Require(Regex.Matches(probe, @"\bSetConnection\s*\(").Count == 1 &&
            Regex.IsMatch(failure[dispatch.Index..end], @"\bSetConnection\s*\(\s*null\s*\)"),
            "探测只在失败时由 Dispatcher 回写断开，不提前标记已连接");
        Require(Regex.IsMatch(failure[end..], @"\bthrow\s*;"), "回写断开后须重新抛出原始探测异常");

        static bool KeepsContext(string code) =>
            !Regex.IsMatch(code, @"\bConfigureAwait\s*\(\s*false\s*\)");

        static bool ConnectsAfter(string method, string awaitedCall)
        {
            var read = Regex.Match(method, awaitedCall);
            var write = Regex.Match(method, @"\bSetConnection\s*\(\s*(?!null\b)\w+\s*\)");
            return read.Success && write.Success && read.Index < write.Index && KeepsContext(method[..write.Index]);
        }

        Require(ConnectsAfter(Method(window, "RefreshBindings"),
            @"\bawait\s+_api\s*\.\s*GetBindingsWithCapabilitiesAsync\s*\("),
            "刷新应等待读取工程列表完成后在界面线程回写已连接");
        Require(ConnectsAfter(Method(Source("MainWindow.Events.cs"), "Poll"), @"\bawait\s+CheckHealth\s*\("),
            "轮询应等待健康探测返回后在界面线程回写已连接");

        string launcher = Source("EngineLauncher.cs");
        string startup = Method(launcher, "EnsureLocalServiceConnectedAsync");
        string retry = Method(launcher, "WaitForHealthAsync");
        Require(KeepsContext(retry), "延迟和单次探测结束后仍应在调用方上下文重试");
        Require(Regex.IsMatch(startup, @"\bWaitForHealthAsync\s*\(") &&
            Regex.IsMatch(retry, @"\b(?:while|for)\s*\(") &&
            Regex.IsMatch(retry, @"\bawait\s+Task\s*\.\s*Delay\s*\(") &&
            Regex.IsMatch(retry, @"\bawait\s+_health\s*\(") &&
            Regex.IsMatch(retry, @"\bwhen\s*\(\s*IsConnectionRefused\s*\(") &&
            Regex.IsMatch(retry, @"\bEngineIdentity\s*\.\s*Verify\s*\("),
            "冷启动须在连接被拒绝后延迟重试并核对返回的服务身份");
        Console.WriteLine("PASS  N23 cold-start retries + dispatched connection updates (static only)");
    }
}
