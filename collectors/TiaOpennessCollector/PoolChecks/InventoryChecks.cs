using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using JsonMap = System.Collections.Generic.Dictionary<string, object>;

namespace TiaOpennessCollector
{
    internal static partial class PoolChecks
    {
        private sealed class GlobalDB
        {
            public string Name { get; set; }
            public int Number => 17;
        }

        private static object Station(string station, params string[] plcs)
        {
            var empty = Array.Empty<object>();
            return new {
                Name = station, DeviceItems = plcs.Select(plc => new {
                    Name = plc, Units = empty,
                    BlockGroup = new { Blocks = empty, Groups = empty },
                    TagTableGroup = new { TagTables = empty, Groups = empty },
                    TypeGroup = new { Types = empty, Groups = empty },
                    TechnologicalObjectGroup = new { TechnologicalObjects = empty, Groups = empty }
                }).ToArray()
            };
        }

        private static void MultiStationInventory()
        {
            var empty = Array.Empty<object>();
            var first = Station("Line-A", "驱动-02");
            var project = new {
                Name = "Project", Devices = new[] { first }, Groups = empty,
                DeviceGroups = new[] { new { Name = "Cell", Groups = empty, Devices = new[] { Station("Line-B", "驱动-02") } } },
                UngroupedDevicesGroup = new { Name = "Ungrouped", Groups = empty, Devices = new[] {
                    Station("Line-C", "--Unit-C"), first, Station("Line-D", "CPU_1", "CPU_2"), Station(null, "Solo")
                } }
            };
            var cpus = TiaSessionClient.FindCpus(project, item => item);
            Check(cpus.Select(c => c.Name).SequenceEqual(new[] {
                "Line-A/驱动-02", "Line-B/驱动-02", "--Unit-C", "CPU_1", "CPU_2", "Solo"
            }), "Station name qualification changed a unique PLC or lost a duplicate.");
            Check(cpus.All(c => !c.DiscoveryIncomplete && c.CatalogErrors.Count == 0 && c.IncompleteReasons.Count == 0),
                "A complete device tree with grouped, ungrouped or unnamed stations was marked incomplete.");
            Expect("CPU_AMBIGUOUS", () => Program.SelectCpu(cpus, "驱动-02"));
            Expect("CPU_AMBIGUOUS", () => Program.SelectCpu(cpus, "line-d"));
            Expect("CPU_AMBIGUOUS", () => Program.SelectCpu(cpus, null));
            Expect("CPU_NOT_FOUND", () => Program.SelectCpu(cpus, "/Solo"));
            Expect("CPU_NOT_FOUND", () => Program.SelectCpu(cpus, "missing"));
            Check(Program.SelectCpu(cpus.Take(1), null) == cpus[0], "Auto-select single CPU.");
            CpuIdentityExports(cpus);

            object Unit(string name) => new {
                Name = name,
                TagTableGroup = new { Groups = empty, TagTables = new[] { new { Name = "Table", Tags = new object[] {
                    new { Name = "Input" }, new { Name = "Input", ExternalWritable = false },
                    new { Name = "Motor", ExternalAccessible = true, ExternalVisible = false } } } } },
                TypeGroup = new { Types = empty, Groups = empty },
                BlockGroup = new { Blocks = empty, Groups = empty, SystemBlockGroups = new[] {
                    new { Groups = empty, Blocks = new[] { new GlobalDB { Name = "Axis" } } }
                } }
            };
            var cpu = cpus[0];
            cpu.Software = new {
                Units = new[] { Unit("Motion"), Unit("Feeder") },
                BlockGroup = new { Blocks = empty, Groups = empty },
                TagTableGroup = new { TagTables = empty, Groups = empty },
                TypeGroup = new { Types = empty, Groups = empty },
                SystemTagTableGroups = new[] { new { Groups = empty, TagTables = new[] { new { Name = "Legacy", Tags = empty } } } },
                SystemTypeGroups = new[] { new { Groups = empty, Types = new[] { new { Name = "Recipe" } } } },
                TechnologicalObjectGroup = new { Groups = empty, TechnologicalObjects = new[] { new { Name = "Motor" } } }
            };
            var api = new AssemblyLoader(TiaRelease.ForProject(First), "", false);
            using (var session = new TiaSessionClient(api, new Options())) session.ReadInventory(cpu);
            Check(cpu.In("db").Select(x => x.Name).SequenceEqual(new[] { "Motion/Axis", "Feeder/Axis" })
                && cpu.In("types").Single().Name == "Recipe" && cpu.In("tag_tables").Count() == 3,
                "Lost unit or system inventory.");
            var flags = (Dictionary<string, Dictionary<string, object>>)TiaSessionClient.ReadTags(cpu);
            Check(flags.ContainsKey("Legacy") && flags.ContainsKey("Motion/Table") && flags["Feeder/Table"].Count == 3,
                "Unit tag-table keys or duplicate tags collided.");
            var missing = Json.Codec.Serialize(flags["Motion/Table"]["Input"]);
            Check(new[] { "ExternalAccessible", "ExternalVisible", "ExternalWritable" }.All(k => missing.Contains("\"" + k + "\":null"))
                && Json.Codec.Serialize(flags["Feeder/Table"]["Input#2"]).Contains("\"ExternalWritable\":false")
                && Json.Codec.Serialize(flags["Motion/Table"]["Motor"]).Contains("\"ExternalAccessible\":true"),
                "Unavailable, false and true tag flags must remain distinct.");
            var technology = Json.Codec.Serialize(TiaSessionClient.ReadTechnology(cpu));
            Check(technology.Contains("Motor") && technology.Contains("\"number\":null"), "Technology number should be optional.");
            Check(cpu.CatalogErrors.Count == 0 && cpu.IncompleteReasons.Count == 0,
                "Healthy unit and system groups produced catalog errors.");
        }

        private static void CpuIdentityExports(IReadOnlyList<Cpu> cpus)
        {
            var folder = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), Guid.NewGuid().ToString("N")));
            try
            {
                var source = folder.CreateSubdirectory("project");
                var project = new FileInfo(Path.Combine(source.FullName, "sample.ap21"));
                File.WriteAllText(project.FullName, "project");
                string root = Path.Combine(folder.FullName, "cache");
                var options = Options.Parse(new[] { "export", "--project", project.FullName, "--out-dir", root });
                var api = new AssemblyLoader(options.Release, root, false);
                using (var session = new TiaSessionClient(api, options))
                {
                    session.Connect(new[] { new FakeProcess { Path = project, ProjectPath = project } }, false);
                    void Verify(Cpu expected, string station, string plc, string qualified, params string[] selectors)
                    {
                        string originalName = expected.Name;
                        void CheckIdentity(JsonMap row, string context)
                        {
                            Check(Equals(row["cpu_name"], originalName) && Equals(row["device_name"], station)
                                && Equals(row["plc_name"], plc) && Equals(row["qualified_name"], qualified),
                                context + " lost the canonical identity of " + qualified);
                        }

                        var description = Json.Codec.Deserialize<JsonMap>(Json.Codec.Serialize(expected.Describe()));
                        Check(Equals(description["name"], originalName), "Legacy inspect name changed for " + qualified);
                        CheckIdentity(description, "Inspect");
                        foreach (string selector in selectors)
                        {
                            options.Cpu = selector;
                            var selected = Program.SelectCpu(cpus, options.Cpu);
                            Check(selected == expected, "Wrong CPU selected by " + selector);
                            string response = IncrementalExporter.Run(session, selected, options, System.Diagnostics.Stopwatch.StartNew());
                            string receipt = File.ReadAllText(Path.Combine(root, "collector_receipt.json"), Json.Utf8);
                            Check(receipt == response, "Published receipt differs from export for " + selector);
                            var result = Json.Codec.Deserialize<JsonMap>(receipt);
                            CheckIdentity(result, "Export via " + selector);
                            Check(((JsonMap)result["capture"])["complete"] is true, "Incomplete healthy export via " + selector);
                        }
                    }

                    Verify(cpus[0], "Line-A", "驱动-02", "Line-A/驱动-02", "Line-A", "Line-A/驱动-02");
                    Verify(cpus[1], "Line-B", "驱动-02", "Line-B/驱动-02", "line-b", "line-b/驱动-02");
                    Verify(cpus[2], "Line-C", "--Unit-C", "Line-C/--Unit-C", "line-c", "--unit-c", "line-c/--unit-c");
                    Verify(cpus[3], "Line-D", "CPU_1", "Line-D/CPU_1", "cpu_1", "Line-D/CPU_1");
                    Verify(cpus[4], "Line-D", "CPU_2", "Line-D/CPU_2", "cpu_2", "Line-D/CPU_2");
                    Verify(cpus[5], null, "Solo", "Solo", "solo");
                    IncompleteDeviceSelection(session, options);
                }
            }
            finally { folder.Delete(true); }
        }

        private static void IncompleteDeviceSelection(TiaSessionClient session, Options options)
        {
            var empty = Array.Empty<object>();
            var hidden = new { Name = "CPU_1", DeviceItems = empty };
            List<Cpu> Discover(params object[] visible) => TiaSessionClient.FindCpus(new {
                Name = "Project", Devices = visible, Groups = empty,
                DeviceGroups = new[] { new { Name = "Cell", Groups = empty, Devices = new[] {
                    new { Name = "Line-B", DeviceItems = new[] { hidden } }
                } } }
            }, item => ReferenceEquals(item, hidden) ? throw new UnauthorizedAccessException("Hidden PLC") : item);

            // The only visible CPU may have a namesake in the unreadable station.
            var cpus = Discover(Station("Line-A", "CPU_1"));
            var survivor = cpus.Single();
            Check(survivor.DiscoveryIncomplete && survivor.CatalogErrors.Count == 1 && survivor.IncompleteReasons.Count == 1,
                "A later device access failure did not mark the visible CPU incomplete.");
            foreach (string selector in new[] { "Line-A", "CPU_1", null })
                Expect("CPU_AMBIGUOUS", () => Program.SelectCpu(cpus, selector));
            Expect("CPU_NOT_FOUND", () => Program.SelectCpu(cpus, "Line-B/CPU_1"));
            Expect("TIA_ACCESS_DENIED", () => Discover());

            options.Cpu = "line-a/cpu_1";
            var selected = Program.SelectCpu(cpus, options.Cpu);
            Check(selected == survivor && selected.DiscoveryIncomplete, "Qualified selection discarded discovery state.");
            string savedPath = Path.Combine(options.OutDir, "collector_receipt.json");
            byte[] saved = File.ReadAllBytes(savedPath);
            string response = IncrementalExporter.Run(session, selected, options, System.Diagnostics.Stopwatch.StartNew());
            var result = (JsonMap)Json.Codec.DeserializeObject(response);
            var capture = (JsonMap)result["capture"];
            var errors = (System.Collections.IList)capture["catalog_errors"];
            var reasons = (System.Collections.IList)capture["incomplete_reasons"];
            Check((string)result["qualified_name"] == "Line-A/CPU_1" && capture["complete"] is false &&
                errors.Count == 1 && reasons.Count == 1 && reasons.Contains(survivor.IncompleteReasons.Single()),
                "Qualified diagnostic export dropped the discovery gap or reported a complete inventory.");
            var error = (JsonMap)errors[0];
            Check((string)error["scope"] == "devices" && (string)error["code"] == "TIA_ACCESS_DENIED" &&
                ((string)error["path"]).Contains("Line-B") && ((string)error["reason"]).Contains("Hidden PLC"),
                "The diagnostic receipt did not identify the inaccessible station.");
            string raw = (string)result["raw_root"];
            Check(!Isolation.SamePath(raw, options.OutDir) && File.ReadAllText(Path.Combine(raw, "collector_receipt.json")) == response &&
                File.ReadAllBytes(savedPath).SequenceEqual(saved), "A damaged device tree replaced the complete receipt.");

            // A bare PLC name is also its QualifiedName when no station name exists.
            IEnumerable<object> InterruptedDevices()
            {
                yield return Station(null, "Solo");
                yield return Station("Line-C", "Spare");
                throw new InvalidOperationException("Device enumeration interrupted");
            }
            var partial = TiaSessionClient.FindCpus(new {
                Name = "Project", Devices = InterruptedDevices(), DeviceGroups = empty, Groups = empty
            }, item => item);
            Check(partial.Count == 2 && partial.All(c => c.DiscoveryIncomplete && c.IncompleteReasons.Count > 0) &&
                partial[0].QualifiedName == "Solo", "Interrupted enumeration must mark every survivor incomplete.");
            Expect("CPU_AMBIGUOUS", () => Program.SelectCpu(partial, "Solo"));
            Expect("CPU_NOT_FOUND", () => Program.SelectCpu(partial, "/Solo"));
            Check(Program.SelectCpu(partial, "Line-C/Spare") == partial[1], "A genuine station qualifier was rejected.");
        }

        private sealed class ArchiveReader
        {
            public object Retrieve(FileInfo archive, DirectoryInfo target)
            {
                Check(archive.Exists, "Missing private archive.");
                return new { Path = new FileInfo(Path.Combine(target.FullName, "restored.ap25")) };
            }
        }

        private static void SnapshotChecks()
        {
            var folder = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), Guid.NewGuid().ToString("N")));
            try
            {
                string source = Directory.CreateDirectory(Path.Combine(folder.FullName, "Line.A")).FullName;
                string project = Path.Combine(source, "site.ALS25_4");
                string output = Path.Combine(folder.FullName, "cache");
                File.WriteAllText(project, "local session");
                File.WriteAllText(Path.Combine(source, "data.bin"), "unchanged");
                string alias = Path.Combine(source, "..", "Line.A", "site.ALS25_4");
                Check(Isolation.SamePath(project, alias) && Isolation.SamePath(project, @"\\?\" + project),
                    "Equivalent paths did not resolve to one project.");
                Expect("INVALID_ARGUMENT", () => Options.Parse(new[] { "export", "--project=" + project,
                    "--out-dir", Path.Combine(source, "out") }));
                var cli = Options.Parse(new[] { "export", "--project", project, "--cpu=--Line=A", "--out-dir=" + output,
                    "--allow-unsaved", "--allow-headless-open" });
                var json = Daemon.ParseOptions("export", new Dictionary<string, object> {
                    ["project"] = alias, ["cpu"] = "--Line=A", ["out_dir"] = output, ["allow_unsaved"] = true,
                    ["allow_headless_open"] = true, ["metadata"] = "future" });
                Check(cli.Project == json.Project && cli.Cpu == "--Line=A" && json.Cpu == cli.Cpu &&
                    cli.AllowHeadless && json.AllowHeadless && cli.AllowUnsaved && json.AllowUnsaved,
                    "CLI and daemon option handling differ.");
                Expect("INVALID_ARGUMENT", () => Options.Parse(new[] { "export", "--project=" + project, "--cpu=A",
                    "--cpu", "B", "--out-dir=" + output }));
                string isolated;
                using (var copy = new Isolation(project))
                {
                    isolated = copy.Root;
                    Check(!Isolation.Overlaps(source, isolated) && copy.Project.Exists &&
                        File.Exists(Path.Combine(copy.Project.DirectoryName, "data.bin")), "Incomplete local session snapshot.");
                    Expect("UNSAFE_PATH", () => Isolation.RequireChild(isolated, Path.Combine(isolated, "..", "out.xml")));
                    File.AppendAllText(copy.Project.FullName, " rev2");
                }
                Check(!Directory.Exists(isolated) && File.ReadAllText(project) == "local session", "Snapshot cleanup or isolation failed.");
                string archive = Path.ChangeExtension(project, "zap25");
                File.WriteAllText(archive, "archive");
                var archiveOptions = Options.Parse(new[] { "export", "--project", archive,
                    "--out-dir", Path.Combine(source, "separate-cache") });
                Check(archiveOptions.Release.Major == 25, "A sibling cache directory must not invalidate a standalone archive.");
                using (var copy = new Isolation(archive))
                {
                    Check(copy.Archive && !File.Exists(Path.Combine(copy.Project.DirectoryName, "data.bin")),
                        "Archive snapshot copied unrelated files.");
                    dynamic retrieved = TiaSessionClient.RetrieveArchive(new ArchiveReader(), copy);
                    Isolation.RequireChild(copy.Root, (string)retrieved.Path.FullName);
                    Expect("ARCHIVE_UNSUPPORTED", () => TiaSessionClient.RetrieveArchive(new object(), copy));
                }
            }
            finally { folder.Delete(true); }
        }
    }
}
