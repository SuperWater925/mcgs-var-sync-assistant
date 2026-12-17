using System;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text.Json;

namespace PlcMcgsSync.App;

internal sealed class EngineIdentityException(string reason, Exception? inner = null, bool changed = false)
    : InvalidOperationException(reason + (changed ? "" : "请用当前目录的启动脚本重启服务，或更换端口后重新连接。"), inner)
{
    internal bool InstanceChanged => changed;

    internal static EngineIdentityException Changed(Exception? cause = null) =>
        new("本地服务实例已变更，已停止提交。请点击「重新连接」核验服务，再打开工程核对设置。" + cause?.Message,
            cause, changed: true);
}

// Keep this object stable across polls of the same instance. A form, an in-flight
// probe and a business request must never silently inherit a replacement session.
internal sealed record EngineSession(HealthInfo? Health, bool Ready, bool RequiresReconnect = false)
{
    internal bool Bound => !string.IsNullOrWhiteSpace(Health?.InstanceId) && !string.IsNullOrWhiteSpace(Health.CodeRoot);

    internal void CheckReady()
    {
        if (RequiresReconnect) throw EngineIdentityException.Changed();
        if (!Ready) throw new EngineIdentityException("尚未确认本地服务身份，无法读取或修改工程。");
    }
}

// Use the endpoint actually contacted. An explicit URL cannot opt the default
// loopback port out of verification. Remote paths belong to the remote host.
internal sealed record EngineIdentity(bool Managed, string? Root, string? Db)
{
    internal static EngineIdentity? ForEndpoint(Uri endpoint, StartupOptions? options, string? root = null)
    {
        if (!endpoint.IsLoopback && !endpoint.IdnHost.TrimEnd('.').Equals("localhost", StringComparison.OrdinalIgnoreCase))
            return null;
        bool managed = endpoint.Port == StartupOptions.DefaultPortValue ||
            options is { Url: null } or { EngineRoot: not null };
        if (!managed && options?.Db == null) return null;
        if (managed) root ??= (options ?? new StartupOptions()).FindEngineRoot();
        return new(managed, root, options?.Db);
    }

    internal static HealthInfo Verify(HealthInfo health, EngineIdentity? expected)
    {
        if (health.Service != "PlcMcgsSync.Engine" || health.ActiveWatchers == null)
            throw new JsonException("无法确认本地服务是否正常，请检查连接。");
        if (health is { InstanceId: not null, CodeRoot: not null })
        {
            if (health.InstanceId.Length == 0 || health.InstanceId != health.InstanceId.Trim() ||
                health.InstanceId.Any(c => !char.IsAscii(c) || char.IsControl(c)))
                throw new EngineIdentityException("服务实例标识（instance_id）必须为非空 ASCII 文本。");
            if (health.CodeRoot.Length == 0 || health.CodeRoot != health.CodeRoot.Trim() || health.CodeRoot.Any(char.IsControl))
                throw new EngineIdentityException("服务程序目录（code_root）为空或包含无效字符。");
            // A remote host can report a POSIX path. Never resolve it against our working directory.
            if (AbsolutePath(health.CodeRoot))
                health = health with { CodeRoot = Path.TrimEndingDirectorySeparator(Path.GetFullPath(health.CodeRoot)) };
        }
        if (expected == null) return health;

        if (expected.Managed)
        {
            if (string.IsNullOrWhiteSpace(health.CodeRoot))
                throw new EngineIdentityException("本地服务可能是旧版本，缺少程序目录（code_root）。");
            if (!AbsolutePath(expected.Root) || !Directory.Exists(expected.Root))
                throw new EngineIdentityException("找不到当前程序的服务目录，请检查解压位置。");
            if (!AbsolutePath(health.CodeRoot) || !EngineApiClient.SamePath(expected.Root!, health.CodeRoot) ||
                !Directory.Exists(health.CodeRoot))
                throw new EngineIdentityException($"本地服务程序目录（code_root）不匹配。当前目录为「{expected.Root}」，服务返回「{health.CodeRoot}」。");
        }

        // Never resolve a relative path from a different process against our cwd.
        if (EngineApiClient.NormalizeFilePath(health.DbPath) is not { } db || (expected.Db != null &&
            (!db.Equals(EngineApiClient.NormalizeFilePath(expected.Db), StringComparison.OrdinalIgnoreCase) ||
             Directory.Exists(expected.Db))))
            throw new EngineIdentityException($"服务台账文件（db_path）缺失、无效或不匹配。期望「{expected.Db ?? "绝对文件路径"}」，服务返回「{health.DbPath}」。");

        if (expected.Managed && (string.IsNullOrWhiteSpace(health.Version) || health.Pid is not > 0 ||
            string.IsNullOrWhiteSpace(health.InstanceId) || EngineApiClient.NormalizeFilePath(health.PythonExecutable) == null ||
            !UtcTimestamp(health.ProcessStartedAt)))
            throw new EngineIdentityException("本地服务的版本或进程身份信息不完整，无法确认服务实例。");
        return health;
    }

    private static bool AbsolutePath(string? path) =>
        !string.IsNullOrWhiteSpace(path) && path == path.Trim() && PlatformOptions.IsFullPath(path);

    internal static bool SameInstance(HealthInfo previous, HealthInfo next) =>
        previous.InstanceId == next.InstanceId && previous.Pid == next.Pid &&
        (previous.CodeRoot == next.CodeRoot ||
            (previous.CodeRoot != null && next.CodeRoot != null && EngineApiClient.SamePath(previous.CodeRoot, next.CodeRoot))) &&
        previous.ProcessStartedAt == next.ProcessStartedAt &&
        string.Equals(previous.PythonExecutable, next.PythonExecutable, StringComparison.OrdinalIgnoreCase) &&
        string.Equals(previous.DbPath, next.DbPath, StringComparison.OrdinalIgnoreCase);

    private static bool UtcTimestamp(string? value) =>
        value != null && (value.EndsWith('Z') || value.EndsWith("+00:00", StringComparison.Ordinal)) &&
        DateTimeOffset.TryParseExact(value, ["yyyy-MM-dd'T'HH:mm:ssK", "yyyy-MM-dd'T'HH:mm:ss.FFFFFFFK"],
            CultureInfo.InvariantCulture, DateTimeStyles.None, out _);
}
