using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text.RegularExpressions;
using System.Xml;

namespace TiaOpennessCollector
{
    internal static class IncrementalExporter
    {
        private const string ReceiptName = "collector_receipt.json";
        private static readonly string[] Collections = { "db", "tag_tables", "types", "technology" };
        private static readonly StringComparer Paths = StringComparer.OrdinalIgnoreCase;

        private static string Digest(Stream input)
        {
            using (var sha = SHA256.Create())
                return BitConverter.ToString(sha.ComputeHash(input)).Replace("-", "").ToLowerInvariant();
        }

        private static string FileHash(string path)
        {
            using (var input = File.OpenRead(path)) return Digest(input);
        }

        private static string RelativePath(Block block)
        {
            string name = block.Name;
            string safe = string.Concat(name.Select(c => Path.GetInvalidFileNameChars().Contains(c) ? '_' : c)).TrimEnd(' ', '.');
            if (name != safe || safe.Length > 84 ||
                Regex.IsMatch(safe, @"^(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])($|\.)", RegexOptions.IgnoreCase))
            {
                using (var bytes = new MemoryStream(Json.Utf8.GetBytes(name)))
                    safe = "_" + safe.Substring(0, Math.Min(safe.Length, 60)) + "_" + Digest(bytes).Substring(0, 16);
            }
            return block.Collection + "/" + safe + ".xml";
        }

        // Accept both the v1 receipt and the bare cache_index object. Never derive
        // filesystem targets from untrusted JSON keys; look them up by generated names.
        private static Dictionary<string, CacheEntry> ReadIndex(string path, Receipt receipt, out bool sameSource)
        {
            sameSource = true;
            var index = new Dictionary<string, CacheEntry>(Paths);
            if (path == null || !File.Exists(path)) return index;
            try
            {
                var root = Json.Codec.Deserialize<Dictionary<string, object>>(File.ReadAllText(path, Json.Utf8));
                if (root.TryGetValue("cache_index", out var inner))
                {
                    if (root.TryGetValue("cpu_name", out var cpu) && !Paths.Equals(cpu as string, receipt.cpu_name))
                        sameSource = false;
                    if (root.TryGetValue("device_name", out var device) && !Paths.Equals(device as string, receipt.device_name))
                        sameSource = false;
                    if (root.TryGetValue("project", out var p) && p is Dictionary<string, object> project)
                    {
                        if (project.TryGetValue("path", out var source) && !Paths.Equals(source as string, receipt.project.path))
                            sameSource = false;
                        if (project.TryGetValue("is_modified", out var dirty) && dirty is true) sameSource = false;
                    }
                    root = (Dictionary<string, object>)inner;
                }
                foreach (var row in root)
                {
                    var entry = Json.Codec.ConvertToType<CacheEntry>(row.Value);
                    if (entry == null || string.IsNullOrEmpty(entry.name) || string.IsNullOrEmpty(entry.collection))
                        throw new InvalidDataException("Invalid cache entry " + row.Key);
                    index.Add(row.Key.Replace('\\', '/'), entry);
                }
                return index;
            }
            catch (Exception ex) { throw new CollectorException("INVALID_CACHE_INDEX", path + ": " + ex.Message, ex); }
        }

        private static void ValidateXml(string path)
        {
            var settings = new XmlReaderSettings { DtdProcessing = DtdProcessing.Prohibit, XmlResolver = null };
            using (var reader = XmlReader.Create(path, settings))
            {
                if (reader.MoveToContent() != XmlNodeType.Element) throw new InvalidDataException("Empty XML: " + path);
                while (reader.Read()) { }
            }
        }

        internal static string Run(TiaSessionClient session, Cpu cpu, Options options, Stopwatch watch)
        {
            var before = session.Snapshot();
            if (before.is_modified == true && !options.AllowUnsaved)
                throw new CollectorException("PROJECT_UNSAVED", "An unsaved project cannot supply a stable export.");
            session.ReadInventory(cpu);
            var receipt = new Receipt { project = before, project_before = before, access_mode = session.AccessMode,
                raw_root = options.OutDir, cpu_name = cpu.Name, device_name = cpu.DeviceName, plc_name = cpu.PlcName ?? cpu.Name };
            receipt.warnings.AddRange(cpu.Warnings);
            if (before.is_modified == true) receipt.warnings.Add("Unsaved changes: preview only. Cache reuse disabled.");
            if (!before.is_modified.HasValue) receipt.warnings.Add("IsModified is unavailable in this API.");
            ProjectInfo Snapshot()
            {
                var state = session.Snapshot();
                if (session.BackgroundActivity) receipt.warnings.Add("PEData changed without a change to the project or save clock.");
                return state;
            }
            return Collect(cpu, options, receipt, watch, () => TiaSessionClient.ReadTags(cpu,
                new HashSet<string>(receipt.cache_index.Values.Where(e => e.collection == "tag_tables").Select(e => e.name))),
                () => TiaSessionClient.ReadTechnology(cpu), Snapshot);
        }

        internal static string Collect(Cpu cpu, Options options, Receipt receipt, Stopwatch watch,
            Func<object> tags, Func<object> technology, Func<ProjectInfo> snapshot)
        {
            string root = options.OutDir;
            Directory.CreateDirectory(root);
            var lockPath = Path.Combine(root, ".collector.lock");
            Isolation.RequireChild(root, lockPath);
            using (var guard = new FileStream(lockPath, FileMode.OpenOrCreate,
                FileAccess.Write, FileShare.None, 1, FileOptions.DeleteOnClose))
            using (var batch = new OutputBatch(root))
            {
                foreach (string dir in Collections)
                {
                    string path = Path.Combine(root, dir);
                    Isolation.RequireChild(root, path);
                    Directory.CreateDirectory(path);
                }
                string previous = Path.Combine(root, ReceiptName);
                Isolation.RequireChild(root, previous);
                bool sameSource = false;
                Dictionary<string, CacheEntry> owned;
                try { owned = ReadIndex(previous, receipt, out sameSource); }
                catch (CollectorException ex) when (options.ForceFull && ex.Code == "INVALID_CACHE_INDEX")
                {
                    owned = new Dictionary<string, CacheEntry>(Paths);
                    receipt.warnings.Add("Ignoring the damaged cache index during full export.");
                }
                var cache = owned;
                if (!options.ForceFull && options.CacheIndex != null && !Paths.Equals(options.CacheIndex, previous))
                {
                    cache = ReadIndex(options.CacheIndex, receipt, out bool matches);
                    sameSource &= matches;
                }
                foreach (var block in cpu.Blocks)
                {
                    string rel = RelativePath(block);
                    if (receipt.cache_index.ContainsKey(rel)) throw new CollectorException("NAME_COLLISION", rel);
                    string existing = Path.Combine(root, rel);
                    Isolation.RequireChild(root, existing);
                    string digest;
                    if (!options.ForceFull && receipt.project_before.is_modified != true && sameSource && block.Modified != null &&
                        cache.TryGetValue(rel, out var old) && old.collection == block.Collection && old.name == block.Name &&
                        old.unit_name == block.Unit && old.modified_utc == block.Modified && File.Exists(existing) &&
                        Paths.Equals(old.sha256, digest = FileHash(existing)))
                    {
                        receipt.reused_count++;
                    }
                    else
                    {
                        string staged = batch.Stage(rel);
                        try
                        {
                            block.Export(new FileInfo(staged));
                            ValidateXml(staged);
                            digest = FileHash(staged);
                        }
                        catch (Exception ex)
                        {
                            var reason = ex.GetBaseException();
                            var error = new CollectorException("EXPORT_FAILED", block.Name + ": " + reason.Message, ex);
                            // Local storage failures or a disconnected session are not block-specific.
                            if ((reason is IOException && !(reason is FileNotFoundException)) ||
                                SessionPool<TiaSessionClient>.ConnectionLost(error)) throw error;
                            batch.Discard(rel);
                            receipt.skipped_blocks.Add(new { collection = block.Collection, name = block.Name,
                                unit_name = block.Unit, kind = block.Kind, reason = reason.Message });
                            receipt.warnings.Add("Skipped " + block.Collection + "/" + error.Message);
                            continue;
                        }
                        receipt.exported_count++;
                    }
                    receipt.cache_index.Add(rel, new CacheEntry { collection = block.Collection, name = block.Name,
                        source_name = block.SourceName ?? block.Name, unit_name = block.Unit,
                        modified_utc = block.Modified, sha256 = digest });
                }

                foreach (string dir in Collections)
                    foreach (string file in Directory.EnumerateFiles(Path.Combine(root, dir), "*.xml"))
                    {
                        string rel = dir + "/" + Path.GetFileName(file);
                        if (receipt.cache_index.ContainsKey(rel)) continue;
                        bool unknown = !owned.ContainsKey(rel) && !cache.ContainsKey(rel);
                        if (unknown && !options.ForceFull)
                            throw new CollectorException("UNMANAGED_CACHE", "Unrecognized XML: " + rel);
                        if (unknown) receipt.warnings.Add("Unindexed XML retained under .recovered-*: " + rel);
                        batch.Remove(rel, preserve: unknown);
                        receipt.removed_count++;
                    }

                File.WriteAllText(batch.Stage("tag_attributes.json"), Json.Codec.Serialize(tags()), Json.Utf8);
                File.WriteAllText(batch.Stage("technology/typed_inventory.json"), Json.Codec.Serialize(technology()), Json.Utf8);
                var after = snapshot();
                receipt.project_after = after;
                if (receipt.project_before.saved_last_modified_utc != after.saved_last_modified_utc ||
                    receipt.project_before.is_modified != after.is_modified)
                    throw new CollectorException("PROJECT_CHANGED", "Project revision changed during export.");
                string[] Names(string collection) => receipt.cache_index.Values
                    .Where(entry => entry.collection == collection).Select(entry => entry.source_name).ToArray();
                receipt.capture = new {
                    // The saved revision clock did not move. A dirty working
                    // tree is still preview-only and must never seed reuse.
                    saved_revision_stable = true,
                    preview_only = after.is_modified == true,
                    complete = receipt.skipped_blocks.Count == 0,
                    db_inventory = Names("db"), tag_table_inventory = Names("tag_tables"), udt_inventory = Names("types")
                };
                receipt.elapsed_ms = watch.ElapsedMilliseconds;
                string json = Json.Codec.Serialize(receipt);
                File.WriteAllText(batch.Stage(ReceiptName), json, Json.Utf8);
                batch.Commit();
                return json;
            }
        }
    }
}
