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

        // Parsing a project suffix does not authorize loading an unknown API.
        // These are CLR AssemblyVersions, not product or file patch numbers.
        internal bool Modular => Key == "21";
        internal string PublicKeyToken => Key switch
        {
            "14sp1" or "15" or "15.1" or "16" or "17" or "18" or "19" or "20" => "d29ec89bac048f84",
            "21" => "29bfe5fdf4ba5d3b",
            _ => null
        };

        private static readonly Regex ProjectExtension = new Regex(
            @"^\.(?:ap|als|ams|zap)([0-9]+)(?:_([0-9]+))?\z", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);

        private TiaRelease(int major, int minor)
        {
            Key = minor != 0 ? major + "." + minor : major == 14 ? "14sp1" : major.ToString(CultureInfo.InvariantCulture);
            Api = new Version(major, minor, Key == "14sp1" ? 1 : 0, 0);
        }

        internal bool Matches(Version v) => Api.Equals(v);

        internal static TiaRelease ForApi(Version version)
        {
            if (version == null) return null;
            var release = new TiaRelease(version.Major, version.Minor);
            return release.Matches(version) ? release : null;
        }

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
        internal string[] FolderPath = Array.Empty<string>();
        internal object Table;
        internal int? Number;
        internal string Modified;
        internal Action<FileInfo> Export;
        internal object Describe() => new { name = Name, source_name = SourceName ?? Name, unit_name = Unit,
            folder_path = FolderPath, number = Number, kind = Kind, modified_utc = Modified };
    }

    internal sealed class Cpu
    {
        internal string Name;
        internal string DeviceName;
        internal string PlcName;
        internal string SoftwareName => string.IsNullOrWhiteSpace(PlcName) ? Name : PlcName;
        internal string QualifiedName => string.IsNullOrWhiteSpace(DeviceName) ? SoftwareName : DeviceName + "/" + SoftwareName;
        internal object Software;
        internal bool DiscoveryIncomplete;
        internal readonly List<Block> Blocks = new List<Block>();
        internal readonly List<object> Units = new List<object>();
        internal readonly List<string> Warnings = new List<string>();
        internal readonly List<object> CatalogErrors = new List<object>();
        internal readonly List<string> IncompleteReasons = new List<string>();

        internal void CatalogError(string scope, string path, string code, string reason)
        {
            if (string.IsNullOrWhiteSpace(reason)) reason = code;
            CatalogErrors.Add(new { scope, path, code, reason });
            IncompleteReasons.Add(scope + " " + path + " (" + code + "): " + reason);
        }

        internal IEnumerable<Block> In(string collection) => Blocks.Where(b => b.Collection == collection);
        internal object Describe() => new {
            name = Name, cpu_name = Name, device_name = DeviceName, plc_name = SoftwareName, qualified_name = QualifiedName,
            warnings = Warnings, catalog_errors = CatalogErrors, incomplete_reasons = IncompleteReasons,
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
        // Null on legacy receipts only. An explicitly empty path is a known top-level item.
        public string[] folder_path { get; set; }
        public string name { get; set; }
        public string modified_utc { get; set; }
        public string sha256 { get; set; }
    }

    internal sealed class CaptureInfo
    {
        public bool complete { get; }
        public bool preview_only { get; }
        public bool save_state_known { get; }
        public bool saved_revision_stable { get; }
        public List<object> catalog_errors { get; }
        public List<string> incomplete_reasons { get; }
        public string[] db_inventory { get; }
        public string[] tag_table_inventory { get; }
        public string[] udt_inventory { get; }

        // An isolated copy does not establish the source project's save state.
        internal static bool Preview(bool? modified) => modified != false;

        // Construct only after reading the sidecars and verifying the final snapshot.
        internal CaptureInfo(Receipt receipt, Cpu cpu)
        {
            var modified = receipt.project_after.is_modified;
            saved_revision_stable = true;
            save_state_known = modified.HasValue;
            preview_only = Preview(modified);
            catalog_errors = cpu.CatalogErrors;
            incomplete_reasons = new List<string>(cpu.IncompleteReasons);
            if (receipt.skipped_blocks.Count != 0) incomplete_reasons.Add("SKIPPED_BLOCKS");
            complete = receipt.skipped_blocks.Count == 0 && catalog_errors.Count == 0 && incomplete_reasons.Count == 0;
            string[] Names(string collection) => receipt.cache_index.Values
                .Where(entry => entry.collection == collection).Select(entry => entry.source_name).ToArray();
            db_inventory = Names("db");
            tag_table_inventory = Names("tag_tables");
            udt_inventory = Names("types");
        }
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
        public string qualified_name { get; set; }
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
        public CaptureInfo capture { get; set; }
        public Dictionary<string, CacheEntry> cache_index { get; set; } = new Dictionary<string, CacheEntry>(StringComparer.OrdinalIgnoreCase);
    }
}
