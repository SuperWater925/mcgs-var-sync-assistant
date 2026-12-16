using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Runtime.Remoting;

namespace TiaOpennessCollector
{
    internal interface IPooledSession : IDisposable
    {
        int ProcessId { get; }
        bool IsAttached { get; }
        bool IsAlive { get; }
        bool RefreshForReuse();
    }

    // Single owner: the daemon's STA thread. Only the portal and project proxies survive
    // a request. PLC software, blocks, tag tables and export delegates are request-local.
    internal sealed class SessionPool<T> : IDisposable where T : class, IPooledSession
    {
        private readonly Dictionary<(string VersionKey, string Path), T> sessions =
            new Dictionary<(string, string), T>();

        private static string Normalized(string path) => Path.GetFullPath(path).ToLowerInvariant();
        internal int Count => sessions.Count;

        internal static void Release(T session)
        {
            try { session.Dispose(); }
            catch (Exception ex) { Console.Error.WriteLine("Release: " + ex.GetBaseException().Message); }
        }

        private void Remove((string VersionKey, string Path) key)
        {
            var session = sessions[key];
            sessions.Remove(key);
            Release(session);
        }

        internal int Disconnect(string project = null)
        {
            string path = string.IsNullOrWhiteSpace(project) ? null : Normalized(project);
            var keys = sessions.Keys.Where(k => path == null || k.Path == path).ToArray();
            foreach (var key in keys) Remove(key);
            return keys.Length;
        }

        public void Dispose() => Disconnect();

        internal object[] AttachedSessions(Func<T, string> projectPath)
        {
            foreach (var key in sessions.Keys.ToArray())
                if (!sessions[key].IsAlive) Remove(key);
            return sessions.Select(entry => new
            {
                project = projectPath(entry.Value), tia_major_version = TiaRelease.All.Single(r => r.Key == entry.Key.VersionKey).Major,
                tia_version_key = entry.Key.VersionKey, process_id = entry.Value.ProcessId
            }).ToArray();
        }

        private bool Current((string VersionKey, string Path) key, T session)
        {
            try
            {
                if (session.IsAlive && session.RefreshForReuse()) return true;
            }
            catch (CollectorException ex) when (ex.Code == "TIA_ACCESS_DENIED") { throw; }
            catch (Exception ex) { Console.Error.WriteLine("Stale attachment: " + ex.GetBaseException().Message); }
            Remove(key);
            return false;
        }

        // list-sessions can read an already-attached process without creating a second client.
        internal ProjectInfo TrySnapshot(string versionKey, string path, int pid, Func<T, ProjectInfo> read)
        {
            var key = (versionKey, Normalized(path));
            if (!sessions.TryGetValue(key, out var session) || session.ProcessId != pid || !Current(key, session))
                return null;
            try { return read(session); }
            catch (Exception ex)
            {
                Console.Error.WriteLine("Session snapshot: " + ex.GetBaseException().Message);
                if (ConnectionLost(ex)) Remove(key);
                return null;
            }
        }

        internal string Run(string versionKey, string project, Func<T> connect, Func<T, bool, string> capture)
        {
            var key = (versionKey, Normalized(project));
            bool cached = sessions.TryGetValue(key, out var session);
            bool reuse = cached && Current(key, session);
            bool retried = cached && !reuse;
            while (true)
            {
                if (!reuse)
                {
                    session = connect();
                    if (!session.IsAttached)
                    {
                        try { return capture(session, false); }
                        finally { Release(session); }
                    }
                    sessions.Add(key, session);
                }
                try { return capture(session, reuse); }
                catch (Exception ex)
                {
                    // An export can wrap a transport failure in EXPORT_FAILED. A local XML,
                    // cache or permissions error does not imply a disconnected portal.
                    if (!ConnectionLost(ex))
                    {
                        if (ex is CollectorException failure && failure.Code != "EXPORT_FAILED") throw;
                        // A vendor export error can mask a closed portal without supplying
                        // a remoting exception. Only retry it if the session really went stale.
                        if (Current(key, session)) throw;
                    }
                    if (sessions.ContainsKey(key)) Remove(key);
                    if (retried) throw;
                    Console.Error.WriteLine("Lost attachment; retrying once: " + ex.GetBaseException().Message);
                    retried = true;
                    reuse = false;
                }
            }
        }

        private static bool ConnectionLost(Exception error)
        {
            bool wrappedExport = false;
            for (var cause = error; cause != null; cause = cause.InnerException)
            {
                if (cause is CollectorException business)
                {
                    if (business.Code != "EXPORT_FAILED") return false;
                    wrappedExport = true;
                }
                if (cause is RemotingException || cause is InvalidComObjectException ||
                    cause is ObjectDisposedException || cause.GetType().Name == "EngineeringObjectDisposedException")
                    return true;
                if (cause is COMException com)
                {
                    // Not every COM export error is a transport error. Preserve ordinary
                    // block failures, including protected blocks reported through COM.
                    if (!wrappedExport) return true;
                    switch (unchecked((uint)com.ErrorCode))
                    {
                        case 0x80010108: // RPC_E_DISCONNECTED
                        case 0x80010007: // RPC_E_SERVER_DIED
                        case 0x80010012: // RPC_E_SERVER_DIED_DNE
                        case 0x800401FD: // CO_E_OBJNOTCONNECTED
                        case 0x800706BA: // RPC_S_SERVER_UNAVAILABLE
                        case 0x800706BE: // RPC_S_CALL_FAILED
                        case 0x800706BF: // RPC_S_CALL_FAILED_DNE
                            return true;
                    }
                }
            }
            return false;
        }
    }
}
