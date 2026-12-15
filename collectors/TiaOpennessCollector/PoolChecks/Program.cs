using System;
using System.Collections.Generic;
using System.Linq;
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

            internal string Run(int major = 21, string project = First, bool attached = true,
                Func<string> capture = null)
            {
                return Pool.Run(major, project, () =>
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

                f.Run(20, First);
                f.Run(21, Second);
                f.Run(21, First);
                f.Run(20, FirstLower);
                f.Run(21, Second);
                Check(f.Pool.Count == 3 && f.Sessions.Count == 3 && f.Captures == 7 &&
                      f.Sessions[0].Saw(false, true, true) && f.Sessions[1].Saw(false, true) &&
                      f.Sessions[2].Saw(false, true), "Major versions and full project paths must isolate sessions.");

                Check(f.Pool.Disconnect(FirstLower) == 2 && f.Pool.Count == 1 &&
                      f.Sessions[0].Disposals == 1 && f.Sessions[1].Disposals == 1 && f.Sessions[2].Disposals == 0,
                    "Targeted disconnect must release only matching projects across versions.");
                Check(f.Pool.Disconnect(First) == 0, "Disconnecting an absent project must be a no-op.");
                f.Run(21, Second);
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
                var read = f.Pool.TrySnapshot(21, FirstLower, first.ProcessId,
                    s => new ProjectInfo { path = First, process_id = s.ProcessId, is_modified = true });
                Check(read != null && read.is_modified && read.process_id == first.ProcessId && first.Refreshes == 1,
                    "A matching list request must refresh the attached project.");
                Check(f.Pool.TrySnapshot(21, First, first.ProcessId + 1, s => read) == null,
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

        private static int Main()
        {
            try
            {
                RunChecks();
                Console.WriteLine("PASS  16 in-memory session pool scenarios");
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
            KeysAndDisconnect();
            FreshInventory();
            SnapshotAndPing();
            RefreshException();
            OpaqueExportFailure();
            InvalidSession(deadPid: false);
            InvalidSession(deadPid: true);
            foreach (var code in new[] { "PROJECT_UNSAVED", "CPU_NOT_FOUND", "EXPORT_FAILED" })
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
