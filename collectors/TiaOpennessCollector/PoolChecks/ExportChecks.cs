using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.Remoting;

namespace TiaOpennessCollector
{
    internal static partial class PoolChecks
    {
        private static void ExportChecks()
        {
            var folder = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), Guid.NewGuid().ToString("N")));
            try
            {
                string source = Directory.CreateDirectory(Path.Combine(folder.FullName, "project")).FullName;
                string root = Directory.CreateDirectory(Path.Combine(folder.FullName, "cache")).FullName;
                var project = new FileInfo(Path.Combine(source, "sample.ap27"));
                File.WriteAllText(project.FullName, "project");
                var process = new FakeProcess { Path = project, ProjectPath = project };
                var options = Options.Parse(new[] { "export", "--project", project.FullName, "--out-dir", root,
                    "--cpu", "--Line" });
                Check(options.Cpu == "--Line", "Lost leading dashes in CPU name.");
                var api = new AssemblyLoader(options.Release, root, false);
                string receipt = Path.Combine(root, "collector_receipt.json");
                string guard = Path.Combine(root, ".collector.lock");
                string healthy = Path.Combine(root, "db", "OK.xml");
                string restricted = Path.Combine(root, "db", "Restricted.xml");
                string state = "clean";
                bool skip = false;
                Exception fail = null;
                int exported = 0;

                using (var session = new TiaSessionClient(api, options))
                {
                    session.Connect(new[] { process }, false);
                    string Run()
                    {
                        Check(session.RefreshForReuse(), "Synthetic session went stale.");
                        var cpu = new Cpu { Name = "Line-A/CPU_A", PlcName = "CPU_A", DeviceName = "Line-A", Software = new object() };
                        cpu.Blocks.Add(new Block { Name = "Restricted", Collection = "db", Kind = "GlobalDB", Modified = "1",
                            Export = file =>
                            {
                                File.WriteAllText(file.FullName, "<partial>");
                                if (skip) throw new InvalidOperationException("Protected block");
                                File.WriteAllText(file.FullName, "<private />");
                            } });
                        cpu.Blocks.Add(new Block { Name = "OK", Collection = "db", Kind = "GlobalDB", Modified = "2",
                            Export = file =>
                            {
                                exported++;
                                if (fail != null) throw fail;
                                File.WriteAllText(file.FullName, "<db>" + state + "</db>");
                            } });
                        var response = IncrementalExporter.Run(session, cpu, options, Stopwatch.StartNew());
                        Check(File.ReadAllText(receipt) == response && !File.Exists(guard), "Receipt publication or lock cleanup failed.");
                        return response;
                    }

                    File.WriteAllText(guard, "interrupted");
                    var first = Run();
                    Check(first.Contains("\"cpu_name\":\"Line-A/CPU_A\"") && first.Contains("\"plc_name\":\"CPU_A\"")
                        && first.Contains("\"device_name\":\"Line-A\"") && first.Contains("\"exported_count\":2")
                        && File.Exists(restricted), "Missing CPU identity or stale cache lock.");
                    Check(Run().Contains("\"reused_count\":2") && exported == 1, "Warm export did not use both entries.");
                    File.AppendAllText(healthy, "damaged");
                    Check(Run().Contains("\"reused_count\":1") && File.ReadAllText(healthy) == "<db>clean</db>",
                        "Hash mismatch did not trigger a targeted repair.");
                    File.WriteAllText(receipt, "damaged index");
                    Expect("INVALID_CACHE_INDEX", () => Run());
                    string orphan = Path.Combine(root, "db", "obsolete.xml");
                    File.WriteAllText(orphan, "<old />");
                    options.ForceFull = true;
                    skip = true;
                    var partial = Run();
                    Check(partial.Contains("\"exported_count\":1") && partial.Contains("\"complete\":false") &&
                        partial.Contains("\"skipped_blocks\":[{") && partial.Contains("Protected block") &&
                        partial.Contains("\"db_inventory\":[\"OK\"]") && File.Exists(healthy) &&
                        !File.Exists(restricted) && !File.Exists(orphan) && Directory.GetFiles(root, "*.old", SearchOption.AllDirectories).Length == 2,
                        "Force refresh leaked stale or partially written XML, or lost an unindexed file.");

                    fail = new RemotingException("disconnected");
                    var interrupted = Expect("EXPORT_FAILED", () => Run());
                    Check(SessionPool<TiaSessionClient>.ConnectionLost(interrupted), "A disconnect became a skipped block.");
                    fail = new IOException("storage unavailable");
                    Expect("EXPORT_FAILED", () => Run());
                    Check(File.ReadAllText(receipt) == partial && File.ReadAllText(healthy) == "<db>clean</db>",
                        "An interrupted export replaced the previous cache.");
                    fail = null;
                    skip = false;
                    options.ForceFull = false;
                    process.IsModified = true;
                    state = "preview";
                    Expect("PROJECT_UNSAVED", () => Run());
                    options.AllowUnsaved = true;
                    var preview = Run();
                    Check(preview.Contains("\"preview_only\":true") && preview.Contains("\"saved_revision_stable\":true")
                        && preview.Contains("\"reused_count\":0") && File.ReadAllText(healthy) == "<db>preview</db>",
                        "Unsaved preview must report both a stable save clock and the dirty working tree.");
                    process.IsModified = false;
                    options.AllowUnsaved = false;
                    state = "saved";
                    Check(Run().Contains("\"reused_count\":0") && File.ReadAllText(healthy) == "<db>saved</db>",
                        "A saved capture reused preview data.");
                    process.IsModified = null;
                    Check(Run().Contains("\"is_modified\":null"), "Missing IsModified was not retained.");
                    using (var locked = new FileStream(guard, FileMode.OpenOrCreate, FileAccess.Write, FileShare.None))
                    {
                        try { Run(); throw new InvalidOperationException("Active collector lock ignored."); }
                        catch (IOException) { }
                    }
                }
            }
            finally { folder.Delete(true); }
        }
    }
}
