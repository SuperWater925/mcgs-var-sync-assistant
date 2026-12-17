// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using Row = System.Collections.Generic.Dictionary<string, object>;

namespace TiaOpennessCollector
{
    internal static partial class PoolChecks
    {
        private static Cpu FolderCpu(bool moved)
        {
            var empty = Array.Empty<object>();
            // The three nested items require Groups followed by a collection-specific alias.
            var db = new { Name = moved ? "Moved" : "SubB", Blocks = new[] { new ArrayDB { Name = "Nested" } }, Groups = empty };
            var tags = new { Name = "SubB", TagTables = new[] { new CatalogItem { Name = "Signals" } }, Groups = empty };
            var types = new { Name = "SubB", Types = new[] { new CatalogItem { Name = "Recipe" } }, Groups = empty };
            var unit = new {
                Name = "Unit1",
                BlockGroup = new { Name = "Unit blocks", Blocks = empty, Groups = new[] {
                    new { Name = "Sub1", Blocks = new[] { new ArrayDB { Name = "UnitDb" } }, Groups = empty }
                } },
                TagTableGroup = new { Name = "Unit tags", TagTables = empty, Groups = empty },
                TypeGroup = new { Name = "Unit types", Types = empty, Groups = empty }
            };
            var software = new {
                Name = "PLC", Units = new[] { unit },
                BlockGroup = new { Name = "Program blocks", Blocks = new[] { new ArrayDB { Name = "Top" } },
                    Groups = new[] { new { Name = "GroupA", Blocks = empty, UserGroups = new[] { db } } } },
                TagTableGroup = new { Name = "PLC tags", TagTables = empty,
                    Groups = new[] { new { Name = "GroupA", TagTables = empty, TagTableGroups = new[] { tags } } } },
                TypeGroup = new { Name = "PLC types", Types = empty,
                    Groups = new[] { new { Name = "GroupA", Types = empty, TypeGroups = new[] { types } } } }
            };
            return new Cpu { Name = software.Name, PlcName = software.Name, DeviceName = "Station", Software = software };
        }

        private static void FolderChecks(Action<string> emit = null)
        {
            var lines = new List<string>();
            var inventories = new[] {
                (Collection: "db", Key: "db_inventory", Names: new[] { "Top", "Nested", "UnitDb" }),
                (Collection: "tag_tables", Key: "tag_table_inventory", Names: new[] { "Signals" }),
                (Collection: "types", Key: "udt_inventory", Names: new[] { "Recipe" })
            };
            void CheckRow(Row row, string name, bool moved)
            {
                string[] path = name switch {
                    "Top" => Array.Empty<string>(),
                    "UnitDb" => new[] { "Sub1" },
                    "Nested" when moved => new[] { "GroupA", "Moved" },
                    _ => new[] { "GroupA", "SubB" }
                };
                Check((string)row["source_name"] == name && (string)row["name"] == name &&
                    (string)row["unit_name"] == (name == "UnitDb" ? "Unit1" : null) &&
                    row["folder_path"] is IList folders && folders.Cast<string>().SequenceEqual(path),
                    "Incorrect folder or unit for " + name + ": " + Json.Codec.Serialize(row));
            }
            Row Response(string json, string command, string id, long elapsed)
            {
                string line = Daemon.CaptureResponse(json, command, id, command == "export", 0, elapsed);
                var result = Json.Codec.Deserialize<Row>(line);
                Check(!line.Contains("\n") && !line.Contains("\r") && result["ok"] is true &&
                    (string)result["schema"] == Json.Schema && (string)result["command"] == command &&
                    (string)result["id"] == id, "Invalid daemon response for " + id);
                lines.Add(line);
                return result;
            }

            var folder = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), Guid.NewGuid().ToString("N")));
            try
            {
                var project = new FileInfo(Path.Combine(folder.CreateSubdirectory("source").FullName, "folders.ap20"));
                File.WriteAllText(project.FullName, "offline", Json.Utf8);
                string root = folder.CreateSubdirectory("cache").FullName;
                string receipt = Path.Combine(root, ExportReceipt);
                var options = Options.Parse(new[] { "export", "--project", project.FullName, "--out-dir", root });
                using (var session = new TiaSessionClient(new AssemblyLoader(options.Release, root, false), options))
                {
                    session.Connect(new[] { new FakeProcess { Path = project, ProjectPath = project } }, false);
                    var watch = Stopwatch.StartNew();
                    var cpu = FolderCpu(false);
                    session.ReadInventory(cpu);
                    var inspect = Json.Codec.Serialize(new { ok = true, schema = Json.Schema, command = "inspect",
                        access_mode = session.AccessMode, project = session.InspectSnapshot(),
                        cpus = new[] { cpu.Describe() }, elapsed_ms = watch.ElapsedMilliseconds });
                    var result = Response(inspect, "inspect", "inspect", watch.ElapsedMilliseconds);
                    var description = ((IList)result["cpus"]).Cast<Row>().Single();
                    Check(cpu.CatalogErrors.Count == 0, "Incomplete folder inspection.");
                    foreach (var group in inventories)
                    {
                        var rows = ((IList)description[group.Key]).Cast<Row>().ToDictionary(r => (string)r["source_name"]);
                        Check(rows.Count == group.Names.Length, "Unexpected inventory size for " + group.Key);
                        foreach (string name in group.Names) CheckRow(rows[name], name, false);
                    }

                    void Export(string id, int exported, bool moved = false)
                    {
                        Check(session.RefreshForReuse(), "Stale folder session.");
                        watch.Restart();
                        string json = IncrementalExporter.Run(session, FolderCpu(moved), options, watch);
                        Check(File.ReadAllText(receipt, Json.Utf8) == json, id + " differs from the disk receipt.");
                        var response = Response(json, "export", id, watch.ElapsedMilliseconds);
                        var index = (Row)response["cache_index"];
                        Check(((Row)response["capture"])["complete"] is true && index.Count == 5 &&
                            (int)response["exported_count"] == exported && (int)response["reused_count"] == 5 - exported &&
                            (int)response["removed_count"] == 0, "Unexpected folder cache counts for " + id);
                        foreach (var group in inventories)
                            foreach (string name in group.Names)
                            {
                                string rel = group.Collection + "/" + name + ".xml";
                                var row = (Row)index[rel];
                                Check((string)row["collection"] == group.Collection && File.Exists(Path.Combine(root, rel)),
                                    id + " missing " + rel);
                                CheckRow(row, name, moved);
                            }
                    }

                    Export("first", 5);
                    Export("warm", 0);
                    Export("moved", 1, true);

                    // Simulate an older receipt while retaining every timestamp, digest and XML.
                    var legacy = Json.Codec.Deserialize<Row>(File.ReadAllText(receipt, Json.Utf8));
                    foreach (Row row in ((Row)legacy["cache_index"]).Values)
                        Check(row.Remove("folder_path"), "Missing folder metadata before downgrade.");
                    File.WriteAllText(receipt, Json.Codec.Serialize(legacy), Json.Utf8);
                    Export("legacy", 5, true);

                    if (emit == null)
                    {
                        // A separate bare index may mix old and new entries. Neither
                        // missing nor null is equivalent to an explicit top-level [].
                        var bare = (Row)Json.Codec.Deserialize<Row>(File.ReadAllText(receipt, Json.Utf8))["cache_index"];
                        ((Row)bare["db/Top.xml"]).Remove("folder_path");
                        ((Row)bare["db/UnitDb.xml"])["folder_path"] = null;
                        ((Row)bare["types/Recipe.xml"])["folder_path"] = new[] { "groupa", "SubB" };
                        options.CacheIndex = Path.Combine(folder.FullName, "index.json");
                        File.WriteAllText(options.CacheIndex, Json.Codec.Serialize(bare), Json.Utf8);
                        Export("mixed-index", 3, true);
                    }
                }
            }
            finally { folder.Delete(true); }
            if (emit != null) lines.ForEach(emit);
        }
    }
}
