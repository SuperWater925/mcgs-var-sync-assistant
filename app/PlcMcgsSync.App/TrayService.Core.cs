using System;

namespace PlcMcgsSync.App;

internal interface ITrayIcon : IDisposable
{
    bool NotificationsChecked { get; set; }
    event Action<bool>? NotificationsClicked;
    bool AlwaysOnTopChecked { get; set; }
    event Action<bool>? AlwaysOnTopClicked;
    void ShowBalloon(string title, string message, bool warning);
}

internal sealed partial class TrayService : IDisposable
{
    private readonly UiSettings _settings;
    private readonly ITrayIcon _icon;
    private bool _disposed;

    internal TrayService(UiSettings settings, ITrayIcon icon)
    {
        _settings = settings;
        _icon = icon;
        _icon.NotificationsChecked = NotificationsEnabled;
        _icon.NotificationsClicked += ToggleNotifications;
        _settings.NotificationsChanged += UpdateNotifications;
        _icon.AlwaysOnTopChecked = AlwaysOnTop;
        _icon.AlwaysOnTopClicked += ToggleAlwaysOnTop;
        _settings.AlwaysOnTopChanged += UpdateAlwaysOnTop;
    }

    public bool NotificationsEnabled
    {
        get => _settings.SystemNotificationsEnabled;
        set => _settings.SystemNotificationsEnabled = value;
    }

    public bool AlwaysOnTop
    {
        get => _settings.AlwaysOnTop;
        set => _settings.AlwaysOnTop = value;
    }

    private void ToggleNotifications(bool enabled) => NotificationsEnabled = enabled;
    private void UpdateNotifications(bool enabled) => _icon.NotificationsChecked = enabled;
    private void ToggleAlwaysOnTop(bool enabled) => AlwaysOnTop = enabled;
    private void UpdateAlwaysOnTop(bool enabled) => _icon.AlwaysOnTopChecked = enabled;

    public void Notify(string title, string message, bool warning = false)
    {
        if (_disposed || !NotificationsEnabled) return;
        // Respect a mute saved by a second instance since the last status refresh.
        _settings.Refresh();
        if (NotificationsEnabled) _icon.ShowBalloon(title, message, warning);
    }

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        _settings.NotificationsChanged -= UpdateNotifications;
        _icon.NotificationsClicked -= ToggleNotifications;
        _settings.AlwaysOnTopChanged -= UpdateAlwaysOnTop;
        _icon.AlwaysOnTopClicked -= ToggleAlwaysOnTop;
        _icon.Dispose();
    }
}
