using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;

namespace TiaOpennessCollector
{
    internal static partial class PoolChecks
    {
        private sealed class GlobalDB
        {
            public string Name { get; set; }
            public int Number => 17;
        }

        private static void MultiStationInventory()
        {
            object Station(string station, string plc) => new {
                Name = station, DeviceItems = new[] { new { Name = plc } }
            };
            var first = Station("Line-A", "驱动-02");
            var project = new {
                Devices = new[] { first },
                DeviceGroups = new[] { new { Devices = new[] { Station("Line-B", "驱动-02") } } },
                UngroupedDevicesGroup = new { Devices = new[] { Station("Line-C", "--Unit-C"), first } }
            };
            var cpus = TiaSessionClient.FindCpus(project, item => item);
            Check(cpus.Count == 3 && cpus[0].Name == "Line-A/驱动-02" && cpus[1].Name == "Line-B/驱动-02"
                && cpus[2].Name == "--Unit-C", "Station name qualification changed a unique PLC or lost a duplicate.");
            Check(Program.SelectCpu(cpus, "line-b") == cpus[1] && Program.SelectCpu(cpus, "Line-A/驱动-02") == cpus[0]
                && Program.SelectCpu(cpus, "--unit-c") == cpus[2] && Program.SelectCpu(cpus, "line-c/--unit-c") == cpus[2],
                "Station, qualified and native software selectors disagree.");
            Expect("CPU_AMBIGUOUS", () => Program.SelectCpu(cpus, "驱动-02"));
            Expect("CPU_AMBIGUOUS", () => Program.SelectCpu(cpus, null));
            Expect("CPU_NOT_FOUND", () => Program.SelectCpu(cpus, "missing"));
            Check(Program.SelectCpu(cpus.Take(1), null) == cpus[0], "Auto-select single CPU.");
            object Unit(string name) => new {
                Name = name,
                TagTableGroup = new { TagTables = new[] { new { Name = "Table", Tags = new object[] {
                    new { Name = "Input" }, new { Name = "Input", ExternalWritable = false },
                    new { Name = "Motor", ExternalAccessible = true, ExternalVisible = false } } } } },
                BlockGroup = new { SystemBlockGroups = new[] { new { Blocks = new[] { new GlobalDB { Name = "Axis" } } } } }
            };
            var cpu = cpus[0];
            cpu.Software = new {
                Units = new[] { Unit("Motion"), Unit("Feeder") },
                SystemTagTableGroups = new[] { new { TagTables = new[] { new { Name = "Legacy" } } } },
                SystemTypeGroups = new[] { new { Types = new[] { new { Name = "Recipe" } } } },
                TechnologicalObjectGroup = new { TechnologicalObjects = new[] { new { Name = "Motor" } } }
            };
            var api = new AssemblyLoader(TiaRelease.ForProject(First), "", false);
            using (var session = new TiaSessionClient(api, new Options())) session.ReadInventory(cpu);
            Check(cpu.In("db").Select(x => x.Name).SequenceEqual(new[] { "Motion/Axis", "Feeder/Axis" })
                && cpu.In("types").Single().Name == "Recipe" && cpu.In("tag_tables").Count() == 3,
                "Lost unit or system inventory.");
            var description = Json.Codec.Serialize(cpu.Describe());
            Check(description.Contains("\"plc_name\":\"驱动-02\"") && description.Contains("\"device_name\":\"Line-A\""),
                "Inspect omitted station or original PLC name.");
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
