using System;
using System.Collections.Generic;
using System.Linq;
using System.IO;
using System.Reflection;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Runtime.Remoting;

namespace TiaOpennessCollector
{
    // These project keys and process identifiers are synthetic. No project is opened.
    internal static class PoolChecks
    {
        private const string First = @"X:\PoolChecksOnly\LineA\Furnace.ap21";
        private const string FirstLower = @"x:\poolchecksonly\linea\furnace.ap21";
        private const string Second = @"X:\PoolChecksOnly\LineB\Furnace.ap21";

        private sealed class FakeSession : IPooledSession
        {
            public int ProcessId { get; }
            public bool IsAttached { get; }
            public bool IsAlive { get; set; } = true;
            internal bool RefreshOk = true;
            internal Exception RefreshError;
            internal int Refreshes;
            internal int Disposals;
            internal readonly List<bool> Captures = new List<bool>();

            internal FakeSession(int id, bool attached)
            {
                ProcessId = id;
                IsAttached = attached;
            }

            public bool RefreshForReuse()
            {
                Refreshes++;
                if (RefreshError != null) throw RefreshError;
                return RefreshOk;
            }

            public void Dispose() => Disposals++;

            internal bool Saw(params bool[] expected) => Captures.SequenceEqual(expected);
        }

        private sealed class Fixture : IDisposable
        {
            internal readonly SessionPool<FakeSession> Pool = new SessionPool<FakeSession>();
            internal readonly List<FakeSession> Sessions = new List<FakeSession>();
            internal int Captures;

            internal string Run(string versionKey = "21", string project = First, bool attached = true,
                Func<string> capture = null)
            {
                return Pool.Run(versionKey, project, () =>
                {
                    var session = new FakeSession(80001 + Sessions.Count, attached);
                    Sessions.Add(session);
                    return session;
                }, (session, reused) =>
                {
                    Check(session.Disposals == 0, "Capture used a disposed session.");
                    session.Captures.Add(reused);
                    Captures++;
                    return capture == null ? "capture-" + Captures : capture();
                });
            }

            public void Dispose() => Pool.Dispose();
        }

        private static void Check(bool condition, string failure)
        {
            if (!condition) throw new InvalidOperationException(failure);
        }

        private static void FreshInventory()
        {
            using (var f = new Fixture())
            {
                int revision = 1;
                int exportedRevision = 0;
                string Capture()
                {
                    var cpu = new Cpu { Name = "CPU_A", Software = new object() };
                    int version = revision;
                    cpu.Blocks.Add(new Block
                    {
                        Name = "DB_Temperature", Kind = "GlobalDB", Collection = "db", Number = 41,
                        Modified = "version-" + version, Export = _ => exportedRevision = version
                    });
                    cpu.Blocks.Single().Export(null);
                    return Json.Codec.Serialize(cpu.Describe());
                }
                string initial = f.Run(capture: Capture);
                revision++;
                string latest = f.Run(capture: Capture);
                Check(f.Sessions.Single().Saw(false, true) && initial.Contains("version-1") &&
                      latest.Contains("version-2") && !latest.Contains("version-1") && exportedRevision == 2,
                    "A new capture must not reuse the previous inventory or export delegates.");
            }
        }

        private static void KeysAndDisconnect()
        {
            using (var f = new Fixture())
            {
                Check(f.Run() == "capture-1" && f.Run(project: FirstLower) == "capture-2",
                    "A warm request must execute its own capture.");
                Check(f.Sessions.Count == 1 && f.Sessions[0].Saw(false, true) && f.Sessions[0].Refreshes > 0,
                    "Case changes should reuse and refresh the original session.");

                f.Run("20", First);
                f.Run("21", Second);
                f.Run("21", First);
                f.Run("20", FirstLower);
                f.Run("21", Second);
                Check(f.Pool.Count == 3 && f.Sessions.Count == 3 && f.Captures == 7 &&
                      f.Sessions[0].Saw(false, true, true) && f.Sessions[1].Saw(false, true) &&
                      f.Sessions[2].Saw(false, true), "Major versions and full project paths must isolate sessions.");

                Check(f.Pool.Disconnect(FirstLower) == 2 && f.Pool.Count == 1 &&
                      f.Sessions[0].Disposals == 1 && f.Sessions[1].Disposals == 1 && f.Sessions[2].Disposals == 0,
                    "Targeted disconnect must release only matching projects across versions.");
                Check(f.Pool.Disconnect(First) == 0, "Disconnecting an absent project must be a no-op.");
                f.Run("21", Second);
                Check(f.Sessions[2].Saw(false, true, true), "The remaining session must still be reusable.");
                f.Run();
                Check(f.Pool.Disconnect() == 2 && f.Pool.Count == 0 && f.Pool.Disconnect() == 0 &&
                      f.Sessions.All(s => s.Disposals == 1), "Disconnect-all must dispose every cached session exactly once.");
            }
        }

        private static void SnapshotAndPing()
        {
            using (var f = new Fixture())
            {
                f.Run();
                var first = f.Sessions.Single();
                var read = f.Pool.TrySnapshot("21", FirstLower, first.ProcessId,
                    s => new ProjectInfo { path = First, process_id = s.ProcessId, is_modified = true });
                Check(read != null && read.is_modified && read.process_id == first.ProcessId && first.Refreshes == 1,
                    "A matching list request must refresh the attached project.");
                Check(f.Pool.TrySnapshot("21", First, first.ProcessId + 1, s => read) == null,
                    "Never serve another process from the cached session.");
                string ping = Json.Codec.Serialize(f.Pool.AttachedSessions(s => First));
                Check(ping.Contains("80001") && ping.Contains("Furnace.ap21") && ping.Contains("tia_major_version"),
                    "Ping must report the active attachment.");
                first.IsAlive = false;
                Check(f.Pool.AttachedSessions(s => First).Length == 0 && first.Disposals == 1,
                    "Ping must evict a terminated process without retaining its handle.");
            }
        }

        private static void RefreshException()
        {
            using (var f = new Fixture())
            {
                f.Run();
                f.Sessions.Single().RefreshError = new RemotingException("project unavailable");
                f.Run();
                Check(f.Sessions.Count == 2 && f.Sessions[0].Disposals == 1 && f.Sessions[1].Saw(false),
                    "A failed project.Path read must be replaced, not reused.");
            }
        }

        private static void OpaqueExportFailure()
        {
            using (var f = new Fixture())
            {
                f.Run();
                var initial = f.Sessions.Single();
                int attempts = 0;
                var result = f.Run(capture: () =>
                {
                    if (++attempts > 1) return "fresh";
                    initial.IsAlive = false;
                    throw new CollectorException("EXPORT_FAILED", "portal no longer available");
                });
                Check(result == "fresh" && initial.Disposals == 1 && f.Sessions.Count == 2 && attempts == 2,
                    "An opaque export failure from a dead process must trigger one reconnect.");
            }
        }

        private static void InvalidSession(bool deadPid)
        {
            using (var f = new Fixture())
            {
                f.Run();
                var stale = f.Sessions.Single();
                var refreshes = stale.Refreshes;
                if (deadPid) stale.IsAlive = false;
                else stale.RefreshOk = false;
                f.Run();
                Check(deadPid || stale.Refreshes > refreshes, "RefreshForReuse was not attempted.");
                Check(stale.Saw(false) && stale.Disposals == 1 && f.Pool.Count == 1 &&
                      f.Sessions.Count == 2 && f.Sessions[1].Saw(false),
                    deadPid ? "Dead PID reached capture." : "Failed refresh reached capture.");
                f.Run();
                Check(f.Sessions[1].Saw(false, true), "The replacement must become the new cached session.");
            }
        }

        private static void BusinessFailure(string code)
        {
            using (var f = new Fixture())
            {
                f.Run();
                Exception cause = code == "EXPORT_FAILED" ? new InvalidOperationException("ordinary export failure") : null;
                try
                {
                    f.Run(capture: () => throw new CollectorException(code, "business failure", cause));
                    throw new InvalidOperationException(code + " was swallowed.");
                }
                catch (CollectorException error) when (error.Code == code) { }

                Check(f.Captures == 2 && f.Pool.Count == 1 && f.Sessions.Count == 1 && f.Sessions[0].Disposals == 0,
                    code + " must not retry or evict the live connection.");
                Check(f.Run() == "capture-3" && f.Sessions[0].Saw(false, true, true),
                    code + " must preserve the warm connection for the next capture.");
            }
        }

        private static void Disconnected(Func<Exception> failure, bool persistent)
        {
            using (var f = new Fixture())
            {
                f.Run();
                int attempts = 0;
                bool reported = false;
                string result = null;
                try
                {
                    result = f.Run(capture: () =>
                    {
                        Check(++attempts <= 2, "A disconnection must not cause a second retry.");
                        if (attempts == 1 || persistent) throw failure();
                        return "reconnected";
                    });
                }
                catch (Exception error) when (error is RemotingException || error is COMException || error is CollectorException)
                {
                    reported = true;
                }
                Check(attempts == 2 && f.Sessions.Count == 2 && f.Sessions[0].Saw(false, true) &&
                      f.Sessions[0].Disposals == 1 && f.Sessions[1].Saw(false),
                    "The failed warm session must be discarded and capture retried exactly once on a fresh connection.");
                if (persistent)
                {
                    Check(reported && f.Pool.Count == 0 && f.Sessions[1].Disposals == 1,
                        "The second failure must surface and leave no cached connection.");
                    f.Run();
                    Check(f.Sessions.Count == 3 && f.Sessions[2].Saw(false), "Next request must reconnect from scratch.");
                }
                else
                {
                    Check(!reported && result == "reconnected" && f.Pool.Count == 1 && f.Sessions[1].Disposals == 0,
                        "Successful recovery must return the retry result and retain the replacement.");
                    f.Run();
                    Check(f.Sessions[1].Saw(false, true), "Recovered connection was not reused.");
                }
            }
        }

        private static void Headless()
        {
            using (var f = new Fixture())
            {
                f.Run(attached: false);
                Check(f.Pool.Count == 0 && f.Sessions.Single().Disposals == 1,
                    "A headless session must be disposed before Run returns.");
                f.Run(attached: false);
                try
                {
                    f.Run(attached: false, capture: () => throw new CollectorException("CPU_NOT_FOUND", "no CPU"));
                    throw new InvalidOperationException("Headless capture error was swallowed.");
                }
                catch (CollectorException error) when (error.Code == "CPU_NOT_FOUND") { }

                Check(f.Pool.Count == 0 && f.Sessions.Count == 3 && f.Sessions.All(s => s.Saw(false) && s.Disposals == 1),
                    "Headless sessions must never be reused and must be disposed even on failure.");
            }
        }

        private static void DisposePool()
        {
            var f = new Fixture();
            using (f)
            {
                f.Run();
                f.Run(project: Second);
                Check(f.Pool.Count == 2 && f.Sessions.All(s => s.Disposals == 0), "Unexpected early disposal.");
            }
            Check(f.Sessions.Count == 2 && f.Sessions.All(s => s.Disposals == 1),
                "Disposing the pool must release every attached session exactly once.");
        }

        private enum Legacy { WithDefaults = 1 }
        [Flags] private enum Current { WithDefaults = 1, WithReadOnly = 2 }

        private static void ReleaseRouting()
        {
            string[] extensions = { "ap14", "ap15", "AP15_1", "ap16", "ap17", "ap18", "ap19", "ap20", "ap21" };
            string[] keys = { "14sp1", "15", "15.1", "16", "17", "18", "19", "20", "21" };
            var folder = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), Guid.NewGuid().ToString("N")));
            try
            {
                using (var f = new Fixture())
                {
                    for (int i = 0; i < keys.Length; i++)
                    {
                        string path = Path.Combine(folder.FullName, "unit." + extensions[i]);
                        File.WriteAllText(path, "");
                        var release = Options.Parse(new[] { "inspect", "--project", path }).Release;
                        string expected = i == 0 ? "14.0.1.0" : i == 2 ? "15.1.0.0" : keys[i] + ".0.0.0";
                        Check(release.Key == keys[i] && release.Api.ToString() == expected && release.Matches(new Version(expected))
                            && TiaRelease.All.Count(r => r.Matches(release.Api)) == 1, "Wrong API for " + extensions[i]);
                        var locations = AssemblyLoader.ApiLocations(@"X:\Portal V21\PublicAPI\V21\net48", release);
                        Check(locations.Contains(@"X:\Portal V21\PublicAPI\" + release.ApiFolder),
                            "Missing side-by-side API directory.");
                        // Simulate PE metadata only. No vendor DLL is built, copied or loaded.
                        const string core = "Siemens.Engineering";
                        AssemblyName Part(string name) => new AssemblyName { Name = name, Version = release.Api };
                        var single = AssemblyLoader.Probe(release, folder.FullName,
                            file => Path.GetFileName(file) == core + ".dll" ? Part(core) : null);
                        Check(single?.Release == release, "Monolithic assembly was not selected.");
                        AssemblyName Split(string path) => Part(Path.GetFileNameWithoutExtension(path));
                        var pair = AssemblyLoader.Probe(release, folder.FullName,
                            path => Path.GetFileName(path) == core + ".dll" ? null : Split(path));
                        Check(pair?.Release == release, "Module pair was not selected.");
                        var mixed = AssemblyLoader.Probe(release, folder.FullName, path =>
                        {
                            if (Path.GetFileName(path) == core + ".dll") return null;
                            var id = Split(path);
                            if (id.Name.EndsWith(".Step7"))
                                id.Version = new Version(release.Major, 0, release.Api.Build == 0 ? 1 : 0, 0);
                            return id;
                        });
                        Check(mixed == null, "Mismatched Step7 module accepted.");
                        f.Run(keys[i]);
                        f.Run(keys[i]);
                    }
                    Check(!TiaRelease.All.Any(r => r.Matches(new Version("14.0.0.0"))), "V14 RTM must not match SP1.");
                    Check(f.Pool.Count == keys.Length && f.Sessions.All(x => x.Saw(false, true)), "Minor version collision.");
                    string ping = Json.Codec.Serialize(f.Pool.AttachedSessions(x => First));
                    Check(ping.Contains("\"tia_version_key\":\"15.1\"") && ping.Contains("\"tia_major_version\":15"),
                        "Missing minor version or integer major.");
                }
            }
            finally { folder.Delete(true); }
            Check((Legacy)AssemblyLoader.ExportFlags(typeof(Legacy)) == Legacy.WithDefaults &&
                (Current)AssemblyLoader.ExportFlags(typeof(Current)) == (Current.WithDefaults | Current.WithReadOnly),
                "Release-specific export flags failed.");
            Check(TiaSessionClient.Optional(new AttributeSource(), "ModifiedTimeStamp") is DateTime &&
                  TiaSessionClient.Optional(new AttributeSource(), "OfSystemLibElement") == null,
                "Explicit GetAttribute is unavailable.");
            Check(Json.Codec.Serialize(TiaSessionClient.ReadTechnology(new Cpu { Software = new object() })) == "[]",
                "A missing technology group must be optional.");
        }

        internal sealed class AttributeSource : Siemens.Engineering.IEngineeringObject
        {
            object Siemens.Engineering.IEngineeringObject.GetAttribute(string name)
            {
                if (name == "ModifiedTimeStamp") return DateTime.UtcNow;
                throw new ArgumentException(name);
            }
        }

        internal sealed class FakeProcess : IDisposable
        {
            public FileInfo ProjectPath { get; set; }
            public FileInfo Path { get; set; }
            public string Mode => "WithUserInterface";
            public int Id { get { using (var self = Process.GetCurrentProcess()) return self.Id; } }
            public bool IsModified => false;
            public DateTime LastModified => new DateTime(2000, 1, 1);
            public object[] Projects => new object[] { this };
            public object[] Devices => Array.Empty<object>();
            public object[] DeviceGroups => Array.Empty<object>();
            internal Exception Denial;
            public object Attach()
            {
                if (Denial != null) throw Denial;
                return this;
            }
            public void Dispose() { }
        }

        private static CollectorException Expect(string code, Action action)
        {
            try { action(); }
            catch (CollectorException ex) when (ex.Code == code) { return ex; }
            throw new InvalidOperationException("Missing error: " + code);
        }

        private static void AttachmentChecks()
        {
            using (var self = Process.GetCurrentProcess())
                Check(TiaSessionClient.PROCESS_QUERY_LIMITED_INFORMATION == 0x1000 &&
                    TiaSessionClient.ProcessStart(self.Id) == self.StartTime.ToUniversalTime(), "Wrong process identity.");
            Expect("TIA_ACCESS_DENIED", () => TiaSessionClient.ProcessFailure(5));
            var root = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), Guid.NewGuid().ToString("N")));
            try
            {
                var project = new FileInfo(Path.Combine(root.FullName, "test.ap15_1"));
                File.WriteAllText(project.FullName, "test");
                var options = Options.Parse(new[] { "inspect", "--project", project.FullName });
                var api = new AssemblyLoader(options.Release, root.FullName, false);
                using (var client = new TiaSessionClient(api, options))
                {
                    var fake = new FakeProcess { ProjectPath = project, Path = project };
                    var error = Expect("PROJECT_NOT_OPEN", () => client.Connect(new[] {
                        new FakeProcess(), new FakeProcess { ProjectPath = new FileInfo(Second) },
                        new FakeProcess { ProjectPath = new FileInfo(First) },
                        new FakeProcess { ProjectPath = new FileInfo(FirstLower) } }, true));
                    var empty = Expect("PROJECT_NOT_OPEN", () => client.Connect(Array.Empty<object>(), true));
                    Check(empty.OpenProjects.Length == 0, "Unexpected open path.");
                    Check(error.OpenProjects.SequenceEqual(new[] { First, Second }), "Sorted unique project paths.");
                    foreach (var denied in new Exception[] { new UnauthorizedAccessException(),
                        new System.Reflection.TargetInvocationException(new System.ComponentModel.Win32Exception(5)),
                        new Exception("Access is denied"), new Exception("拒绝访问") })
                    {
                        fake.Denial = denied;
                        Expect("TIA_ACCESS_DENIED", () => client.Connect(new[] { fake }, true));
                    }
                    fake.Denial = null;
                    client.Connect(new[] { fake }, true);
                    var pe = Path.Combine(Directory.CreateDirectory(Path.Combine(root.FullName, "System")).FullName, "PEData.plf");
                    File.WriteAllText(pe, "changed");
                    Check(Program.Capture(client, options, Stopwatch.StartNew(), 0).Contains("\"tia_version_key\":\"15.1\""),
                        "Attached inspect must tolerate background PEData changes.");
                    Expect("PROJECT_CHANGED", () => client.Snapshot());
                    Check(client.RefreshForReuse(), "Warm attachment check failed.");
                    File.AppendAllText(pe, "saved");
                    Expect("PROJECT_CHANGED", () => client.Snapshot());
                    fake.Path = new FileInfo(Second);
                    Expect("PROJECT_CHANGED", () => client.InspectSnapshot());
                }
            }
            finally { root.Delete(true); }
        }

        private static int Main()
        {
            try
            {
                RunChecks();
                Console.WriteLine("PASS  offline V14 SP1-V21, process identity, diagnostics, inspect/export and session pool");
                return 0;
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine(ex);
                return 1;
            }
        }

        private static void RunChecks()
        {
            ReleaseRouting();
            AttachmentChecks();
            KeysAndDisconnect();
            FreshInventory();
            SnapshotAndPing();
            RefreshException();
            OpaqueExportFailure();
            InvalidSession(deadPid: false);
            InvalidSession(deadPid: true);
            foreach (var code in new[] { "PROJECT_UNSAVED", "CPU_NOT_FOUND", "TIA_ACCESS_DENIED", "EXPORT_FAILED" })
                BusinessFailure(code);
            foreach (var persistent in new[] { false, true })
            {
                Disconnected(() => new RemotingException("remote connection closed"), persistent);
                Disconnected(() => new CollectorException("EXPORT_FAILED", "export failed",
                    new COMException("RPC disconnected", unchecked((int)0x80010108))), persistent);
            }
            Headless();
            DisposePool();
        }
    }
}

// Offline stand-in for a non-public implementation of the vendor contract.
namespace Siemens.Engineering
{
    internal interface IEngineeringObject { object GetAttribute(string name); }
}
