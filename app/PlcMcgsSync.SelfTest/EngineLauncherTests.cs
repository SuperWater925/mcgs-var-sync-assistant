using System;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class EngineLauncherTests
{
    public static int Run()
    {
        int checks = 0;
        void Check(bool value, string step)
        {
            if (!value) throw new InvalidOperationException($"本地服务启动检查失败 · {step}");
            checks++;
        }

        // All candidates are empty files. Never run Python or inspect the actual PATH.
        static string Stub(string directory)
        {
            Directory.CreateDirectory(directory);
            string file = Path.Combine(directory, "python.exe");
            File.WriteAllBytes(file, []);
            return file;
        }

        string temp = Path.Combine(Path.GetTempPath(), $"PlcMcgsSync-Launcher-{Guid.NewGuid():N}");
        Directory.CreateDirectory(temp);
        try
        {
            string root = Directory.CreateDirectory(Path.Combine(temp, "绿色 版")).FullName;
            string alias = Path.Combine(temp, "MiCrOsOfT", "WindowsApps");
            Stub(alias);
            string system = Path.Combine(temp, "Python 3.11");
            string python = Stub(system);
            string path = $"{Path.Combine(temp, "missing")};\"{alias}\\\";\"{system}\"";

            void CheckMissing(string search)
            {
                try
                {
                    EngineLauncher.ResolvePython(root, search);
                    throw new Exception("没有可用的 Python 时仍返回了路径");
                }
                catch (InvalidOperationException ex)
                {
                    Check(ex.Message.Contains(@"runtime\python\python.exe") && ex.Message.Contains("Python 3.11"),
                        "说明重新解压和安装 Python 两种办法");
                }
            }

            CheckMissing("");
            CheckMissing(Path.Combine(temp, "Microsoft", "WindowsApps"));
            CheckMissing(alias);
            CheckMissing($"\"{alias}\\\"");
            Check(EngineLauncher.ResolvePython(root, path) == python, "跳过商店别名并识别带空格的路径");
            Check(EngineLauncher.CreateStartInfo(root, 20438, path).FileName == python, "使用系统 Python 完整路径");

            string py = Path.Combine(root, "py.exe");
            File.WriteAllBytes(py, []);
            var launch = StartupOptions.Parse(["--host", "::1", "--port=20731", "--db", Path.Combine(root, "my db"),
                "--engine-root", root], key => key == "PLCMCGSSYNC_PYTHON" ? "py.exe" : null);
            var explicitStart = EngineLauncher.CreateStartInfo(root, launch, root);
            Check(launch.Endpoint.IsLoopback && launch.EngineRoot == root && explicitStart.FileName == py &&
                explicitStart.ArgumentList.First() == "-3" &&
                explicitStart.ArgumentList.TakeLast(4).SequenceEqual(["--host", "::1", "--db", launch.Db!]), "启动参数与环境");
            string versioned = Path.Combine(system, "python3.12.exe");
            File.WriteAllBytes(versioned, []);
            Check(EngineLauncher.ResolvePython(root, path, "python3.12") == versioned, "带版本号的 Python 命令");
            string package = Directory.CreateDirectory(Path.Combine(root, "engine")).FullName;
            File.WriteAllText(Path.Combine(package, "server.py"), "");
            string settings = Path.Combine(root, "自定义 配置.json");
            var scoped = StartupOptions.Parse(["--url=https://example.org/tools/v1", "--engine-root", $"\"{package}\"",
                "--settings", settings, "--db", $"\"{launch.Db}\""], key => key switch
                {
                    "PLCMCGSSYNC_PORT" => "stale", "PLCMCGSSYNC_PYTHON" => " ",
                    "PLC_MCGS_SYNC_PYTHON" => "python3.12", _ => null
                });
            Check(scoped.Endpoint.AbsolutePath == "/tools/v1/" && scoped.Port == 443 &&
                scoped.FindEngineRoot() == root && scoped.Python == "python3.12" && scoped.Db == launch.Db &&
                UiSettings.SettingsPath(scoped, root) == settings, "显式地址、带引号目录、配置和环境变量回退");
            string venv = Stub(Path.Combine(root, ".venv", "Scripts"));
            Check(EngineLauncher.ResolvePython(root, "") == venv, "虚拟环境启动");
            Check(PlatformOptions.PathHint(PlatformOptions.Ifa, Directory.CreateDirectory(Path.Combine(root, "Line.2")).FullName)
                == PlatformOptions.Hint(PlatformOptions.Ifa), "带点目录");
            string bundled = Stub(Path.Combine(root, "runtime", "python"));
            Check(UiSettings.SettingsPath(launch, root) == Path.Combine(root, "engine", "state", "ui-settings.json"), "便携配置");
            Check(EngineLauncher.ResolvePython(root, path) == bundled, "优先使用绿色包内置 Python");
            Check(EngineLauncher.ResolvePython(root, "") == bundled, "无系统 Python 也可使用绿色包");
            var start = EngineLauncher.CreateStartInfo(root, 20438, path);
            Check(start.FileName == bundled && start.WorkingDirectory == root, "内置 Python 和服务目录");
            Check(!start.UseShellExecute && start.CreateNoWindow, "后台启动");
            Check(start.RedirectStandardError, "收集启动错误");
            Check(start.ArgumentList.SequenceEqual(new[] { "-B", "-X", "utf8", "-m", "engine.cli", "serve", "--port", "20438" }),
                "服务参数和自定义端口");
        }
        finally
        {
            Directory.Delete(temp, recursive: true);
        }

        var refused = new SocketException((int)SocketError.ConnectionRefused);
        Check(EngineLauncher.IsConnectionRefused(refused), "直接拒绝连接");
        Check(EngineLauncher.IsConnectionRefused(new HttpRequestException("连接失败", new IOException("连接中断", refused))),
            "多层异常中的拒绝连接");
        Check(!EngineLauncher.IsConnectionRefused(new HttpRequestException("服务错误", null, HttpStatusCode.InternalServerError)),
            "服务已响应但返回错误");
        Check(!EngineLauncher.IsConnectionRefused(new OperationCanceledException("超时", new TimeoutException())),
            "请求超时");
        Check(!EngineLauncher.IsConnectionRefused(new HttpRequestException("连接失败", new SocketException((int)SocketError.TimedOut))),
            "网络连接超时");
        Check(!EngineLauncher.IsConnectionRefused(new HttpRequestException("ConnectionRefused")), "不根据错误文字启动");
        return checks;
    }
}
