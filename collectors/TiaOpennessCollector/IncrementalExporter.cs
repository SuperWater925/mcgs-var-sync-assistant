using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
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
                    if (root.TryGetValue("qualified_name", out var qualified) && !Paths.Equals(qualified as string, receipt.qualified_name))
                        sameSource = false;
                    if (root.TryGetValue("capture", out var capture) && capture is Dictionary<string, object> flags &&
                        (!flags.TryGetValue("complete", out var complete) || !(complete is true) ||
                         !flags.TryGetValue("preview_only", out var preview) || !(preview is false) ||
                         !flags.TryGetValue("saved_revision_stable", out var stable) || !(stable is true)))
                        sameSource = false;
                    if (root.TryGetValue("project", out var p) && p is Dictionary<string, object> project)
                    {
                        if (project.TryGetValue("path", out var source) && !Paths.Equals(source as string, receipt.project.path))
                            sameSource = false;
                        if (!project.TryGetValue("is_modified", out var dirty) || !(dirty is false)) sameSource = false;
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

        // Never infer a block-specific skip from a path, inner error or substring.
        private static bool CanSkip(Block block, Exception error)
        {
            while (error is TargetInvocationException && error.InnerException != null)
                error = error.InnerException;
            if (block.Collection != "db" || error.InnerException != null ||
                error.GetType().FullName != "Siemens.Engineering.EngineeringTargetInvocationException")
                return false;
            switch (error.Message.Trim().TrimEnd('.', '。').ToLowerInvariant())
            {
                case "protected block":
                case "know-how protected block":
                case "block is know-how protected":
                case "inconsistent block":
                case "block is inconsistent":
                case "块受专有技术保护":
                case "块不一致":
                    return true;
                default:
                    return false;
            }
        }

        internal static string Run(TiaSessionClient session, Cpu cpu, Options options, Stopwatch watch)
        {
            var before = session.Snapshot();
            if (before.is_modified == true && !options.AllowUnsaved)
                throw new CollectorException("PROJECT_UNSAVED", "An unsaved project cannot supply a stable export.");
            session.ReadInventory(cpu);
            var receipt = new Receipt { project = before, project_before = before, access_mode = session.AccessMode,
                raw_root = options.OutDir, cpu_name = cpu.Name, device_name = cpu.DeviceName,
                plc_name = cpu.SoftwareName, qualified_name = cpu.QualifiedName };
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
                }
                string previous = Path.Combine(root, ReceiptName);
                Isolation.RequireChild(root, previous);
                bool preview = CaptureInfo.Preview(receipt.project_before.is_modified);
                if (preview)
                    receipt.warnings.Add(receipt.project_before.is_modified.HasValue
                        ? "Unsaved changes: preview only. Cache reuse disabled."
                        : "IsModified is unavailable: preview only. Cache reuse disabled.");
                bool isolated = preview || cpu.CatalogErrors.Count != 0 || cpu.IncompleteReasons.Count != 0;
                bool sameSource = false;
                var owned = new Dictionary<string, CacheEntry>(Paths);
                if (!isolated)
                {
                    try { owned = ReadIndex(previous, receipt, out sameSource); }
                    catch (CollectorException ex) when (options.ForceFull && ex.Code == "INVALID_CACHE_INDEX")
                    {
                        receipt.warnings.Add("Ignoring the damaged cache index during full export.");
                    }
                }
                var cache = owned;
                if (!isolated && !options.ForceFull && options.CacheIndex != null && !Paths.Equals(options.CacheIndex, previous))
                {
                    cache = ReadIndex(options.CacheIndex, receipt, out bool matches);
                    sameSource &= matches;
                }
                var reused = new List<string>();
                foreach (var block in cpu.Blocks)
                {
                    string rel = RelativePath(block);
                    if (receipt.cache_index.ContainsKey(rel)) throw new CollectorException("NAME_COLLISION", rel);
                    string existing = Path.Combine(root, rel);
                    Isolation.RequireChild(root, existing);
                    string digest;
                    if (!isolated && !options.ForceFull && sameSource && block.Modified != null &&
                        cache.TryGetValue(rel, out var old) && old.collection == block.Collection && old.name == block.Name &&
                        old.unit_name == block.Unit && old.folder_path != null &&
                        old.folder_path.SequenceEqual(block.FolderPath, StringComparer.Ordinal) &&
                        old.modified_utc == block.Modified && File.Exists(existing) &&
                        Paths.Equals(old.sha256, digest = FileHash(existing)))
                    {
                        reused.Add(rel);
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
                            var code = TiaSessionClient.AccessDenied(ex) ? "TIA_ACCESS_DENIED" : "EXPORT_FAILED";
                            var error = new CollectorException(code, block.Name + ": " + reason.Message, ex);
                            if (code != "EXPORT_FAILED" || !CanSkip(block, ex)) throw error;
                            batch.Discard(rel);
                            receipt.skipped_blocks.Add(new { collection = block.Collection, name = block.Name,
                                unit_name = block.Unit, folder_path = block.FolderPath, kind = block.Kind, reason = reason.Message });
                            receipt.warnings.Add("Skipped " + block.Collection + "/" + error.Message);
                            continue;
                        }
                        receipt.exported_count++;
                    }
                    receipt.cache_index.Add(rel, new CacheEntry { collection = block.Collection, name = block.Name,
                        source_name = block.SourceName ?? block.Name, unit_name = block.Unit, folder_path = block.FolderPath,
                        modified_utc = block.Modified, sha256 = digest });
                }

                File.WriteAllText(batch.Stage("tag_attributes.json"), Json.Codec.Serialize(tags()), Json.Utf8);
                File.WriteAllText(batch.Stage("technology/typed_inventory.json"), Json.Codec.Serialize(technology()), Json.Utf8);
                var after = snapshot();
                receipt.project_after = after;
                if (receipt.project_before.saved_last_modified_utc != after.saved_last_modified_utc ||
                    receipt.project_before.is_modified != after.is_modified)
                    throw new CollectorException("PROJECT_CHANGED", "Project revision changed during export.");
                receipt.warnings.AddRange(cpu.Warnings);
                receipt.capture = new CaptureInfo(receipt, cpu);
                bool publish = receipt.capture.complete && receipt.capture.save_state_known && !receipt.capture.preview_only;
                if (!publish)
                {
                    // Late tag/technology errors and skipped exports can make
                    // an incremental capture partial after some XML was reused.
                    receipt.raw_root = Path.Combine(root, ".preview-" + Guid.NewGuid().ToString("N"));
                    foreach (string rel in reused)
                    {
                        string staged = batch.Stage(rel);
                        File.Copy(Path.Combine(root, rel), staged);
                        if (!Paths.Equals(FileHash(staged), receipt.cache_index[rel].sha256))
                            throw new CollectorException("CACHE_CHANGED", rel);
                    }
                }
                else
                {
                    foreach (string dir in Collections)
                    {
                        string directory = Directory.CreateDirectory(Path.Combine(root, dir)).FullName;
                        foreach (string file in Directory.EnumerateFiles(directory, "*.xml"))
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
                    }
                }
                receipt.elapsed_ms = watch.ElapsedMilliseconds;
                string json = Json.Codec.Serialize(receipt);
                File.WriteAllText(batch.Stage(ReceiptName), json, Json.Utf8);
                if (publish) batch.Commit();
                else batch.PublishPreview(receipt.raw_root, Collections);
                return json;
            }
        }
    }
}
