// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using JsonMap = System.Collections.Generic.Dictionary<string, object>;

namespace TiaOpennessCollector
{
    internal static partial class PoolChecks
    {
        // AssemblyLoader.Export uses dynamic dispatch. Keep the stand-ins accessible
        // to the loader and exercise the same export delegates as a real inventory.
        internal class CatalogItem
        {
            public string Name { get; set; }
            public object[] Tags { get; set; } = Array.Empty<object>();
            public DateTime ModifiedDate => new DateTime(2020, 1, 1).AddDays(Revision);
            internal int Revision { get; set; }
            public void Export(FileInfo file, object options) =>
                File.WriteAllText(file.FullName, "<item revision=\"" + Revision + "\" />");
        }

        internal sealed class ArrayDB : CatalogItem { }

        private sealed class CatalogUnit
        {
            public string Name { get; set; } = "Drive";
            internal Exception Failure { get; set; }
            internal object Group { get; set; } = new {
                Blocks = new[] { new ArrayDB { Name = "Axis" } }, Groups = Array.Empty<object>()
            };
            public object BlockGroup => Failure == null ? Group : throw Failure;
            public object TagTableGroup => new { TagTables = Array.Empty<object>(), Groups = Array.Empty<object>() };
            public object TypeGroup => new { Types = Array.Empty<object>(), Groups = Array.Empty<object>() };
        }

        private sealed class RestrictedTag
        {
            public string Name => "Start";
            public bool ExternalWritable => throw new UnauthorizedAccessException("Tag write flag denied");
        }

        private sealed class UnreadableTechnology
        {
            public string Name => throw new Siemens.Engineering.CatalogReadException("Technology name unavailable");
        }

        private sealed class PlcUnitProvider { }

        // No direct Units property. The only route to software units is GetService<T>().
        private sealed class ProviderOnlySoftware
        {
            public string Name => "PLC";
            public object BlockGroup => new {
                Blocks = new[] { new ArrayDB { Name = "Shared" } }, Groups = Array.Empty<object>()
            };
            public object TagTableGroup => new { TagTables = Array.Empty<object>(), Groups = Array.Empty<object>() };
            public object TypeGroup => new { Types = Array.Empty<object>(), Groups = Array.Empty<object>() };
            internal Type RequestedService { get; private set; }
            internal bool AllowAccess;

            public T GetService<T>()
            {
                RequestedService = typeof(T);
                if (AllowAccess) return (T)(object)new PlcUnitProvider();
                throw new UnauthorizedAccessException("Unit provider access denied");
            }
        }

        private static IEnumerable<object> InterruptedCatalog()
        {
            yield return new ArrayDB { Name = "First" };
            throw new InvalidOperationException("Block enumeration interrupted");
        }

        private static void CatalogChecks()
        {
            var folder = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), Guid.NewGuid().ToString("N")));
            try
            {
                var project = new FileInfo(Path.Combine(folder.CreateSubdirectory("source").FullName, "catalog.ap20"));
                File.WriteAllText(project.FullName, "offline");
                string root = folder.CreateSubdirectory("cache").FullName;
                var options = Options.Parse(new[] { "export", "--project", project.FullName, "--out-dir", root });
                var api = new AssemblyLoader(options.Release, root, false);
                var process = new FakeProcess { Path = project, ProjectPath = project };
                using (var session = new TiaSessionClient(api, options))
                {
                    session.Connect(new[] { process }, false);
                    var healthy = new ArrayDB { Name = "Status" };
                    var line = new CatalogUnit {
                        Name = "Line", Group = new { Blocks = new[] { healthy }, Groups = Array.Empty<object>() }
                    };
                    object Software(CatalogUnit drive, object tag = null, object technology = null) => new {
                        Name = "PLC", Units = new[] { line, drive },
                        BlockGroup = new { Blocks = Array.Empty<object>(), Groups = Array.Empty<object>() },
                        TagTableGroup = new { Groups = Array.Empty<object>(), TagTables = new[] {
                            new CatalogItem { Name = "Signals", Tags = new[] { tag ?? new { Name = "Start" } } }
                        } },
                        TypeGroup = new { Groups = Array.Empty<object>(), Types = new[] { new CatalogItem { Name = "Recipe" } } },
                        TechnologicalObjectGroup = new { Groups = Array.Empty<object>(),
                            TechnologicalObjects = new[] { technology ?? new { Name = "Motor" } } }
                    };

                    const string index = "collector_receipt.json";
                    var partialRoots = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    JsonMap Run(object software, string fault = null)
                    {
                        Check(session.RefreshForReuse(), "Catalog session went stale.");
                        var cpu = new Cpu { Name = "PLC", PlcName = "PLC", DeviceName = "Station", Software = software };
                        var json = IncrementalExporter.Run(session, cpu, options, Stopwatch.StartNew());
                        var receipt = (JsonMap)Json.Codec.DeserializeObject(json);
                        var capture = (JsonMap)receipt["capture"];
                        var errors = (IList)capture["catalog_errors"];
                        var reasons = (IList)capture["incomplete_reasons"];
                        string raw = (string)receipt["raw_root"];
                        Check(((IList)receipt["skipped_blocks"]).Count == 0, fault + " became an export skip.");
                        Check(File.ReadAllText(Path.Combine(raw, index)) == json, fault + " receipt differs from disk.");
                        Check(errors.Count == cpu.CatalogErrors.Count && cpu.IncompleteReasons.All(reasons.Contains),
                            fault + " lost catalog diagnostics during serialization.");
                        if (fault == null)
                        {
                            Check(capture["complete"] is true && errors.Count == 0 && reasons.Count == 0 &&
                                Isolation.SamePath(raw, root), "An intact catalog was marked incomplete: " + json);
                            return receipt;
                        }

                        Check(capture["complete"] is false && errors.Count > 0 && cpu.IncompleteReasons.Count > 0 &&
                            reasons.Cast<object>().All(r => !string.IsNullOrWhiteSpace(r as string)),
                            fault + " must produce structured catalog errors and reasons.");
                        Check(errors.Cast<JsonMap>().All(e => new[] { "scope", "path", "code", "reason" }
                            .All(k => e.TryGetValue(k, out var v) && !string.IsNullOrWhiteSpace(v as string))),
                            fault + " lacks a scope, path, code or reason.");
                        Isolation.RequireChild(root, raw);
                        Check(!Isolation.SamePath(raw, root) && partialRoots.Add(Isolation.Canonical(raw)) &&
                            (int)receipt["removed_count"] == 0,
                            fault + " replaced a snapshot or treated a gap as deletion.");
                        Check(((JsonMap)receipt["cache_index"]).Keys.All(rel => File.Exists(Path.Combine(raw, rel))) &&
                            File.Exists(Path.Combine(raw, "tag_attributes.json")) &&
                            File.Exists(Path.Combine(raw, "technology", "typed_inventory.json")),
                            fault + " returned a partial index without its own files.");
                        return receipt;
                    }

                    // The legacy tag has no optional access flags. Its valid table, both
                    // units and the UDT must all be present before injecting any fault.
                    var baseline = Run(Software(new CatalogUnit()));
                    Check((int)baseline["exported_count"] == 4 &&
                        new[] { "db/Axis.xml", "db/Status.xml", "tag_tables/Signals.xml", "types/Recipe.xml" }
                            .All(((JsonMap)baseline["cache_index"]).ContainsKey),
                        "Incomplete two-unit baseline.");
                    var saved = Directory.GetFiles(root, "*", SearchOption.AllDirectories)
                        .ToDictionary(path => path, File.ReadAllBytes);

                    // Exercise AssemblyLoader.UnitProvider and the reflection-wrapped
                    // exception without loading an installed Openness API.
                    var providerField = typeof(AssemblyLoader).GetField("getUnitProvider",
                        BindingFlags.Instance | BindingFlags.NonPublic)
                        ?? throw new MissingFieldException(nameof(AssemblyLoader), "getUnitProvider");
                    var previous = providerField.GetValue(api);
                    try
                    {
                        var software = new ProviderOnlySoftware();
                        var service = typeof(ProviderOnlySoftware).GetMethod(nameof(ProviderOnlySoftware.GetService));
                        providerField.SetValue(api, AssemblyLoader.BindUnitProvider(service, typeof(PlcUnitProvider)));
                        var denied = Run(software, "denied unit provider");
                        Check(software.RequestedService == typeof(PlcUnitProvider), "Skipped the PlcUnitProvider service lookup.");
                        var errors = (IList)((JsonMap)denied["capture"])["catalog_errors"];
                        Check(errors.Count == 1 && errors[0] is JsonMap error &&
                            (string)error["scope"] == "software_units" &&
                            (string)error["path"] == "Station/PLC/PlcUnitProvider" &&
                            (string)error["code"] == "TIA_ACCESS_DENIED" &&
                            ((string)error["reason"]).Contains("Unit provider access denied"),
                            "Provider denial was misclassified: " + Json.Codec.Serialize(errors));
                        var files = (JsonMap)denied["cache_index"];
                        Check(files.Count == 1 && files.ContainsKey("db/Shared.xml") &&
                            !File.Exists(Path.Combine(root, "db", "Shared.xml")),
                            "Provider failure mixed accessible root blocks with the baseline.");
                        Check(saved.All(p => File.Exists(p.Key) && File.ReadAllBytes(p.Key).SequenceEqual(p.Value)),
                            "Provider denial changed the complete XML, metadata or receipt.");
                        software.AllowAccess = true;
                        var missing = Run(software, "unit provider without any directory");
                        var gaps = (IList)((JsonMap)missing["capture"])["catalog_errors"];
                        Check(gaps.Cast<JsonMap>().Any(e => (string)e["code"] == "CATALOG_MISSING_MEMBER" &&
                            (string)e["path"] == "Station/PLC/PlcUnitProvider"),
                            "A provider with no unit directory was treated as a real empty directory.");
                        Check(saved.All(p => File.Exists(p.Key) && File.ReadAllBytes(p.Key).SequenceEqual(p.Value)),
                            "Missing unit directory changed the complete cache.");
                    }
                    finally { providerField.SetValue(api, previous); }

                    void Gap(string fault, CatalogUnit unit, string code, string member, string detail = null,
                        object tag = null, object technology = null)
                    {
                        var result = Run(Software(unit, tag, technology), fault);
                        var errors = (IList)((JsonMap)result["capture"])["catalog_errors"];
                        Check(errors.Cast<JsonMap>().Any(e => (string)e["code"] == code &&
                            ((string)e["path"]).Contains("/" + member) &&
                            (detail == null || ((string)e["reason"]).Contains(detail))),
                            fault + " lost its category, location or cause: " + Json.Codec.Serialize(errors));
                        var files = (JsonMap)result["cache_index"];
                        string raw = (string)result["raw_root"];
                        Check(files.ContainsKey("db/Status.xml") &&
                            File.ReadAllText(Path.Combine(raw, "db", "Status.xml")) == "<item revision=\"" + healthy.Revision + "\" />",
                            fault + " lost the current version of the healthy unit.");
                        if (unit.Failure != null)
                            Check(!files.ContainsKey("db/Axis.xml") && !File.Exists(Path.Combine(raw, "db", "Axis.xml")),
                                fault + " presented the old inaccessible unit as newly captured.");
                        Check(saved.All(p => File.Exists(p.Key) && File.ReadAllBytes(p.Key).SequenceEqual(p.Value)),
                            fault + " modified the complete XML, metadata or receipt.");
                        Check(!File.Exists(Path.Combine(root, "db", "First.xml")), fault + " leaked a staged block.");
                    }

                    Gap("denied unit", new CatalogUnit { Failure = new UnauthorizedAccessException("Drive access denied") },
                        "TIA_ACCESS_DENIED", "BlockGroup", "Drive access denied");
                    Gap("vendor getter", new CatalogUnit { Failure = new Siemens.Engineering.CatalogReadException("Drive unavailable") },
                        "CATALOG_READ_FAILED", "BlockGroup", "Drive unavailable");
                    Gap("null block group", new CatalogUnit { Group = null }, "CATALOG_NULL_ITEM", "BlockGroup");
                    Gap("missing block collection", new CatalogUnit { Group = new { Groups = Array.Empty<object>() } },
                        "CATALOG_MISSING_MEMBER", "Blocks");
                    Gap("invalid block collection", new CatalogUnit {
                        Group = new { Blocks = "unavailable", Groups = Array.Empty<object>() }
                    }, "CATALOG_READ_FAILED", "Blocks");
                    Gap("interrupted enumeration", new CatalogUnit {
                        Group = new { Blocks = InterruptedCatalog(), Groups = Array.Empty<object>() }
                    }, "CATALOG_ENUMERATION_FAILED", "Blocks", "Block enumeration interrupted");
                    Gap("missing unit name", new CatalogUnit { Name = null }, "CATALOG_MISSING_NAME", "Name");
                    Gap("unnamed child folder", new CatalogUnit {
                        Group = new { Blocks = Array.Empty<object>(), UserGroups = new[] {
                            new { Name = " ", Blocks = new[] { new ArrayDB { Name = "Axis" } } }
                        } }
                    }, "CATALOG_MISSING_NAME", "UserGroups");
                    Gap("missing block name", new CatalogUnit {
                        Group = new { Blocks = new[] { new ArrayDB() }, Groups = Array.Empty<object>() }
                    }, "CATALOG_MISSING_NAME", "Name");

                    // Late failures occur after staging a changed XML and discovering
                    // that Axis is absent. Neither change may reach the baseline.
                    healthy.Revision++;
                    var empty = new CatalogUnit { Group = new { Blocks = Array.Empty<object>(), Groups = Array.Empty<object>() } };
                    Gap("tag attribute", empty, "TIA_ACCESS_DENIED", "ExternalWritable", "Tag write flag denied",
                        tag: new RestrictedTag());
                    Gap("missing tag name", empty, "CATALOG_MISSING_NAME", "Name", tag: new object());
                    Gap("technology getter", empty, "CATALOG_READ_FAILED", "Name", "Technology name unavailable",
                        technology: new UnreadableTechnology());

                    // Without optional unit or technology APIs, real empty groups
                    // remain authoritative. A subsequent good capture can remove XML.
                    var cleared = Run(new {
                        Name = "PLC", BlockGroup = empty.BlockGroup, TagTableGroup = empty.TagTableGroup,
                        TypeGroup = empty.TypeGroup
                    });
                    Check((int)cleared["removed_count"] == 4 && ((JsonMap)cleared["cache_index"]).Count == 0 &&
                        !File.Exists(Path.Combine(root, "db", "Axis.xml")), "Real empty catalog did not replace the old one.");
                }
            }
            finally { folder.Delete(true); }
        }
    }
}

namespace Siemens.Engineering
{
    // Exercises the vendor namespace branch without requiring the Openness assemblies.
    internal sealed class CatalogReadException : Exception
    {
        internal CatalogReadException(string message) : base(message) { }
    }
}
