using System;
using System.Drawing;
using System.IO;
using Forms = System.Windows.Forms;

namespace PlcMcgsSync.App;

internal sealed partial class TrayService
{
    public TrayService(UiSettings settings, Action open, Action scanAll, Action exit)
        : this(settings, new WindowsTrayIcon(open, scanAll, exit, settings.Refresh)) { }
}

internal sealed class WindowsTrayIcon : ITrayIcon
{
    private const string AppName = "MCGS 变量同步助手";
    private readonly Stream _iconStream;
    private readonly Icon _icon;
    private readonly Forms.ContextMenuStrip _menu;
    private readonly Forms.ToolStripMenuItem _notifications;
    private readonly Forms.ToolStripMenuItem _alwaysOnTop;
    private readonly Forms.NotifyIcon _tray;
    private bool _disposed;

    public event Action<bool>? NotificationsClicked;
    public bool NotificationsChecked
    {
        get => _notifications.Checked;
        set => _notifications.Checked = value;
    }

    public event Action<bool>? AlwaysOnTopClicked;
    public bool AlwaysOnTopChecked
    {
        get => _alwaysOnTop.Checked;
        set => _alwaysOnTop.Checked = value;
    }

    public WindowsTrayIcon(Action open, Action scanAll, Action exit, Action refresh)
    {
        var uri = new Uri("/PlcMcgsSync.App;component/Sync.ico", UriKind.Relative);
        _iconStream = System.Windows.Application.GetResourceStream(uri).Stream;
        _icon = new Icon(_iconStream);
        _menu = new Forms.ContextMenuStrip { ShowImageMargin = false, ShowCheckMargin = true };
        _menu.Opening += (_, _) => refresh();
        _menu.Items.Add("打开主界面", null, (_, _) => open());
        _menu.Items.Add("对比全部工程", null, (_, _) => scanAll());
        _notifications = new Forms.ToolStripMenuItem("弹出系统消息") { CheckOnClick = true };
        _notifications.Click += (_, _) => NotificationsClicked?.Invoke(_notifications.Checked);
        _menu.Items.Add(_notifications);
        _alwaysOnTop = new Forms.ToolStripMenuItem("窗口置顶") { CheckOnClick = true };
        _alwaysOnTop.Click += (_, _) => AlwaysOnTopClicked?.Invoke(_alwaysOnTop.Checked);
        _menu.Items.Add(_alwaysOnTop);
        _menu.Items.Add(new Forms.ToolStripSeparator());
        _menu.Items.Add("退出程序", null, (_, _) => exit());
        _tray = new Forms.NotifyIcon { Text = AppName, Icon = _icon, ContextMenuStrip = _menu };
        _tray.MouseClick += (_, e) =>
        {
            if (e.Button == Forms.MouseButtons.Left) open();
        };
        _tray.BalloonTipClicked += (_, _) => open();
        _tray.Visible = true;
    }

    public void ShowBalloon(string title, string message, bool warning)
    {
        if (_disposed) return;
        _tray.ShowBalloonTip(5000, Fit(title, 63, AppName), Fit(message, 255, "请打开主界面查看详情。"),
            warning ? Forms.ToolTipIcon.Warning : Forms.ToolTipIcon.Info);
    }

    // NOTIFYICONDATA reserves 64 and 256 UTF-16 characters including the terminator.
    private static string Fit(string text, int limit, string fallback)
    {
        text = text?.Replace('\0', ' ').Trim() ?? "";
        if (text.Length == 0) return fallback;
        if (text.Length <= limit) return text;
        int end = limit - 1;
        if (char.IsHighSurrogate(text[end - 1])) end--;
        return text[..end] + "…";
    }

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        _tray.Visible = false;
        _tray.Dispose();
        _menu.Dispose();
        _icon.Dispose();
        _iconStream.Dispose();
    }
}
