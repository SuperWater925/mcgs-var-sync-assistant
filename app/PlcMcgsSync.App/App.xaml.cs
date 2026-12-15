using System;
using System.Windows;

namespace PlcMcgsSync.App;

public partial class App : Application
{
    protected override async void OnStartup(StartupEventArgs e)
    {
        base.OnStartup(e);
        if (MainWindow != null) return;
        StartupOptions options;
        try { options = StartupOptions.Parse(e.Args); }
        catch (ArgumentException ex)
        {
            Console.Error.WriteLine(ex.Message);
            Shutdown(2);
            return;
        }
        var window = new MainWindow(options, new DesktopPrompts());
        MainWindow = window;
        if (!options.Minimized) window.Show();
        await window.StartSessionAsync();
    }
}
