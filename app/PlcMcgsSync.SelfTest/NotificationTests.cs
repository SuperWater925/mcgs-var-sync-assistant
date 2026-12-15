using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class NotificationTests
{
    private const string Key = "system_notifications_enabled";

    internal sealed class FakeIcon : ITrayIcon
    {
        public bool NotificationsChecked { get; set; }
        public event Action<bool>? NotificationsClicked;
        public bool AlwaysOnTopChecked { get; set; }
        public event Action<bool>? AlwaysOnTopClicked;
        public int DisposeCalls { get; private set; }
        public List<(string Title, string Message, bool Warning)> Balloons { get; } = [];

        public void Click(bool enabled)
        {
            NotificationsChecked = enabled;
            NotificationsClicked?.Invoke(enabled);
        }

        public void ClickAlwaysOnTop(bool enabled)
        {
            AlwaysOnTopChecked = enabled;
            AlwaysOnTopClicked?.Invoke(enabled);
        }

        public void ShowBalloon(string title, string message, bool warning) =>
            Balloons.Add((title, message, warning));

        // Keep event handlers intact so the test can detect a missed unsubscription.
        public void Dispose() => ++DisposeCalls;
    }

    public static int Run()
    {
        int checks = 0;
        void Check(bool ok, string description)
        {
            if (!ok) throw new InvalidOperationException("系统通知检查失败 · " + description);
            ++checks;
        }

        void CheckBalloons(TrayService tray, FakeIcon icon, bool enabled)
        {
            int start = icon.Balloons.Count;
            tray.Notify("同步完成", "已同步 3 个变量");
            tray.Notify("对比完成", "有 2 项变更需要查看", false);
            tray.Notify("需要手动确认", "画面正在使用这个变量", true);
            tray.Notify("同步失败", "工程暂时无法写入", true);
            if (!enabled)
            {
                Check(icon.Balloons.Count == start, "关闭通知时同时屏蔽普通消息和警告");
                return;
            }
            Check(icon.Balloons.Skip(start).SequenceEqual([
                ("同步完成", "已同步 3 个变量", false),
                ("对比完成", "有 2 项变更需要查看", false),
                ("需要手动确认", "画面正在使用这个变量", true),
                ("同步失败", "工程暂时无法写入", true)
            ]), "开启通知后按原顺序发送一次，保留标题、内容和警告类型");
        }

        var dir = Directory.CreateDirectory(Path.Combine(AppContext.BaseDirectory,
            "notifications-" + Guid.NewGuid().ToString("N")));
        string path = Path.Combine(dir.FullName, "settings.json");
        try
        {
            void CheckSaved(bool enabled)
            {
                using var json = JsonDocument.Parse(File.ReadAllBytes(path));
                Check(json.RootElement.ValueKind == JsonValueKind.Object &&
                    json.RootElement.TryGetProperty(Key, out var value) &&
                    value.ValueKind == (enabled ? JsonValueKind.True : JsonValueKind.False),
                    $"设置文件保存 JSON 布尔值 {enabled}");
                Check(new UiSettings(path).SystemNotificationsEnabled == enabled, "新实例读取已保存的开关");
                Check(dir.EnumerateFileSystemInfos().Count() == 1, "成功保存后未留下临时文件");
            }

            Check(new UiSettings(path).SystemNotificationsEnabled, "首次使用默认开启");
            string[] invalid =
            [
                "", "{", "[]", "null", "{}", """{"other":false}""",
                """{"system_notifications_enabled":null}""",
                """{"system_notifications_enabled":"false"}""",
                """{"system_notifications_enabled":0}""",
                """{"system_notifications_enabled":[]}"""
            ];
            foreach (string text in invalid)
            {
                File.WriteAllText(path, text);
                Check(new UiSettings(path).SystemNotificationsEnabled, "首次读取无效设置默认开启 · " + text);
            }

            File.WriteAllText(path, """{"system_notifications_enabled":false}""");
            var settings = new UiSettings(path);
            bool mainChecked = settings.SystemNotificationsEnabled;
            var changes = new List<bool>();
            void MainChanged(bool enabled)
            {
                mainChecked = enabled;
                changes.Add(enabled);
            }
            settings.NotificationsChanged += MainChanged;
            var icon = new FakeIcon { NotificationsChecked = true };
            using var tray = new TrayService(settings, icon);

            void CheckState(bool enabled, int expectedEvents, string description)
            {
                Check(settings.SystemNotificationsEnabled == enabled && mainChecked == enabled &&
                    icon.NotificationsChecked == enabled && tray.NotificationsEnabled == enabled, description);
                Check(changes.Count == expectedEvents && (changes.Count == 0 || changes[^1] == enabled),
                    description + "，每次有效切换只通知一次");
            }

            CheckState(false, 0, "启动时主窗口和菜单都采用已保存的关闭状态");
            CheckBalloons(tray, icon, false);
            settings.SystemNotificationsEnabled = true;
            CheckState(true, 1, "主窗口开启后同步菜单");
            CheckSaved(true);
            CheckBalloons(tray, icon, true);
            settings.SystemNotificationsEnabled = true;
            tray.NotificationsEnabled = true;
            icon.Click(true);
            settings.Refresh();
            CheckState(true, 1, "重复赋值、点击或刷新保持原状态");

            icon.Click(false);
            CheckState(false, 2, "托盘关闭后同步主窗口");
            CheckSaved(false);
            CheckBalloons(tray, icon, false);
            File.Delete(path);
            settings.Refresh();
            CheckState(false, 2, "运行中设置文件丢失时保留当前开关");
            foreach (string text in invalid)
            {
                File.WriteAllText(path, text);
                settings.Refresh();
                CheckState(false, 2, "运行中无法读取有效设置时保留关闭状态 · " + text);
            }
            icon.Click(true);
            CheckState(true, 3, "托盘重新开启后同步主窗口");
            CheckSaved(true);
            CheckBalloons(tray, icon, true);
            tray.NotificationsEnabled = false;
            CheckState(false, 4, "通过托盘服务属性关闭后更新两处开关");
            CheckSaved(false);

            var other = new UiSettings(path);
            other.SystemNotificationsEnabled = true;
            settings.Refresh();
            settings.Refresh();
            CheckState(true, 5, "重复读取另一个实例保存的开启状态");
            CheckBalloons(tray, icon, true);
            settings.SystemNotificationsEnabled = false;
            CheckState(false, 6, "主窗口关闭后同步菜单");
            other.Refresh();
            Check(!other.SystemNotificationsEnabled, "另一个实例读取主窗口保存的关闭状态");
            CheckBalloons(tray, icon, false);
            CheckSaved(false);

            tray.Dispose();
            tray.Dispose();
            Check(icon.DisposeCalls == 1, "重复释放只销毁一次托盘图标");
            icon.Click(true);
            Check(!settings.SystemNotificationsEnabled && !mainChecked && changes.Count == 6,
                "释放后忽略菜单事件");
            icon.NotificationsChecked = false;
            settings.SystemNotificationsEnabled = true;
            Check(mainChecked && !icon.NotificationsChecked && changes.Count == 7,
                "释放后主窗口仍收到设置变更，菜单不再更新");
            CheckBalloons(tray, icon, false);
            settings.NotificationsChanged -= MainChanged;

            // A mute in another instance must take effect even before the next poll.
            var secondIcon = new FakeIcon();
            using (var secondTray = new TrayService(new UiSettings(path), secondIcon))
            {
                Check(secondIcon.NotificationsChecked, "第二个实例启动时读取已开启的提醒");
                settings.SystemNotificationsEnabled = false;
                CheckBalloons(secondTray, secondIcon, false);
                Check(!secondIcon.NotificationsChecked, "收到新消息前已采用其他实例的静音设置");
                secondIcon.Click(true);
                settings.Refresh();
                Check(mainChecked, "其他实例通过菜单开启后主窗口刷新勾选状态");
                CheckBalloons(secondTray, secondIcon, true);
            }

            if (OperatingSystem.IsWindows())
            {
                // Simulate a reader that permits loading but prevents atomic replacement.
                var locked = new UiSettings(path);
                using (File.Open(path, FileMode.Open, FileAccess.Read, FileShare.Read))
                    locked.SystemNotificationsEnabled = false;
                CheckSaved(true);
                locked.Refresh();
                Check(!locked.SystemNotificationsEnabled, "替换文件失败后未被磁盘上的旧值重新开启");
                locked.SystemNotificationsEnabled = true;
                locked.SystemNotificationsEnabled = false;
                CheckSaved(false);
            }

            // A directory at the target file path fails both file reads and replacement.
            // This works under elevated accounts without changing any system permissions.
            var unavailable = dir.CreateSubdirectory("unwritable.json");
            var memory = new UiSettings(unavailable.FullName);
            var memoryIcon = new FakeIcon();
            using var memoryTray = new TrayService(memory, memoryIcon);
            Check(memory.SystemNotificationsEnabled && memoryIcon.NotificationsChecked,
                "首次读取被拒时默认开启");
            memory.SystemNotificationsEnabled = false;
            memory.Refresh();
            Check(!memoryTray.NotificationsEnabled && !memoryIcon.NotificationsChecked,
                "保存和刷新均失败时保留内存中的关闭状态");
            CheckBalloons(memoryTray, memoryIcon, false);
            memoryIcon.Click(true);
            Check(memory.SystemNotificationsEnabled && memoryTray.NotificationsEnabled,
                "无法保存时仍可从托盘重新开启");
            CheckBalloons(memoryTray, memoryIcon, true);
            Check(Directory.Exists(unavailable.FullName) && !unavailable.EnumerateFileSystemInfos().Any() &&
                dir.EnumerateFileSystemInfos().Count() == 2, "保存失败时保留原目录且清理临时文件");
            return checks;
        }
        finally
        {
            dir.Delete(recursive: true);
        }
    }
}
