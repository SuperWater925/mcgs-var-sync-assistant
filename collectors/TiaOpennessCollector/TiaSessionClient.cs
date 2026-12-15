using System;
using System.Collections;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Linq;

namespace TiaOpennessCollector
{
    // Use the public API surface shared by the monolithic and split assemblies.
    internal sealed class TiaSessionClient : IPooledSession
    {
        private readonly AssemblyLoader api;
        private readonly bool allowHeadless;
        internal string ProjectPath { get; }
        private dynamic portal, project;
        private Isolation copy;
        private int pid;
        private string revision;
        private DateTime? startTimeUtc;
        private bool disposed;
        internal string AccessMode => copy == null ? "attach" : "headless";
        public int ProcessId => pid;
        public bool IsAttached => !disposed && copy == null && (object)portal != null && (object)project != null;

        internal TiaSessionClient(AssemblyLoader api, Options options)
        {
            this.api = api;
            ProjectPath = options.Project;
            allowHeadless = options.AllowHeadless;
        }

        private static DateTime? ProcessStart(int processId)
        {
            try
            {
                using (var process = Process.GetProcessById(processId))
                    return process.HasExited ? (DateTime?)null : process.StartTime.ToUniversalTime();
            }
            catch (ArgumentException) { return null; }
            catch (InvalidOperationException) { return null; }
            catch (Win32Exception) { return null; }
        }

        public bool IsAlive => IsAttached && startTimeUtc.HasValue && ProcessStart(pid) == startTimeUtc;

        public bool RefreshForReuse()
        {
            // SessionPool verifies PID and start time first. A normal user save between
            // requests is a new baseline, not a reason to reuse stale block objects.
            revision = Isolation.Revision(ProjectPath);
            return SamePath((FileInfo)project.Path, ProjectPath);
        }

        private static bool SamePath(FileInfo path, string target) =>
            path != null && string.Equals(path.FullName, target, StringComparison.OrdinalIgnoreCase);

        internal static List<object> ListSessions(List<AssemblyLoader> installed, out string version,
            SessionPool<TiaSessionClient> pool = null)
        {
            version = null;
            var result = new List<object>();
            var seen = new HashSet<int>();
            foreach (var api in installed)
            {
                object[] processes;
                try
                {
                    api.Load();
                    processes = api.Processes().ToArray();
                    if (version == null) version = "V" + api.Major;
                }
                catch (Exception ex)
                {
                    Console.Error.WriteLine("V" + api.Major + ": " + ex.GetBaseException().Message);
                    continue;
                }
                foreach (dynamic process in processes)
                {
                    int id = process.Id;
                    FileInfo path = process.ProjectPath;
                    if (!seen.Add(id)) continue;
                    bool? modified = null;
                    string last = null;
                    if (path != null)
                    {
                        try
                        {
                            var state = pool?.TrySnapshot(api.Major, path.FullName, id, s => s.Snapshot());
                            if (state != null)
                            {
                                modified = state.is_modified;
                                last = state.saved_last_modified_utc;
                            }
                            // The process record has no IsModified. Only release the client connection.
                            else using (var connection = (IDisposable)process.Attach())
                            {
                                foreach (dynamic p in (IEnumerable)((dynamic)connection).Projects)
                                {
                                    if (!SamePath(p.Path, path.FullName)) continue;
                                    modified = p.IsModified;
                                    last = Json.Utc(p.LastModified);
                                    break;
                                }
                            }
                        }
                        catch (Exception ex) { Console.Error.WriteLine("PID " + id + ": " + ex.GetBaseException().Message); }
                    }
                    result.Add(new { process_id = id, tia_major_version = api.Major, project_path = path?.FullName,
                        is_modified = modified, project_last_modified_utc = last });
                }
            }
            if (version == null && installed.Count > 0)
                throw new CollectorException("OPENNESS_UNAVAILABLE", "No installed API could enumerate TIA sessions.");
            return result;
        }

        internal void Connect(bool trackIdentity = false)
        {
            revision = Isolation.Revision(ProjectPath);
            var candidates = api.Processes().Where(p => SamePath((FileInfo)((dynamic)p).ProjectPath, ProjectPath))
                .OrderByDescending(p => (string)((dynamic)p).Mode.ToString() == "WithUserInterface").ToArray();
            if (candidates.Length != 0)
            {
                dynamic process = candidates[0];
                pid = process.Id;
                if (trackIdentity)
                {
                    startTimeUtc = ProcessStart(pid);
                    if (!startTimeUtc.HasValue)
                        throw new CollectorException("PROJECT_CHANGED", "Cannot identify the target process.");
                }
                portal = process.Attach();
                foreach (dynamic current in (IEnumerable)portal.Projects)
                    if (SamePath(current.Path, ProjectPath)) { project = current; break; }
                if (project == null) throw new CollectorException("PROJECT_CHANGED", "The attached project changed.");
                if (trackIdentity && !IsAlive)
                    throw new CollectorException("PROJECT_CHANGED", "Cannot confirm the attached process identity.");
                return;
            }

            if (!allowHeadless)
                throw new CollectorException("PROJECT_NOT_OPEN", "No open TIA project matches " + ProjectPath);
            copy = new Isolation(ProjectPath);
            CheckRevision();
            Console.Error.WriteLine("Opening isolated copy: " + copy.Project.FullName);
            portal = api.StartHeadless();
            pid = portal.GetCurrentProcess().Id;
            project = portal.Projects.Open(copy.Project);
            if (!SamePath(project.Path, copy.Project.FullName))
                throw new CollectorException("PROJECT_MISMATCH", "TIA opened an unexpected project.");
        }

        internal void CheckRevision()
        {
            if (revision != Isolation.Revision(ProjectPath))
                throw new CollectorException("PROJECT_CHANGED", "The saved project changed during capture.");
        }

        internal ProjectInfo Snapshot()
        {
            CheckRevision();
            if (startTimeUtc.HasValue && !SamePath((FileInfo)project.Path, ProjectPath))
                throw new InvalidOperationException("The attached portal switched projects.");
            return new ProjectInfo { path = ProjectPath, tia_major_version = api.Major, process_id = pid,
                is_modified = project.IsModified, saved_last_modified_utc = Json.Utc(project.LastModified) };
        }

        internal List<Cpu> FindCpus()
        {
            var result = new List<Cpu>();
            void ReadItems(IEnumerable items)
            {
                foreach (dynamic item in items)
                {
                    dynamic plc = api.PlcOf((object)item);
                    if (plc != null) result.Add(new Cpu { Name = plc.Name, Software = plc });
                    else ReadItems((IEnumerable)item.DeviceItems);
                }
            }
            void ReadDevices(IEnumerable devices)
            {
                foreach (dynamic device in devices) ReadItems((IEnumerable)device.DeviceItems);
            }
            void ReadGroups(IEnumerable groups)
            {
                foreach (dynamic group in groups)
                {
                    ReadDevices((IEnumerable)group.Devices);
                    ReadGroups((IEnumerable)group.Groups);
                }
            }
            ReadDevices((IEnumerable)project.Devices);
            ReadGroups((IEnumerable)project.DeviceGroups);
            ReadDevices((IEnumerable)project.UngroupedDevicesGroup.Devices);
            return result;
        }

        private static IEnumerable<dynamic> Groups(object root)
        {
            yield return root;
            foreach (object child in (IEnumerable)((dynamic)root).Groups)
                foreach (object group in Groups(child)) yield return group;
        }

        private static DateTime Date(object item, string property)
        {
            object value = item.GetType().GetProperty(property)?.GetValue(item);
            return value is DateTime date ? date : DateTime.MinValue;
        }

        internal void ReadInventory(Cpu cpu)
        {
            dynamic software = cpu.Software;
            void Add(object source, string collection, string kind, int? number = null)
            {
                var modified = Date(source, "ModifiedDate");
                if (collection == "tag_tables" && modified == DateTime.MinValue)
                    modified = Date(source, "ModifiedTimeStamp");
                if (collection == "types")
                {
                    // Structural and non-breaking edits have separate clocks in Step7.
                    var structural = Date(source, "InterfaceModifiedDate");
                    if (structural > modified) modified = structural;
                }
                cpu.Blocks.Add(new Block { Collection = collection, Name = ((dynamic)source).Name,
                    Kind = kind, Number = number, Modified = Json.Utc(modified),
                    Export = file => api.Export(source, file) });
            }
            foreach (dynamic group in Groups((object)software.BlockGroup))
                foreach (dynamic block in (IEnumerable)group.Blocks)
                {
                    string kind = block.GetType().Name;
                    if (kind == "GlobalDB" || kind == "InstanceDB" || kind == "ArrayDB")
                        Add((object)block, "db", kind, (int)block.Number);
                }
            foreach (dynamic group in Groups((object)software.TagTableGroup))
                foreach (object table in (IEnumerable)group.TagTables)
                {
                    cpu.Tables.Add(table);
                    Add(table, "tag_tables", "PlcTagTable");
                }
            foreach (dynamic group in Groups((object)software.TypeGroup))
                foreach (object type in (IEnumerable)group.Types) Add(type, "types", "PlcType");
        }

        internal static object ReadTags(Cpu cpu)
        {
            var data = new Dictionary<string, Dictionary<string, object>>();
            foreach (dynamic table in cpu.Tables)
            {
                var tags = new Dictionary<string, object>();
                data.Add(table.Name, tags);
                foreach (dynamic tag in (IEnumerable)table.Tags)
                    tags.Add(tag.Name, new { ExternalAccessible = (bool)tag.ExternalAccessible,
                        ExternalVisible = (bool)tag.ExternalVisible, ExternalWritable = (bool)tag.ExternalWritable });
            }
            return data;
        }

        internal static object ReadTechnology(Cpu cpu)
        {
            var objects = new List<object>();
            dynamic software = cpu.Software;
            foreach (dynamic group in Groups((object)software.TechnologicalObjectGroup))
                foreach (dynamic item in (IEnumerable)group.TechnologicalObjects)
                    objects.Add(new { name = (string)item.Name, number = (int)item.Number, block_class = item.GetType().Name,
                        of_system_lib_element = Convert.ToString(item.OfSystemLibElement), is_consistent = (bool)item.IsConsistent });
            return objects;
        }

        public void Dispose()
        {
            if (disposed) return;
            disposed = true;
            try
            {
                // Never close an attached project or dispose a TiaPortalProcess.
                if (copy != null && project != null) project.Close();
            }
            finally
            {
                try { if (portal != null) ((IDisposable)portal).Dispose(); }
                finally { copy?.Dispose(); }
            }
        }
    }
}
