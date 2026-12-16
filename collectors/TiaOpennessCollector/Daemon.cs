using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;

namespace TiaOpennessCollector
{
    internal sealed class Daemon : IDisposable
    {
        // Discovery reads installation metadata only. Do not load Openness or call
        // GetProcesses until an explicit list or a validated project request arrives.
        private readonly List<AssemblyLoader> installed = AssemblyLoader.Installed().ToList();
        private readonly SessionPool<TiaSessionClient> pool = new SessionPool<TiaSessionClient>();
        private readonly int pid;

        private Daemon()
        {
            using (var current = Process.GetCurrentProcess()) pid = current.Id;
        }

        public void Dispose() => pool.Dispose();

        internal static int Run()
        {
            // Reserve the original writer for the protocol, even if a loaded library
            // subsequently calls Console.WriteLine. All work stays on Main's STA.
            var output = Console.Out;
            Console.SetOut(Console.Error);
            void Send(string json)
            {
                output.WriteLine(json);
                output.Flush();
            }
            using (var input = new StreamReader(Console.OpenStandardInput(), Json.Utf8, false))
            using (var daemon = new Daemon())
            {
                Send(Json.Codec.Serialize(new { ok = true, schema = Json.Schema, command = "daemon",
                    @event = "ready", pid = daemon.pid, installed_versions = daemon.installed.Select(a => a.Major).Distinct().ToArray(),
                    installed_version_keys = daemon.installed.Select(a => a.Release.Key).ToArray() }));
                string line;
                while ((line = input.ReadLine()) != null)
                {
                    string response = daemon.Request(line, out bool shutdown);
                    Send(response);
                    if (shutdown) break;
                }
            }
            return 0;
        }

        private static CollectorException Invalid(string message) =>
            new CollectorException("INVALID_ARGUMENT", message);

        // JavaScriptSerializer also accepts bare property names, single quotes and
        // duplicate keys. Reject ambiguous commands before dispatching any operation.
        private static readonly Regex Token = new Regex(
            @"\G[ \t]*(?:""(?>[^""\\\x00-\x1F]+|\\(?:[""\\/bfnrt]|u[0-9A-Fa-f]{4}))*""|[{}:,\[\]]|" +
            @"(?:true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?)(?=[ \t,\]}]|\z))",
            RegexOptions.CultureInvariant);

        private static void CheckTokens(string line, int fieldCount)
        {
            int depth = 0, keys = 0, offset = 0;
            char previous = '\0';
            while (offset < line.Length)
            {
                var token = Token.Match(line, offset);
                if (!token.Success) throw Invalid("Invalid JSON token.");
                offset += token.Length;
                char last = line[offset - 1];
                if (last == '{' || last == '[') depth++;
                if (last == '}' || last == ']') depth--;
                if (last == ':')
                {
                    if (previous != '"') throw Invalid("Expected a quoted property name.");
                    if (depth == 1) keys++;
                }
                previous = last;
            }
            if (keys != fieldCount) throw Invalid("Duplicate or unsupported JSON property.");
        }

        private static Dictionary<string, object> ReadRequest(string line)
        {
            try
            {
                line = line.TrimStart('\uFEFF').Trim(' ', '\t');
                if (Json.Codec.DeserializeObject(line) is Dictionary<string, object> fields)
                {
                    CheckTokens(line, fields.Count);
                    return fields;
                }
            }
            catch (Exception ex) when (ex is ArgumentException || ex is InvalidOperationException ||
                ex is FormatException || ex is OverflowException)
            {
                throw Invalid("Invalid JSON request.");
            }
            throw Invalid("Expected a JSON object.");
        }

        private static void CheckFields(Dictionary<string, object> fields, params string[] allowed)
        {
            foreach (var key in fields.Keys)
                if (key != "id" && key != "command" && !allowed.Contains(key))
                    throw Invalid("Unexpected field: " + key);
        }

        private static string Text(Dictionary<string, object> fields, string name)
        {
            if (!fields.TryGetValue(name, out var value) || value == null) return null;
            return value as string ?? throw Invalid("Expected a string for " + name + ".");
        }

        private static Options ParseOptions(string command, Dictionary<string, object> fields)
        {
            var args = new List<string> { command };
            if (command == "export")
                CheckFields(fields, "project", "out_dir", "cpu", "cache_index", "force_full", "allow_headless_open");
            else CheckFields(fields, "project", "allow_headless_open");
            foreach (var name in new[] { "project", "out_dir", "cpu", "cache_index" })
            {
                string value = Text(fields, name);
                if (string.IsNullOrWhiteSpace(value)) continue;
                args.Add("--" + name.Replace('_', '-'));
                args.Add(value);
            }
            foreach (var name in new[] { "force_full", "allow_headless_open" })
            {
                if (!fields.TryGetValue(name, out var value)) continue;
                if (!(value is bool flag)) throw Invalid("Expected a boolean for " + name + ".");
                if (flag) args.Add("--" + name.Replace('_', '-'));
            }
            // Use exactly the same extension, existence, link and output overlap checks as the CLI.
            try { return Options.Parse(args.ToArray()); }
            catch (Exception ex) when (ex is ArgumentException || ex is NotSupportedException || ex is PathTooLongException)
            {
                throw Invalid(ex.Message);
            }
        }

        // Both inputs are objects produced by our serializer. Do not parse and
        // re-serialize thousands of cache entries, or modify the on-disk v1 receipt.
        private static string WithFields(string json, object fields)
        {
            string extra = Json.Codec.Serialize(fields);
            return extra.Substring(0, extra.Length - 1) + "," + json.Substring(1);
        }

        private string Request(string line, out bool shutdown)
        {
            shutdown = false;
            object id = null;
            string command = null;
            try
            {
                var fields = ReadRequest(line);
                fields.TryGetValue("id", out id);
                command = Text(fields, "command");
                switch (command)
                {
                    case "ping":
                        CheckFields(fields);
                        return Json.Codec.Serialize(new { id, ok = true, schema = Json.Schema, command, pid,
                            attached_sessions = pool.AttachedSessions(s => s.ProjectPath) });
                    case "list-sessions":
                        CheckFields(fields);
                        return WithFields(Program.ListSessions(installed, pool), new { id });
                    case "inspect":
                    case "export":
                        return Capture(id, command, fields);
                    case "disconnect":
                        CheckFields(fields, "project");
                        int disconnected = pool.Disconnect(Text(fields, "project"));
                        return Json.Codec.Serialize(new { id, ok = true, command, disconnected });
                    case "shutdown":
                        CheckFields(fields);
                        pool.Disconnect();
                        shutdown = true;
                        return Json.Codec.Serialize(new { id, ok = true, command });
                    default:
                        throw Invalid("Missing or unknown daemon command.");
                }
            }
            catch (Exception ex)
            {
                return WithFields(Failure(ex, command), new { id });
            }
        }

        private static string Failure(Exception ex, string command)
        {
            string code = Program.Report(ex, out string message);
            return Json.Codec.Serialize(new { ok = false, schema = Json.Schema, command, error_code = code, error = message,
                open_projects = (ex as CollectorException)?.OpenProjects });
        }

        private string Capture(object id, string command, Dictionary<string, object> fields)
        {
            var watch = new Stopwatch();
            var work = new Stopwatch();
            bool reused = false;
            long connected = 0;
            string result;
            try
            {
                var options = ParseOptions(command, fields);
                watch.Start();
                result = pool.Run(options.Release.Key, options.Project, () =>
                    {
                        reused = false;
                        return Program.Connect(installed, options, true);
                    },
                    (session, warm) =>
                    {
                        reused = warm;
                        connected = watch.ElapsedMilliseconds - work.ElapsedMilliseconds;
                        work.Start();
                        try { return Program.Capture(session, options, watch, connected); }
                        finally { work.Stop(); }
                    });
            }
            catch (Exception ex)
            {
                connected = watch.ElapsedMilliseconds - work.ElapsedMilliseconds;
                result = Failure(ex, command);
            }
            return command == "inspect"
                ? WithFields(result, new { id, reused_connection = reused, connect_ms = connected, inventory_ms = work.ElapsedMilliseconds })
                : WithFields(result, new { id, reused_connection = reused, connect_ms = connected, collection_ms = work.ElapsedMilliseconds });
        }
    }
}
