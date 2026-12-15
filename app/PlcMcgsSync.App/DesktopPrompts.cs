using System.Windows;

namespace PlcMcgsSync.App;

internal interface IDesktopPrompts
{
    bool Confirm(Window owner, string title, string message);
    void Notify(TrayService tray, string title, string message, bool warning);
}

internal sealed class DesktopPrompts : IDesktopPrompts
{
    public bool Confirm(Window owner, string title, string message) =>
        MessageBox.Show(owner, message, title, MessageBoxButton.YesNo, MessageBoxImage.Warning,
            MessageBoxResult.No) == MessageBoxResult.Yes;

    public void Notify(TrayService tray, string title, string message, bool warning) =>
        tray.Notify(title, message, warning);
}
