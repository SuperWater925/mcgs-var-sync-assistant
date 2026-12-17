using System;
using System.Globalization;
using System.IO;
using System.Collections.Generic;

namespace PlcMcgsSync.App;

public sealed record StartupOptions(int Port = StartupOptions.DefaultPortValue, bool Minimized = false,
    string Host = "127.0.0.1", string? Url = null, string? Python = null, string? Db = null,
    string? EngineRoot = null, string? SettingsFile = null)
{
    public const int DefaultPortValue = 18765;
    public Uri Endpoint => Url != null ? new Uri(Url) : new UriBuilder("http", Host, Port).Uri;
    public string Address => Endpoint.AbsoluteUri.TrimEnd('/');

    public string DescribePaths(HealthInfo? health, string? engineRoot)
    {
        var directory = Path.Combine(engineRoot ?? "", "engine", "state");
        var db = health?.DbPath ?? Db ?? Path.Combine(directory, "registry.sqlite3");
        var state = health?.StateDir ?? db + ".state";
        var prefix = Path.Combine(directory, $"engine.{Port}");
        var log = health?.LogPath == null
            ? $"启动记录（默认）    {prefix}.log\n启动错误记录（默认）    {prefix}.err.log"
            : $"服务日志    {health.LogPath}";
        return $"同步记录文件{(health?.DbPath == null ? "（默认）" : "")}    {db}\n" +
               $"服务状态目录{(health?.StateDir == null ? "（默认）" : "")}    {state}\n{log}";
    }

    public static StartupOptions Parse(string[] args) => Parse(args, Environment.GetEnvironmentVariable);

    internal static StartupOptions Parse(string[] args, Func<string, string?> environment)
    {
        var values = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        bool minimized = false;
        for (int i = 0; i < args.Length; ++i)
        {
            string arg = args[i];
            if (arg.ToLowerInvariant() is "--minimized" or "--tray") { minimized = true; continue; }
            string[] pair = arg.Split('=', 2);
            string key = pair[0].ToLowerInvariant();
            if (key is not ("--port" or "--host" or "--url" or "--python" or "--engine-root" or "--db" or "--settings"))
                throw new ArgumentException($"无法识别启动参数 {key}。");
            string value = pair.Length == 2 ? pair[1] : ++i < args.Length ? args[i] : "";
            if (string.IsNullOrWhiteSpace(value) || !values.TryAdd(key, value.Trim()))
                throw new ArgumentException($"请为 {key} 指定一个值。");
        }
        string? Get(string key)
        {
            if (values.TryGetValue("--" + key, out var value)) return value;
            var suffix = key.Replace('-', '_').ToUpperInvariant();
            var setting = environment("PLCMCGSSYNC_" + suffix);
            if (string.IsNullOrWhiteSpace(setting)) setting = environment("PLC_MCGS_SYNC_" + suffix);
            return string.IsNullOrWhiteSpace(setting) ? null : setting.Trim();
        }
        // An explicit endpoint is self-contained. Ignore an unrelated stale
        // environment port unless the caller also passed --port.
        var url = values.ContainsKey("--host") && !values.ContainsKey("--url") ? null : Get("url");
        var portText = url != null && !values.ContainsKey("--port") ? null : Get("port");
        int port = DefaultPortValue;
        if (portText != null && (!int.TryParse(portText, NumberStyles.None, CultureInfo.InvariantCulture, out port)
            || port is <= 0 or > 65535)) throw new ArgumentException("端口需要在 1 到 65535 之间。");
        var host = Get("host") ?? "127.0.0.1";
        if (url != null)
        {
            if (!Uri.TryCreate(url, UriKind.Absolute, out var uri) || uri.Scheme is not ("http" or "https")
                || uri.Port <= 0 || uri.Query != "" || uri.Fragment != "" || uri.UserInfo != "")
                throw new ArgumentException("服务地址需要为 HTTP 或 HTTPS 地址。");
            var builder = new UriBuilder(uri);
            if (values.ContainsKey("--port")) builder.Port = port;
            url = builder.Uri.AbsoluteUri.TrimEnd('/') + "/";
            port = builder.Port;
            host = builder.Host;
        }
        if (Uri.CheckHostName(host) == UriHostNameType.Unknown)
            throw new ArgumentException("请指定有效的服务主机名或 IP 地址。");
        string? FullPath(string key) => Get(key) is { } value ? Path.GetFullPath(value.Trim('"')) : null;
        return new(port, minimized, host, url, Get("python"), FullPath("db"), FullPath("engine-root"), FullPath("settings"));
    }

    public string? FindEngineRoot()
    {
        if (EngineRoot != null)
        {
            var supplied = new DirectoryInfo(EngineRoot);
            if (supplied.Name.Equals("engine", StringComparison.OrdinalIgnoreCase) &&
                File.Exists(Path.Combine(supplied.FullName, "server.py")) &&
                !File.Exists(Path.Combine(supplied.FullName, "engine", "server.py")))
                return supplied.Parent?.FullName ?? EngineRoot;
            return EngineRoot;
        }
        DirectoryInfo? root = new(AppContext.BaseDirectory);
        while (root != null && !File.Exists(Path.Combine(root.FullName, "engine", "server.py")))
            root = root.Parent;
        return root?.FullName;
    }
}
