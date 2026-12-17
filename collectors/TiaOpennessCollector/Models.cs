using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;

namespace TiaOpennessCollector
{
    internal static class Json
    {
        internal const string Schema = "tia-openness-collector/v1";
        internal static readonly Encoding Utf8 = new UTF8Encoding(false);
        internal static readonly JavaScriptSerializer Codec = new JavaScriptSerializer { MaxJsonLength = int.MaxValue };

        internal static string Utc(DateTime date) => date == DateTime.MinValue
            ? null : date.ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss.FFFFFFF'Z'", CultureInfo.InvariantCulture);
    }

    internal sealed class CollectorException : Exception
    {
        internal string Code { get; }
        internal string[] OpenProjects { get; set; }
        internal CollectorException(string code, string message, Exception inner = null) : base(message, inner) { Code = code; }
    }

    internal sealed class TiaRelease
    {
        internal readonly string Key;
        internal readonly Version Api;
        internal int Major => Api.Major;
        internal string ApiFolder => Key == "14sp1" ? "V14 SP1" : "V" + Key;

        // The project suffix identifies a release family. Patch/build numbers
        // come from the installed assemblies, never from the Portal folder name.
        private static readonly Regex ProjectExtension = new Regex(
            @"^\.(?:ap|als|ams|zap)([0-9]+)(?:_([0-9]+))?\z", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);

        private TiaRelease(int major, int minor)
        {
            Key = minor != 0 ? major + "." + minor : major == 14 ? "14sp1" : major.ToString(CultureInfo.InvariantCulture);
            Api = new Version(major, minor, Key == "14sp1" ? 1 : 0, 0);
        }

        internal bool Matches(Version v) => v != null && Major == v.Major && Api.Minor == v.Minor;

        internal static TiaRelease ForApi(Version version) =>
            version == null ? null : new TiaRelease(version.Major, version.Minor);

        internal static TiaRelease ForProject(string path)
        {
            var match = ProjectExtension.Match(Path.GetExtension(path) ?? "");
            int minor = 0;
            if (!match.Success || !int.TryParse(match.Groups[1].Value, out int major) ||
                (match.Groups[2].Success && !int.TryParse(match.Groups[2].Value, out minor))) return null;
            return new TiaRelease(major, minor);
        }

        internal static int MajorOf(string key)
        {
            int count = 0;
            while (count < key.Length && char.IsDigit(key[count])) count++;
            return int.Parse(key.Substring(0, count), CultureInfo.InvariantCulture);
        }
    }

    internal sealed class ProjectInfo
    {
        public string path { get; set; }
        public string tia_version_key { get; set; }
        public int tia_major_version { get; set; }
        public int process_id { get; set; }
        public bool? is_modified { get; set; }
        public string saved_last_modified_utc { get; set; }
    }

    internal sealed class Block
    {
        internal string Collection;
        internal string Name;
        internal string Kind;
        internal string SourceName;
        internal string Unit;
        internal object Table;
        internal int? Number;
        internal string Modified;
        internal Action<FileInfo> Export;
        internal object Describe() => new { name = Name, source_name = SourceName ?? Name, unit_name = Unit,
            number = Number, kind = Kind, modified_utc = Modified };
    }

    internal sealed class Cpu
    {
        internal string Name;
        internal string DeviceName;
        internal string PlcName;
        internal string QualifiedName => string.IsNullOrEmpty(DeviceName) ? PlcName : DeviceName + "/" + PlcName;
        internal object Software;
        internal readonly List<Block> Blocks = new List<Block>();
        internal readonly List<object> Units = new List<object>();
        internal readonly List<string> Warnings = new List<string>();
        internal IEnumerable<Block> In(string collection) => Blocks.Where(b => b.Collection == collection);
        internal object Describe() => new {
            name = Name, device_name = DeviceName, plc_name = PlcName ?? Name, warnings = Warnings,
            db_inventory = In("db").Select(b => b.Describe()).ToArray(),
            tag_table_inventory = In("tag_tables").Select(b => b.Describe()).ToArray(),
            udt_inventory = In("types").Select(b => b.Describe()).ToArray()
        };
    }

    internal sealed class CacheEntry
    {
        public string collection { get; set; }
        public string source_name { get; set; }
        public string unit_name { get; set; }
        public string name { get; set; }
        public string modified_utc { get; set; }
        public string sha256 { get; set; }
    }

    internal sealed class Receipt
    {
        public bool ok => true;
        public string schema => Json.Schema;
        public string command => "export";
        public string access_mode { get; set; }
        public string cpu_name { get; set; }
        public string plc_name { get; set; }
        public string device_name { get; set; }
        public List<object> skipped_blocks { get; } = new List<object>();
        public List<string> warnings { get; } = new List<string>();
        public string raw_root { get; set; }
        public int exported_count { get; set; }
        public int reused_count { get; set; }
        public int removed_count { get; set; }
        public long elapsed_ms { get; set; }
        public ProjectInfo project { get; set; }
        public ProjectInfo project_before { get; set; }
        public ProjectInfo project_after { get; set; }
        public object capture { get; set; }
        public Dictionary<string, CacheEntry> cache_index { get; set; } = new Dictionary<string, CacheEntry>(StringComparer.OrdinalIgnoreCase);
    }
}
