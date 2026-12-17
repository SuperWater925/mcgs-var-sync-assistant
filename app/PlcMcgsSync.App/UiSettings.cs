using System;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Threading;

namespace PlcMcgsSync.App;

internal sealed class UiSettings
{
    private const string NotificationsKey = "system_notifications_enabled";
    private const string OnTopKey = "always_on_top";
    private readonly record struct Values(bool Notifications, bool OnTop);

    private readonly string _path;
    private Values _current = new(Notifications: true, OnTop: false);
    private bool? _pendingNotifications;
    private bool? _pendingOnTop;

    public UiSettings() : this(DefaultPath()) { }

    internal static string SettingsPath(StartupOptions options, string? root)
    {
        if (options.SettingsFile != null) return options.SettingsFile;
        if (root != null && File.Exists(Path.Combine(root, "runtime", "python", "python.exe")))
            return Path.Combine(root, "engine", "state", "ui-settings.json");
        return DefaultPath();
    }

    internal UiSettings(string path)
    {
        _path = path;
        Refresh();
    }

    private static string DefaultPath()
    {
        string root = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        return root.Length == 0 ? "" : Path.Combine(root, "PlcMcgsSync", "ui-settings.json");
    }

    public event Action<bool>? NotificationsChanged;
    public event Action<bool>? AlwaysOnTopChanged;

    public bool SystemNotificationsEnabled
    {
        get => _current.Notifications;
        set
        {
            if (_current.Notifications == value) return;
            _pendingNotifications = value;
            Save();
        }
    }

    public bool AlwaysOnTop
    {
        get => _current.OnTop;
        set
        {
            if (_current.OnTop == value) return;
            _pendingOnTop = value;
            Save();
        }
    }

    // A failed save only pins the affected setting in memory. The other one
    // can still follow changes made in another running copy.
    private Values Merge(Values disk) => new(
        _pendingNotifications ?? disk.Notifications, _pendingOnTop ?? disk.OnTop);

    private void Apply(Values next)
    {
        var previous = _current;
        _current = next;
        if (previous.Notifications != next.Notifications) NotificationsChanged?.Invoke(next.Notifications);
        if (previous.OnTop != next.OnTop) AlwaysOnTopChanged?.Invoke(next.OnTop);
    }

    public void Refresh()
    {
        Values next;
        try { next = Merge(Read()); }
        catch (Exception ex) when (IsSettingsError(ex)) { return; }
        Apply(next);
    }

    private Values Read()
    {
        if (!File.Exists(_path)) return _current;
        try
        {
            using var file = File.Open(_path, FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete);
            using var json = JsonDocument.Parse(file);
            if (json.RootElement.ValueKind != JsonValueKind.Object) return _current;
            bool ReadFlag(string key, bool fallback) =>
                json.RootElement.TryGetProperty(key, out var field) &&
                field.ValueKind is JsonValueKind.True or JsonValueKind.False ? field.GetBoolean() : fallback;
            return new(ReadFlag(NotificationsKey, _current.Notifications), ReadFlag(OnTopKey, _current.OnTop));
        }
        catch (JsonException) { return _current; }
    }

    private void Save()
    {
        var next = Merge(_current);
        try
        {
            string path = Path.GetFullPath(_path);
            // Serialize read/merge/replace across desktop instances. An atomic
            // rename alone would let simultaneous edits overwrite the other flag.
            var key = SHA256.HashData(Encoding.UTF8.GetBytes(path.ToUpperInvariant()));
            using var gate = new Mutex(false, @"Local\PlcMcgsSync.UiSettings." + Convert.ToHexString(key));
            bool acquired;
            try { acquired = gate.WaitOne(150); }
            catch (AbandonedMutexException) { acquired = true; }
            if (acquired)
            {
                try
                {
                    next = Merge(Read());
                    WriteAtomically(path, next);
                    _pendingNotifications = _pendingOnTop = null;
                }
                finally { gate.ReleaseMutex(); }
            }
        }
        catch (Exception ex) when (IsSettingsError(ex)) { }
        Apply(next);
    }

    private static void WriteAtomically(string path, Values values)
    {
        string directory = Path.GetDirectoryName(path) ?? throw new IOException();
        Directory.CreateDirectory(directory);
        string? pending = null;
        try
        {
            string temp = Path.Combine(directory, $".ui-settings-{Guid.NewGuid():N}.tmp");
            using (var file = File.Open(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                pending = temp;
                using var writer = new Utf8JsonWriter(file);
                writer.WriteStartObject();
                writer.WriteBoolean(NotificationsKey, values.Notifications);
                writer.WriteBoolean(OnTopKey, values.OnTop);
                writer.WriteEndObject();
            }
            File.Move(temp, path, overwrite: true);
            pending = null;
        }
        finally
        {
            if (pending != null)
            {
                try { File.Delete(pending); }
                catch (Exception ex) when (IsSettingsError(ex)) { }
            }
        }
    }

    private static bool IsSettingsError(Exception ex) => ex is IOException or UnauthorizedAccessException
        or WaitHandleCannotBeOpenedException or ArgumentException or NotSupportedException or System.Security.SecurityException;
}
