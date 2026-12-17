using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;

namespace TiaOpennessCollector
{
    internal sealed class Options
    {
        internal string Command, Project, OutDir, Cpu, CacheIndex;
        internal bool AllowHeadless, AllowUnsaved, ForceFull;
        internal TiaRelease Release;

        private static CollectorException Invalid(string message) => new CollectorException("INVALID_ARGUMENT", message);

        internal static Options Parse(string[] args)
        {
            if (args.Length == 0 || !new[] { "list-sessions", "inspect", "export" }.Contains(args[0]))
                throw Invalid("Expected list-sessions, inspect or export.");
            var result = new Options { Command = args[0] };
            var seen = new HashSet<string>();
            for (int i = 1; i < args.Length; i++)
            {
                int separator = args[i].IndexOf('=');
                string arg = separator < 0 ? args[i] : args[i].Substring(0, separator);
                if (!seen.Add(arg)) throw Invalid("Duplicate option: " + arg);
                if (result.Command == "list-sessions") throw Invalid("Unexpected option: " + arg);
                bool export = result.Command == "export";
                if (separator < 0)
                {
                    if (arg == "--attach") continue; // Always prefer an exact match.
                    if (arg == "--allow-headless-open") { result.AllowHeadless = true; continue; }
                    if (arg == "--allow-unsaved") { result.AllowUnsaved = true; continue; }
                    if (arg == "--force-full" && export) { result.ForceFull = true; continue; }
                }
                string value = separator >= 0 ? args[i].Substring(separator + 1) : ++i < args.Length ? args[i] : null;
                if (string.IsNullOrWhiteSpace(value)) throw Invalid("Missing value: " + arg);
                switch (arg)
                {
                    case "--project": result.Project = Path.GetFullPath(value); break;
                    case "--out-dir" when export: result.OutDir = Path.GetFullPath(value); break;
                    case "--cpu" when export: result.Cpu = value; break;
                    case "--cache-index" when export: result.CacheIndex = Path.GetFullPath(value); break;
                    default: throw Invalid("Unknown option: " + arg);
                }
            }
            if (result.Command == "list-sessions") return result;
            if (result.Project == null) throw Invalid("Missing --project.");
            if (result.Command == "export" && result.OutDir == null) throw Invalid("Missing --out-dir.");
            result.Release = TiaRelease.ForProject(result.Project);
            if (result.Release == null)
                throw Invalid("Expected .ap, .als, .ams or .zap followed by a numeric TIA version.");
            if (!File.Exists(result.Project)) throw new CollectorException("PROJECT_NOT_FOUND", result.Project);
            if (result.OutDir != null)
            {
                string source = Path.GetDirectoryName(result.Project);
                bool archive = Path.GetExtension(result.Project).StartsWith(".zap", StringComparison.OrdinalIgnoreCase);
                if (archive ? Isolation.Overlaps(result.OutDir, result.Project) :
                    Isolation.Overlaps(result.OutDir, source) ||
                    Isolation.Overlaps(result.OutDir, Path.GetDirectoryName(Isolation.Canonical(result.Project))))
                    throw Invalid("The export directory must be separate from the TIA project directory.");
            }
            return result;
        }
    }

    internal static class Program
    {
        [STAThread]
        private static int Main(string[] args)
        {
            Console.OutputEncoding = Json.Utf8;
            var watch = Stopwatch.StartNew();
            try
            {
                if (args.Length == 1 && args[0] == "daemon")
                    return Daemon.Run();
                var options = Options.Parse(args);
                var installed = AssemblyLoader.Installed().ToList();
                if (options.Command == "list-sessions")
                {
                    Console.WriteLine(ListSessions(installed, null));
                    return 0;
                }
                string response;
                using (var session = Connect(installed, options, false))
                    response = Capture(session, options, watch, watch.ElapsedMilliseconds);
                Console.WriteLine(response);
                return 0;
            }
            catch (Exception error)
            {
                string code = Report(error, out string message);
                Console.WriteLine(Json.Codec.Serialize(new { ok = false, error_code = code, error = message,
                    open_projects = (error as CollectorException)?.OpenProjects }));
                return code == "INVALID_ARGUMENT" ? 2 : 1;
            }
        }

        internal static string Report(Exception error, out string message)
        {
            while (error is TargetInvocationException && error.InnerException != null) error = error.InnerException;
            string code = (error as CollectorException)?.Code ?? (error is IOException ? "IO_ERROR" :
                error is UnauthorizedAccessException ? "ACCESS_DENIED" : "OPENNESS_ERROR");
            message = error.Message;
            if (error is CollectorException && error.InnerException == null) Console.Error.WriteLine(code + ": " + message);
            else Console.Error.WriteLine(error);
            return code;
        }

        internal static string ListSessions(List<AssemblyLoader> installed, SessionPool<TiaSessionClient> pool)
        {
            var sessions = TiaSessionClient.ListSessions(installed, out string version, pool);
            return Json.Codec.Serialize(new { ok = true, schema = Json.Schema, command = "list-sessions",
                openness_version = version, sessions });
        }

        internal static TiaSessionClient Connect(List<AssemblyLoader> installed, Options options, bool trackIdentity)
        {
            var api = installed.SingleOrDefault(a => a.Release.Key == options.Release.Key);
            if (api == null) throw new CollectorException("OPENNESS_NOT_FOUND", "No .NET Framework PublicAPI for " + options.Release.ApiFolder);
            api.Load();
            var session = new TiaSessionClient(api, options);
            try
            {
                session.Connect(trackIdentity);
                return session;
            }
            catch
            {
                SessionPool<TiaSessionClient>.Release(session);
                throw;
            }
        }

        internal static Cpu SelectCpu(IEnumerable<Cpu> cpus, string selector)
        {
            bool Matches(string value) => string.Equals(selector, value, StringComparison.OrdinalIgnoreCase);
            var matches = cpus.Where(c => string.IsNullOrWhiteSpace(selector) || Matches(c.Name) ||
                Matches(c.PlcName) || Matches(c.DeviceName) || Matches(c.QualifiedName)).ToArray();
            if (matches.Length == 0) throw new CollectorException("CPU_NOT_FOUND", selector ?? "No PLC software found.");
            if (matches.Length > 1) throw new CollectorException("CPU_AMBIGUOUS",
                "Select one CPU with --cpu: " + string.Join(", ", matches.Select(c => c.QualifiedName ?? c.Name)));
            return matches[0];
        }

        internal static string Capture(TiaSessionClient session, Options options, Stopwatch watch, long connected)
        {
            var cpus = session.FindCpus();
            if (options.Command == "inspect")
            {
                foreach (var cpu in cpus) session.ReadInventory(cpu);
                Console.Error.WriteLine("connect_ms={0} inventory_ms={1}", connected, watch.ElapsedMilliseconds - connected);
                return Json.Codec.Serialize(new { ok = true, schema = Json.Schema, command = options.Command,
                    access_mode = session.AccessMode, project = session.InspectSnapshot(),
                    cpus = cpus.Select(c => c.Describe()).ToArray(), elapsed_ms = watch.ElapsedMilliseconds });
            }
            var cpuToExport = SelectCpu(cpus, options.Cpu);
            var response = IncrementalExporter.Run(session, cpuToExport, options, watch);
            Console.Error.WriteLine("connect_ms={0} collection_ms={1}", connected, watch.ElapsedMilliseconds - connected);
            return response;
        }
    }
}
