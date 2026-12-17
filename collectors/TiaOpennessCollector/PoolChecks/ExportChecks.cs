// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.Remoting;
using Microsoft.CSharp.RuntimeBinder;
using Siemens.Engineering;
using Row = System.Collections.Generic.Dictionary<string, object>;

namespace TiaOpennessCollector
{
    internal static partial class PoolChecks
    {
        private const string ExportReceipt = "collector_receipt.json";

        // A concurrent Windows reader may briefly hold a finished preview XML.
        // Retry only fixture cleanup on sharing/lock violations, never the export.
        private static void DeleteExportFixture(DirectoryInfo folder)
        {
            for (int attempt = 0; ; attempt++)
            {
                try { folder.Delete(true); return; }
                catch (IOException ex) when (attempt < 5 && (ex.HResult & 0xffff) is 32 or 33)
                {
                    System.Threading.Thread.Sleep(20 << attempt);
                }
            }
        }

        // Exercise an absent IsModified member separately from a getter returning null.
        internal sealed class LegacyExportProcess : IDisposable
        {
            private readonly FakeProcess source;
            internal LegacyExportProcess(FakeProcess source) { this.source = source; }
            public FileInfo ProjectPath => source.ProjectPath;
            public int Id => source.Id;
            public string Mode => source.Mode;
            public object[] Projects => new object[] { new { source.Path, source.LastModified } };
            public object Attach() => this;
            public void Dispose() { }
        }

        // Compare all files, including the previous receipt, sidecars and earlier previews.
        // A successful isolated capture may add files only below its own new raw_root.
        private static Dictionary<string, byte[]> ExportFiles(string root, string exclude = null)
        {
            string prefix = exclude == null ? null : Path.GetFullPath(exclude).TrimEnd('\\', '/') + Path.DirectorySeparatorChar;
            return Directory.GetFiles(root, "*", SearchOption.AllDirectories)
                .Where(path => prefix == null || !path.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                .ToDictionary(path => path, File.ReadAllBytes, StringComparer.OrdinalIgnoreCase);
        }

        private static void CheckExportFiles(string root, Dictionary<string, byte[]> before, string exclude = null)
        {
            var after = ExportFiles(root, exclude);
            Check(after.Count == before.Count && before.All(pair =>
                after.TryGetValue(pair.Key, out var bytes) && pair.Value.SequenceEqual(bytes)),
                "Changed a previous snapshot or left files outside the new capture.");
        }

        private static string CheckExportReceipt(string response, bool? modified, string state,
            string skippedReason, int exported, int expectedReuse, int removed)
        {
            var result = Json.Codec.Deserialize<Row>(response);
            string raw = (string)result["raw_root"];
            Check(File.ReadAllText(Path.Combine(raw, ExportReceipt)) == response &&
                File.Exists(Path.Combine(raw, "tag_attributes.json")) &&
                File.Exists(Path.Combine(raw, "technology", "typed_inventory.json")),
                "raw_root does not contain the returned receipt and its sidecars.");
            Check((string)result["access_mode"] == "attach" && (string)result["cpu_name"] == "Line-A/CPU_A" &&
                (string)result["plc_name"] == "CPU_A" && (string)result["device_name"] == "Line-A" &&
                (string)result["qualified_name"] == "Line-A/CPU_A", "Missing attached CPU identity.");
            foreach (string key in new[] { "project", "project_before", "project_after" })
                Check(Equals(((Row)result[key])["is_modified"], modified), key + " lost the nullable modification flag.");

            var capture = (Row)result["capture"];
            var skipped = (IList)result["skipped_blocks"];
            var reasons = (IList)capture["incomplete_reasons"];
            bool complete = skippedReason == null;
            Check((bool)capture["saved_revision_stable"] && (bool)capture["save_state_known"] == modified.HasValue &&
                (bool)capture["preview_only"] == (modified != false), "Inconsistent attach save-state contract.");
            Check((bool)capture["complete"] == complete && ((IList)capture["catalog_errors"]).Count == 0 &&
                reasons.Cast<object>().All(r => r is string text && !string.IsNullOrWhiteSpace(text)) &&
                (complete ? reasons.Count == 0 : reasons.Count > 0), "Incorrect completeness or failure reasons.");
            Check(complete ? skipped.Count == 0 : skipped.Count == 1 && (string)((Row)skipped[0])["name"] == "Restricted" &&
                (string)((Row)skipped[0])["reason"] == skippedReason, "Unexpected skipped block or reason.");

            string[] names = complete ? new[] { "OK", "Restricted" } : new[] { "OK" };
            int reused = (int)result["reused_count"];
            Check((int)result["exported_count"] == exported && reused + exported == names.Length &&
                reused == expectedReuse && (int)result["removed_count"] == removed,
                "Unexpected export, reuse or removal counts.");
            var index = (Row)result["cache_index"];
            var db = Path.Combine(raw, "db");
            Check(((IList)capture["db_inventory"]).Cast<string>().OrderBy(n => n).SequenceEqual(names) &&
                index.Count == names.Length && names.All(name => index.ContainsKey("db/" + name + ".xml")) &&
                Directory.GetFiles(db, "*.xml").Length == names.Length, "Inventory, index and files disagree.");
            Check(File.ReadAllText(Path.Combine(db, "OK.xml")) == "<db>" + state + "</db>" &&
                (!complete || File.ReadAllText(Path.Combine(db, "Restricted.xml")) == "<private />"),
                "Missing, stale or partially written block in raw_root.");
            return raw;
        }

        // Run the real cache and OutputBatch paths with synthetic project snapshots.
        // Keep the timestamp fixed so an accidental cache hit would return stale XML.
        private static void SaveStateChecks(Action<string> emit = null)
        {
            var folder = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), Guid.NewGuid().ToString("N")));
            try
            {
                foreach (var mode in new[] { "attach", "headless" })
                {
                    string root = folder.CreateSubdirectory(mode).FullName;
                    var options = new Options { OutDir = root, AllowUnsaved = true };
                    string active = Path.Combine("db", "State.xml");
                    string prior = Path.Combine("db", "Prior.xml");
                    string Export(bool? modified, string label, bool gap = false, bool skip = false)
                    {
                        var state = new ProjectInfo { path = Path.Combine(folder.FullName, "source.ap20"), is_modified = modified };
                        var cpu = new Cpu { Name = "CPU" };
                        cpu.Blocks.Add(new Block { Name = "State", Collection = "db", Kind = "GlobalDB", Modified = "1",
                            Export = file => File.WriteAllText(file.FullName, "<db>" + label + "</db>") });
                        if (modified == false && !gap)
                            cpu.Blocks.Add(new Block { Name = "Prior", Collection = "db", Kind = "GlobalDB", Modified = "1",
                                Export = file =>
                                {
                                    if (skip) throw new EngineeringTargetInvocationException("Protected block");
                                    File.WriteAllText(file.FullName, "<prior />");
                                } });
                        if (gap) cpu.CatalogError("db", "Group", "CATALOG_READ_FAILED", "Unavailable");
                        var receipt = new Receipt { access_mode = mode, project = state, project_before = state,
                            cpu_name = cpu.Name, plc_name = cpu.Name, qualified_name = cpu.QualifiedName, raw_root = root };
                        var before = ExportFiles(root);
                        var watch = Stopwatch.StartNew();
                        string json = IncrementalExporter.Collect(cpu, options, receipt, watch,
                            () => new { label }, () => new[] { label }, () => state);
                        var result = Json.Codec.Deserialize<Row>(json);
                        var capture = (Row)result["capture"];
                        string raw = (string)result["raw_root"];
                        string id = mode + "-" + label;
                        Check((bool)capture["save_state_known"] == modified.HasValue &&
                            (bool)capture["preview_only"] == (modified != false) && (bool)capture["complete"] == !(gap || skip) &&
                            ((IList)result["skipped_blocks"]).Count == (skip ? 1 : 0),
                            id + " returned inconsistent save state: " + Json.Codec.Serialize(capture));
                        Check((int)result["reused_count"] == 0 && (int)result["removed_count"] == 0 &&
                            File.ReadAllText(Path.Combine(raw, active)) == "<db>" + label + "</db>",
                            id + " reused or removed a saved block.");
                        Check(File.ReadAllText(Path.Combine(raw, ExportReceipt)) == json &&
                            File.Exists(Path.Combine(raw, "tag_attributes.json")) &&
                            File.Exists(Path.Combine(raw, "technology", "typed_inventory.json")),
                            id + " did not publish a coherent snapshot.");
                        if (modified == false && !gap && !skip)
                            Check(raw == root && File.Exists(Path.Combine(root, prior)), id + " failed to seed the baseline.");
                        else
                        {
                            Check(Path.GetDirectoryName(raw) == root && System.Text.RegularExpressions.Regex.IsMatch(
                                Path.GetFileName(raw), @"^\.preview-[0-9a-f]{32}\z") && !File.Exists(Path.Combine(raw, prior)),
                                id + " did not use an isolated preview directory.");
                            CheckExportFiles(root, before, raw);
                        }
                        return Daemon.CaptureResponse(json, "export", id, false, 0, watch.ElapsedMilliseconds);
                    }

                    foreach (bool? modified in new bool?[] { false, true, null })
                    {
                        string line = Export(modified, modified == false ? "saved" : modified == true ? "dirty" : "unknown");
                        emit?.Invoke(line);
                    }
                    options.ForceFull = true;
                    Export(null, "forced-unknown");
                    Export(false, "incomplete", gap: true);
                    Export(false, "skipped", skip: true);
                }
            }
            finally { DeleteExportFixture(folder); }
        }

        private static void ExportChecks()
        {
            SaveStateChecks();
            // The save-state and catalog completeness axes are independent.
            foreach (var mode in new[] { "attach", "headless" })
            foreach (bool? modified in new bool?[] { true, false, null })
            {
                var state = new ProjectInfo { is_modified = modified };
                var receipt = new Receipt { access_mode = mode, project = state, project_before = state, project_after = state };
                var cpu = new Cpu();
                var capture = new CaptureInfo(receipt, cpu);
                Check(capture.complete && capture.save_state_known == modified.HasValue &&
                    capture.preview_only == (modified != false),
                    "Save-state matrix mismatch.");
                cpu.IncompleteReasons.Add("Unresolved inventory");
                Check(!new CaptureInfo(receipt, cpu).complete, "Reason alone must prevent a complete receipt.");
                cpu.IncompleteReasons.Clear();
                cpu.CatalogErrors.Add(new { scope = "db", path = "DB", code = "CATALOG_READ_FAILED", reason = "Unavailable" });
                Check(!new CaptureInfo(receipt, cpu).complete, "Catalog error alone must prevent a complete receipt.");
            }

            var folder = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), Guid.NewGuid().ToString("N")));
            try
            {
                string source = Directory.CreateDirectory(Path.Combine(folder.FullName, "project")).FullName;
                string root = Directory.CreateDirectory(Path.Combine(folder.FullName, "cache")).FullName;
                var project = new FileInfo(Path.Combine(source, "sample.ap27"));
                File.WriteAllText(project.FullName, "project");
                var process = new FakeProcess { Path = project, ProjectPath = project };
                object attachment = process;
                var options = Options.Parse(new[] { "export", "--project", project.FullName, "--out-dir", root,
                    "--cpu", "--Line" });
                Check(options.Cpu == "--Line", "Lost leading dashes in CPU name.");
                var api = new AssemblyLoader(options.Release, root, false);
                string receipt = Path.Combine(root, ExportReceipt);
                string guard = Path.Combine(root, ".collector.lock");
                string healthy = Path.Combine(root, "db", "OK.xml");
                string state = "clean";
                string restrictedRevision = "1";
                Exception failure = null;
                bool invalidXml = false;
                bool changeState = false;
                bool reusedSession = false;
                int exported = 0;

                using (var pool = new SessionPool<TiaSessionClient>())
                {
                    TiaSessionClient Connect()
                    {
                        var session = new TiaSessionClient(api, options);
                        session.Connect(new[] { attachment }, true);
                        return session;
                    }

                    string Capture(TiaSessionClient session, bool reused)
                    {
                        reusedSession = reused;
                        exported = 0;
                        var empty = Array.Empty<object>();
                        var software = new {
                            Name = "CPU_A", Units = empty,
                            BlockGroup = new { Blocks = empty, Groups = empty },
                            TagTableGroup = new { TagTables = empty, Groups = empty },
                            TypeGroup = new { Types = empty, Groups = empty },
                            TechnologicalObjectGroup = new { TechnologicalObjects = empty, Groups = empty }
                        };
                        var cpu = new Cpu { Name = "Line-A/CPU_A", PlcName = software.Name, DeviceName = "Line-A", Software = software };
                        cpu.Blocks.Add(new Block { Name = "OK", Collection = "db", Kind = "GlobalDB", Modified = "2",
                            Export = file =>
                            {
                                File.WriteAllText(file.FullName, "<db>" + state + "</db>");
                                exported++;
                            } });
                        // Fail late, with both a healthy staged file and an unfinished one.
                        cpu.Blocks.Add(new Block { Name = "Restricted", Collection = "db", Kind = "GlobalDB", Modified = restrictedRevision,
                            Export = file =>
                            {
                                File.WriteAllText(file.FullName, "<partial>");
                                if (failure != null) throw failure;
                                if (invalidXml) return;
                                if (changeState) process.IsModified = null;
                                File.WriteAllText(file.FullName, "<private />");
                                exported++;
                            } });
                        return IncrementalExporter.Run(session, cpu, options, Stopwatch.StartNew());
                    }

                    string Run() => pool.Run(options.Release.Key, options.Project, Connect, Capture);

                    string Verify(int reuse, bool warm = true, string skip = null, int removed = 0)
                    {
                        bool isolated = process.IsModified != false || skip != null;
                        var before = isolated ? ExportFiles(options.OutDir) : null;
                        failure = skip == null ? null : new EngineeringTargetInvocationException(skip);
                        string response = Run();
                        Check(warm == reusedSession && !File.Exists(Path.Combine(options.OutDir, ".collector.lock")),
                            "Unexpected attachment reuse or leaked cache lock.");
                        string raw = CheckExportReceipt(response, process.IsModified, state, skip, exported, reuse, removed);
                        if (isolated)
                        {
                            Isolation.RequireChild(options.OutDir, raw);
                            CheckExportFiles(options.OutDir, before, raw);
                        }
                        else Check(Isolation.SamePath(raw, options.OutDir), "Saved complete export missed the main cache.");
                        return raw;
                    }

                    CollectorException Reject(string code, Exception error = null)
                    {
                        var before = ExportFiles(options.OutDir);
                        failure = error;
                        var rejected = Expect(code, () => Run());
                        CheckExportFiles(options.OutDir, before);
                        return rejected;
                    }

                    // Cold cache, then the same attachment. Neither dirty nor unknown can seed reuse.
                    foreach (bool? modified in new bool?[] { true, null })
                    {
                        process.IsModified = modified;
                        if (!modified.HasValue) attachment = new LegacyExportProcess(process);
                        options.AllowUnsaved = modified == true;
                        state = modified == true ? "dirty" : "unknown";
                        options.OutDir = Directory.CreateDirectory(Path.Combine(folder.FullName, state)).FullName;
                        Verify(0, warm: false);
                        state += "-again";
                        Verify(0);
                        pool.Disconnect();
                    }

                    attachment = process;
                    options.OutDir = root;
                    options.AllowUnsaved = false;
                    process.IsModified = false;
                    state = "clean";
                    File.WriteAllText(guard, "interrupted");
                    Verify(0, warm: false);
                    Verify(2);
                    File.AppendAllText(healthy, "damaged");
                    Verify(1);

                    // A warm disk cache must be safe across reconnects and save-state transitions.
                    process.IsModified = true;
                    Reject("PROJECT_UNSAVED");
                    foreach (bool? modified in new bool?[] { true, null })
                    {
                        pool.Disconnect();
                        process.IsModified = modified;
                        options.AllowUnsaved = modified == true;
                        state = "preview";
                        string preview = Verify(0, warm: false);
                        state = "next";
                        Verify(0);
                        Verify(0, skip: "Protected block");
                        process.IsModified = false;
                        options.AllowUnsaved = false;
                        // Restricted.xml has the same digest in both roots. A preview index still cannot seed reuse.
                        options.CacheIndex = Path.Combine(preview, ExportReceipt);
                        state = "saved";
                        Verify(0);
                        options.CacheIndex = null;
                        Verify(2);
                    }

                    pool.Disconnect();
                    Verify(2, warm: false);
                    // A late skip must copy the already reused OK.xml into the isolated result.
                    restrictedRevision = "changed";
                    string partialRoot = Verify(1, skip: "Inconsistent block");
                    options.CacheIndex = Path.Combine(partialRoot, ExportReceipt);
                    Verify(0);
                    options.CacheIndex = null;
                    options.ForceFull = true;
                    state = "different";
                    Verify(0, skip: "Protected block");
                    foreach (Exception error in new Exception[] {
                        new InvalidOperationException("Protected block"), new InvalidOperationException("Inconsistent block"),
                        new EngineeringTargetInvocationException("Protected block in unexpected path"),
                        new EngineeringTargetInvocationException("Protected block", new IOException("disk error")),
                        new EngineeringTargetInvocationException("Unknown export failure"),
                        new MissingMethodException("Export"), new RuntimeBinderException("Cannot bind Export"),
                        new IOException("Storage unavailable"), new FileNotFoundException("Missing output") })
                        Reject("EXPORT_FAILED", error);
                    Reject("TIA_ACCESS_DENIED", new UnauthorizedAccessException());
                    Reject("TIA_ACCESS_DENIED", new EngineeringTargetInvocationException("Access denied"));
                    Reject("TIA_ACCESS_DENIED", new EngineeringTargetInvocationException("Protected block", new UnauthorizedAccessException()));
                    Reject("TIA_ACCESS_DENIED", new System.Reflection.TargetInvocationException(new System.ComponentModel.Win32Exception(5)));
                    invalidXml = true;
                    Reject("EXPORT_FAILED");
                    invalidXml = false;
                    changeState = true;
                    Reject("PROJECT_CHANGED");
                    changeState = false;
                    process.IsModified = false;

                    // Lock the final publish target for reading. Earlier file moves
                    // must be undone when Windows refuses to replace the receipt.
                    var original = ExportFiles(root);
                    bool lockedReceipt = false;
                    using (File.Open(receipt, FileMode.Open, FileAccess.Read, FileShare.Read))
                    {
                        try { Run(); }
                        catch (IOException) { lockedReceipt = true; }
                    }
                    Check(lockedReceipt && exported == 2, "Did not exercise a late publication failure.");
                    CheckExportFiles(root, original);
                    var interrupted = Reject("EXPORT_FAILED", new RemotingException("disconnected"));
                    Check(SessionPool<TiaSessionClient>.ConnectionLost(interrupted), "A disconnect became a skipped block.");

                    // Only a complete force-full retry can replace a broken index and recover unowned XML.
                    options.ForceFull = false;
                    File.WriteAllText(receipt, "damaged index");
                    Reject("INVALID_CACHE_INDEX");
                    string orphan = Path.Combine(root, "db", "obsolete.xml");
                    File.WriteAllText(orphan, "<old />");
                    options.ForceFull = true;
                    Verify(0, skip: "Protected block");
                    Verify(0, removed: 1);
                    Check(!File.Exists(orphan) &&
                        File.ReadAllText(Directory.GetFiles(root, "obsolete.xml.old", SearchOption.AllDirectories).Single()) == "<old />",
                        "Force refresh lost or leaked an unindexed file.");
                    options.ForceFull = false;
                    Verify(2);
                    using (var locked = new FileStream(guard, FileMode.OpenOrCreate, FileAccess.Write, FileShare.None))
                    {
                        try { Run(); throw new InvalidOperationException("Active collector lock ignored."); }
                        catch (IOException) { }
                    }
                }
            }
            finally { DeleteExportFixture(folder); }
        }
    }
}

// Test-only stand-in. The production collector has no vendor assembly reference.
namespace Siemens.Engineering
{
    internal sealed class EngineeringTargetInvocationException : Exception
    {
        internal EngineeringTargetInvocationException(string message, Exception inner = null) : base(message, inner) { }
    }
}
