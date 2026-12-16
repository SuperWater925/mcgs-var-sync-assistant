using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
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
        internal readonly string Key, Extension, Portal, ApiFolder;
        internal readonly Version Api;
        internal int Major => Api.Major;
        internal string RegistryVersion => Api.ToString(2);

        private TiaRelease(string key, int major, int minor = 0, int build = 0)
        {
            Key = key;
            Api = new Version(major, minor, build, 0);
            var suffix = (major == 14 ? "14" : key.Replace('.', '_'));
            Extension = ".ap" + suffix;
            Portal = "Portal V" + suffix;
            ApiFolder = major == 14 ? "V14 SP1" : "V" + key;
        }

        internal bool Matches(Version v) =>
            v != null && Major == v.Major && Api.Minor == v.Minor && Api.Build == v.Build;

        internal static readonly TiaRelease[] All = {
            new TiaRelease("21", 21), new TiaRelease("20", 20), new TiaRelease("19", 19),
            new TiaRelease("18", 18), new TiaRelease("17", 17), new TiaRelease("16", 16),
            new TiaRelease("15.1", 15, 1), new TiaRelease("15", 15), new TiaRelease("14sp1", 14, 0, 1)
        };

        internal static TiaRelease ForProject(string path) => All.FirstOrDefault(r =>
            r.Extension.Equals(Path.GetExtension(path), StringComparison.OrdinalIgnoreCase));
    }

    internal sealed class ProjectInfo
    {
        public string path { get; set; }
        public string tia_version_key { get; set; }
        public int tia_major_version { get; set; }
        public int process_id { get; set; }
        public bool is_modified { get; set; }
        public string saved_last_modified_utc { get; set; }
    }

    internal sealed class Block
    {
        internal string Collection;
        internal string Name;
        internal string Kind;
        internal int? Number;
        internal string Modified;
        internal Action<FileInfo> Export;
        internal object Describe() => Number.HasValue
            ? (object)new { name = Name, number = Number, kind = Kind, modified_utc = Modified }
            : new { name = Name, modified_utc = Modified };
    }

    internal sealed class Cpu
    {
        internal string Name;
        internal object Software;
        internal readonly List<Block> Blocks = new List<Block>();
        internal readonly List<object> Tables = new List<object>();
        internal IEnumerable<Block> In(string collection) => Blocks.Where(b => b.Collection == collection);
        internal object Describe() => new {
            name = Name,
            db_inventory = In("db").Select(b => b.Describe()).ToArray(),
            tag_table_inventory = In("tag_tables").Select(b => b.Describe()).ToArray(),
            udt_inventory = In("types").Select(b => b.Describe()).ToArray()
        };
    }

    internal sealed class CacheEntry
    {
        public string collection { get; set; }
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
