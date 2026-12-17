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
            var output = Console.Out; // Daemon.Run redirects Console.Out to diagnostics.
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
                output.WriteLine(Failure(error, args.FirstOrDefault(), out string code));
                return code == "INVALID_ARGUMENT" ? 2 : 1;
            }
        }

        internal static string[] NormalizeOpenProjects(IEnumerable<string> paths)
        {
            // Diagnostic data only. Do not resolve shares, probe files or turn relative
            // paths into apparently valid projects under the collector's working directory.
            var result = new SortedSet<string>(StringComparer.OrdinalIgnoreCase);
            var invalid = Path.GetInvalidFileNameChars();
            foreach (var raw in paths ?? Array.Empty<string>())
            {
                if (string.IsNullOrWhiteSpace(raw) || raw.Any(char.IsControl)) continue;
                var path = raw.Trim().Replace('/', '\\');
                if (path.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase)) path = @"\\" + path.Substring(8);
                else if (path.StartsWith(@"\\?\", StringComparison.Ordinal)) path = path.Substring(4);
                bool unc = path.StartsWith(@"\\", StringComparison.Ordinal);
                if (!unc && (path.Length < 3 || path[1] != ':' || path[2] != '\\' ||
                    !((path[0] >= 'A' && path[0] <= 'Z') || (path[0] >= 'a' && path[0] <= 'z')))) continue;
                var parts = path.Substring(unc ? 2 : 3).Split('\\');
                if ((unc && parts.Length < 3) || parts.Any(p => string.IsNullOrWhiteSpace(p) ||
                    p.IndexOfAny(invalid) >= 0 || p == "." || p == "..")) continue;
                if (TiaRelease.ForProject(path) != null) result.Add(path);
            }
            return result.ToArray();
        }

        internal static string Failure(Exception error, string command, out string code)
        {
            code = Report(error, out string message, out string[] projects);
            return Json.Codec.Serialize(new { ok = false, schema = Json.Schema, command,
                error_code = code, error = message, open_projects = projects });
        }

        internal static string Report(Exception error, out string message) => Report(error, out message, out _);

        internal static string Report(Exception error, out string message, out string[] projects)
        {
            while (error is TargetInvocationException && error.InnerException != null) error = error.InnerException;
            // Keep the first authoritative code, message and paths together, even
            // through wrappers. Project names can contain arbitrary error keywords.
            for (var cause = error; cause != null; cause = cause.InnerException)
                if (cause is CollectorException failure && !string.IsNullOrWhiteSpace(failure.Code))
                {
                    error = failure;
                    break;
                }
            var reported = error as CollectorException;
            string code = reported?.Code;
            if (string.IsNullOrWhiteSpace(code))
                code = TiaSessionClient.AccessDenied(error) ? "TIA_ACCESS_DENIED" :
                    error is IOException ? "IO_ERROR" : "OPENNESS_ERROR";
            message = string.IsNullOrWhiteSpace(error.Message) ? code : error.Message;
            projects = NormalizeOpenProjects(reported?.OpenProjects);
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
            var api = AssemblyLoader.LoadForSession(installed, options.Release, out var processes);
            var session = new TiaSessionClient(api, options);
            try
            {
                session.Connect(processes, trackIdentity);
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
                Matches(c.SoftwareName) || Matches(c.DeviceName) || Matches(c.QualifiedName)).ToArray();
            if (matches.Length == 0) throw new CollectorException("CPU_NOT_FOUND", selector ?? "No PLC software found.");
            if (matches.Length > 1 || matches[0].DiscoveryIncomplete &&
                (string.IsNullOrWhiteSpace(matches[0].DeviceName) || !Matches(matches[0].QualifiedName)))
                throw new CollectorException("CPU_AMBIGUOUS",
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
