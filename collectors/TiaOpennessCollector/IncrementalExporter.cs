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
                    if (root.TryGetValue("project", out var p) && p is Dictionary<string, object> project &&
                        project.TryGetValue("path", out var source) && !Paths.Equals(source as string, receipt.project.path))
                        sameSource = false;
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
            if (before.is_modified)
                throw new CollectorException("PROJECT_UNSAVED", "An unsaved project cannot supply a stable export.");
            session.ReadInventory(cpu);
            var receipt = new Receipt { project = before, project_before = before, access_mode = session.AccessMode,
                raw_root = options.OutDir, cpu_name = cpu.Name };
            return Collect(cpu, options, receipt, watch, () => TiaSessionClient.ReadTags(cpu),
                () => TiaSessionClient.ReadTechnology(cpu), session.Snapshot);
        }

        internal static string Collect(Cpu cpu, Options options, Receipt receipt, Stopwatch watch,
            Func<object> tags, Func<object> technology, Func<ProjectInfo> snapshot)
        {
            string root = options.OutDir;
            Isolation.RejectLinks(root);
            Directory.CreateDirectory(root);
            using (var guard = new FileStream(Path.Combine(root, ".collector.lock"), FileMode.CreateNew,
                FileAccess.Write, FileShare.None, 1, FileOptions.DeleteOnClose))
            using (var batch = new OutputBatch(root))
            {
                foreach (string dir in Collections)
                {
                    string path = Path.Combine(root, dir);
                    Isolation.RejectLinks(path);
                    Directory.CreateDirectory(path);
                    if (Directory.EnumerateDirectories(path).Any())
                        throw new CollectorException("UNMANAGED_CACHE", "Nested collection directory: " + path);
                }
                string previous = Path.Combine(root, ReceiptName);
                var owned = ReadIndex(previous, receipt, out bool sameSource);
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
                    string digest;
                    if (!options.ForceFull && sameSource && block.Modified != null &&
                        cache.TryGetValue(rel, out var old) && old.collection == block.Collection && old.name == block.Name &&
                        old.modified_utc == block.Modified && File.Exists(existing) &&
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
                            throw new CollectorException("EXPORT_FAILED", block.Name + ": " + ex.GetBaseException().Message, ex);
                        }
                        receipt.exported_count++;
                    }
                    receipt.cache_index.Add(rel, new CacheEntry { collection = block.Collection, name = block.Name,
                        modified_utc = block.Modified, sha256 = digest });
                }

                foreach (string dir in Collections)
                    foreach (string file in Directory.EnumerateFiles(Path.Combine(root, dir), "*.xml"))
                    {
                        string rel = dir + "/" + Path.GetFileName(file);
                        if (receipt.cache_index.ContainsKey(rel)) continue;
                        if (!owned.ContainsKey(rel) && !cache.ContainsKey(rel))
                            throw new CollectorException("UNMANAGED_CACHE", "Unrecognized XML: " + rel);
                        batch.Remove(rel);
                        receipt.removed_count++;
                    }

                File.WriteAllText(batch.Stage("tag_attributes.json"), Json.Codec.Serialize(tags()), Json.Utf8);
                File.WriteAllText(batch.Stage("technology/typed_inventory.json"), Json.Codec.Serialize(technology()), Json.Utf8);
                var after = snapshot();
                receipt.project_after = after;
                if (receipt.project_before.saved_last_modified_utc != after.saved_last_modified_utc ||
                    receipt.project_before.is_modified != after.is_modified)
                    throw new CollectorException("PROJECT_CHANGED", "Project revision changed during export.");
                receipt.capture = new {
                    saved_revision_stable = true,
                    db_inventory = cpu.In("db").Select(b => b.Name).ToArray(),
                    tag_table_inventory = cpu.In("tag_tables").Select(b => b.Name).ToArray(),
                    udt_inventory = cpu.In("types").Select(b => b.Name).ToArray()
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
