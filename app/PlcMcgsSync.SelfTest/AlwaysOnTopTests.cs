using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class AlwaysOnTopTests
{
    public static int Run()
    {
        int checks = 0;
        void Check(bool ok, string description)
        {
            if (!ok) throw new InvalidOperationException("窗口置顶检查失败 · " + description);
            ++checks;
        }

        static bool Matches(UiSettings value, bool top, bool notifications) =>
            value.AlwaysOnTop == top && value.SystemNotificationsEnabled == notifications;

        var dir = Directory.CreateDirectory(Path.Combine(AppContext.BaseDirectory,
            "always-on-top-" + Guid.NewGuid().ToString("N")));
        string path = Path.Combine(dir.FullName, "settings.json");
        try
        {
            void CheckSaved(bool top, bool notifications)
            {
                using var doc = JsonDocument.Parse(File.ReadAllBytes(path));
                var root = doc.RootElement;
                Check(root.ValueKind == JsonValueKind.Object &&
                    root.TryGetProperty("always_on_top", out var topFlag) &&
                    topFlag.ValueKind == (top ? JsonValueKind.True : JsonValueKind.False) &&
                    root.TryGetProperty("system_notifications_enabled", out var notificationFlag) &&
                    notificationFlag.ValueKind == (notifications ? JsonValueKind.True : JsonValueKind.False),
                    "同一个设置文件完整保存置顶和通知两个布尔值");
                Check(Matches(new UiSettings(path), top, notifications), "新实例能读回两个开关");
                Check(dir.EnumerateFileSystemInfos().Count() == 1, "保存后没有遗留临时文件");
            }

            Check(Matches(new UiSettings(path), false, true), "首次使用默认不置顶、开启通知");
            foreach (string invalid in new[] { "", "{", "null", "[]", "{}", """{"always_on_top":"true"}""",
                         """{"always_on_top":1}""", """{"always_on_top":null}""" })
            {
                File.WriteAllText(path, invalid);
                Check(Matches(new UiSettings(path), false, true), "设置损坏或字段类型错误时采用默认值");
            }
            File.WriteAllText(path, """{"always_on_top":true}""");
            Check(Matches(new UiSettings(path), true, true), "仅有置顶设置时默认开启通知");
            File.WriteAllText(path, """{"always_on_top":"true","system_notifications_enabled":false}""");
            Check(Matches(new UiSettings(path), false, false), "置顶字段类型错误时保留有效的通知设置");
            File.WriteAllText(path, """{"always_on_top":true,"system_notifications_enabled":0}""");
            Check(Matches(new UiSettings(path), true, true), "通知字段类型错误时保留有效的置顶设置");

            // Start with the previous single-field configuration, then upgrade through normal menu actions.
            File.WriteAllText(path, """{"system_notifications_enabled":false}""");
            var settings = new UiSettings(path);
            bool mainTop = settings.AlwaysOnTop;
            bool mainNotifications = settings.SystemNotificationsEnabled;
            var topEvents = new List<bool>();
            var notificationEvents = new List<bool>();
            settings.AlwaysOnTopChanged += enabled =>
            {
                mainTop = enabled;
                topEvents.Add(enabled);
            };
            settings.NotificationsChanged += enabled =>
            {
                mainNotifications = enabled;
                notificationEvents.Add(enabled);
            };
            var icon = new NotificationTests.FakeIcon { AlwaysOnTopChecked = true, NotificationsChecked = true };
            using var tray = new TrayService(settings, icon);
            void CheckState(bool top, bool notifications, int topCount, int notificationCount, string description)
            {
                Check(Matches(settings, top, notifications) && mainTop == top && mainNotifications == notifications &&
                    tray.AlwaysOnTop == top && tray.NotificationsEnabled == notifications &&
                    icon.AlwaysOnTopChecked == top && icon.NotificationsChecked == notifications, description);
                Check(topEvents.Count == topCount && notificationEvents.Count == notificationCount,
                    description + "，仅变化的开关触发一次事件");
            }

            CheckState(false, false, 0, 0, "旧配置的静音状态不变，置顶默认关闭");
            settings.AlwaysOnTop = true;
            CheckState(true, false, 1, 0, "主窗口开启置顶后同步托盘菜单");
            CheckSaved(true, false);
            settings.AlwaysOnTop = true;
            tray.AlwaysOnTop = true;
            icon.ClickAlwaysOnTop(true);
            settings.Refresh();
            CheckState(true, false, 1, 0, "重复设置和刷新不重复通知");
            icon.Click(true);
            CheckState(true, true, 1, 1, "托盘开启通知时保留置顶");
            CheckSaved(true, true);
            icon.ClickAlwaysOnTop(false);
            CheckState(false, true, 2, 1, "托盘取消置顶后同步主窗口");
            CheckSaved(false, true);
            tray.AlwaysOnTop = true;
            CheckState(true, true, 3, 1, "服务属性同样更新主窗口和菜单");
            CheckSaved(true, true);

            var other = new UiSettings(path);
            other.AlwaysOnTop = false;
            other.SystemNotificationsEnabled = false;
            settings.Refresh();
            settings.Refresh();
            CheckState(false, false, 4, 2, "刷新另一个实例的两项修改");
            CheckSaved(false, false);
            settings.AlwaysOnTop = true;
            other.Refresh();
            Check(Matches(other, true, false), "另一个实例也能刷新主窗口修改");
            File.WriteAllText(path, "{");
            settings.Refresh();
            CheckState(true, false, 5, 2, "运行时读取到损坏配置不撤销现有设置");
            settings.AlwaysOnTop = false;
            CheckState(false, false, 6, 2, "主窗口关闭置顶时仍保留静音");
            CheckSaved(false, false);

            tray.Dispose();
            tray.Dispose();
            icon.ClickAlwaysOnTop(true);
            Check(icon.DisposeCalls == 1 && !settings.AlwaysOnTop && !mainTop && topEvents.Count == 6,
                "重复释放只移除一次托盘，释放后忽略菜单操作");
            icon.AlwaysOnTopChecked = false;
            settings.AlwaysOnTop = true;
            Check(mainTop && !icon.AlwaysOnTopChecked && topEvents.Count == 7, "释放后只更新主窗口");
            CheckSaved(true, false);

            // Both instances load before either saves. Neither calls Refresh between edits.
            var first = new UiSettings(path);
            var second = new UiSettings(path);
            first.SystemNotificationsEnabled = true;
            second.AlwaysOnTop = false;
            CheckSaved(false, true);
            first = new UiSettings(path);
            second = new UiSettings(path);
            first.AlwaysOnTop = true;
            second.SystemNotificationsEnabled = false;
            CheckSaved(true, false);

            if (OperatingSystem.IsWindows())
            {
                var locked = new UiSettings(path);
                var before = File.ReadAllBytes(path);
                // Permit in-place writes but deny replacement. No partial or in-place update may leak.
                using (File.Open(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
                    locked.AlwaysOnTop = false;
                Check(before.SequenceEqual(File.ReadAllBytes(path)), "目标被占用时原文件保持完整");
                CheckSaved(true, false);
                locked.Refresh();
                Check(Matches(locked, false, false), "替换失败后刷新仍保留内存中的置顶选择");
                var external = new UiSettings(path);
                external.SystemNotificationsEnabled = true;
                locked.Refresh();
                Check(Matches(locked, false, true), "置顶暂时无法保存时，仍接收其他实例的提醒设置");
                external.SystemNotificationsEnabled = false;
                locked.Refresh();
                Check(Matches(locked, false, false), "另一实例恢复静音时保留本地置顶选择");
                locked.AlwaysOnTop = true;
                locked.AlwaysOnTop = false;
                CheckSaved(false, false);
            }

            var unavailable = dir.CreateSubdirectory("unwritable.json");
            var memory = new UiSettings(unavailable.FullName);
            var memoryIcon = new NotificationTests.FakeIcon();
            using var memoryTray = new TrayService(memory, memoryIcon);
            memoryIcon.ClickAlwaysOnTop(true);
            memory.SystemNotificationsEnabled = false;
            memory.Refresh();
            Check(Matches(memory, true, false) && memoryTray.AlwaysOnTop && !memoryIcon.NotificationsChecked,
                "路径无法写入时仍能分别切换两项设置");
            Check(!unavailable.EnumerateFileSystemInfos().Any() && dir.EnumerateFileSystemInfos().Count() == 2,
                "写入失败后没有遗留临时文件");
            return checks;
        }
        finally
        {
            dir.Delete(recursive: true);
        }
    }
}
