using System;
using System.Globalization;
using System.IO;

namespace PlcMcgsSync.App;

public sealed record StartupOptions(int Port = StartupOptions.DefaultPortValue, bool Minimized = false)
{
    public const int DefaultPortValue = 18765;
    public Uri Endpoint => new($"http://127.0.0.1:{Port}/");
    public string Address => Endpoint.GetLeftPart(UriPartial.Authority);

    public string DescribePaths(HealthInfo? health, string? engineRoot)
    {
        var directory = Path.Combine(engineRoot ?? "", "engine", "state");
        var db = health?.DbPath ?? Path.Combine(directory, "registry.sqlite3");
        var state = health?.StateDir ?? db + ".state";
        var prefix = Path.Combine(directory, $"engine.{Port}");
        var log = health?.LogPath == null
            ? $"启动记录（默认）    {prefix}.log\n启动错误记录（默认）    {prefix}.err.log"
            : $"服务日志    {health.LogPath}";
        return $"同步记录文件{(health?.DbPath == null ? "（默认）" : "")}    {db}\n" +
               $"服务状态目录{(health?.StateDir == null ? "（默认）" : "")}    {state}\n{log}";
    }

    public static StartupOptions Parse(string[] args)
    {
        int? port = null;
        bool minimized = false;
        for (int i = 0; i < args.Length; ++i)
        {
            if (args[i].Equals("--minimized", StringComparison.OrdinalIgnoreCase) ||
                args[i].Equals("--tray", StringComparison.OrdinalIgnoreCase))
            {
                minimized = true;
                continue;
            }
            if (args[i].Equals("--port", StringComparison.OrdinalIgnoreCase) && !port.HasValue && ++i < args.Length &&
                int.TryParse(args[i], NumberStyles.None, CultureInfo.InvariantCulture, out var value) && value is > 0 and <= 65535)
                port = value;
            else throw new ArgumentException("启动参数有误。可用的启动方式为 PlcMcgsSync.App.exe [--port 1-65535] [--minimized|--tray]");
        }
        return new(port ?? DefaultPortValue, minimized);
    }

    public static string? FindEngineRoot()
    {
        DirectoryInfo? root = new(AppContext.BaseDirectory);
        while (root != null && !File.Exists(Path.Combine(root.FullName, "engine", "server.py")))
            root = root.Parent;
        return root?.FullName;
    }
}
