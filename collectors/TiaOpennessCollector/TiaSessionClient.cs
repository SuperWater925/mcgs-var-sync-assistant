using System;
using System.Collections;
using System.Collections.Generic;
using System.ComponentModel;
using System.Reflection;
using System.Runtime.InteropServices;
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

        internal const uint PROCESS_QUERY_LIMITED_INFORMATION = 0x1000;

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern IntPtr OpenProcess(uint access, bool inherit, int processId);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetProcessTimes(IntPtr handle, out long creation, out long exit,
            out long kernel, out long user);
        [DllImport("kernel32.dll")]
        private static extern bool CloseHandle(IntPtr handle);

        internal static DateTime? ProcessStart(int processId)
        {
            var handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, processId);
            if (handle == IntPtr.Zero) return ProcessFailure(Marshal.GetLastWin32Error());
            try
            {
                if (!GetProcessTimes(handle, out long created, out long exited, out _, out _))
                    return ProcessFailure(Marshal.GetLastWin32Error());
                return exited == 0 ? DateTime.FromFileTimeUtc(created) : (DateTime?)null;
            }
            finally { CloseHandle(handle); }
        }

        internal static DateTime? ProcessFailure(int error)
        {
            if (error == 87 || error == 6) return null; // PID or handle disappeared
            var cause = new Win32Exception(error);
            throw new CollectorException(error == 5 ? "TIA_ACCESS_DENIED" : "OPENNESS_ERROR", cause.Message, cause);
        }

        private static bool AccessDenied(Exception error)
        {
            for (var ex = error; ex != null; ex = ex.InnerException)
            {
                if (ex is UnauthorizedAccessException || ex is System.Security.SecurityException ||
                    ex.HResult == unchecked((int)0x80070005) || (ex is Win32Exception win && win.NativeErrorCode == 5))
                    return true;
                var message = (ex.GetType().Name + " " + ex.Message).ToLowerInvariant();
                if (new[] { "access denied", "access is denied", "access was denied", "permission denied",
                    "insufficient permission", "insufficient rights", "not authorized", "not authorised",
                    "accessdenied", "0x80070005", "拒绝访问", "访问被拒", "权限不足", "没有权限",
                    "无权访问", "无权限", "未授权", "zugriff verweigert" }
                    .Any(message.Contains)) return true;
            }
            return false;
        }

        private static object Attach(dynamic process)
        {
            try { return process.Attach(); }
            catch (Exception ex) when (AccessDenied(ex))
            {
                throw new CollectorException("TIA_ACCESS_DENIED", "Access to the TIA process was denied.", ex);
            }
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
                            var state = pool?.TrySnapshot(api.Release.Key, path.FullName, id, s => s.Snapshot());
                            if (state != null)
                            {
                                modified = state.is_modified;
                                last = state.saved_last_modified_utc;
                            }
                            // The process record has no IsModified. Only release the client connection.
                            else using (var connection = (IDisposable)Attach((object)process))
                            {
                                foreach (dynamic p in (IEnumerable)((dynamic)connection).Projects)
                                {
                                    if (!SamePath(p.Path, path.FullName)) continue;
                                    modified = Optional((object)p, "IsModified") as bool?;
                                    last = Json.Utc(Date((object)p, "LastModified"));
                                    break;
                                }
                            }
                        }
                        catch (CollectorException ex) when (ex.Code == "TIA_ACCESS_DENIED") { throw; }
                        catch (Exception ex) { Console.Error.WriteLine("PID " + id + ": " + ex.GetBaseException().Message); }
                    }
                    result.Add(new { process_id = id, tia_major_version = api.Major, tia_version_key = api.Release.Key,
                        project_path = path?.FullName,
                        is_modified = modified, project_last_modified_utc = last });
                }
            }
            if (version == null && installed.Count > 0)
                throw new CollectorException("OPENNESS_UNAVAILABLE", "No installed API could enumerate TIA sessions.");
            return result;
        }

        internal void Connect(bool trackIdentity = false)
        {
            Connect(api.Processes(), trackIdentity);
        }

        internal void Connect(IEnumerable<object> processes, bool trackIdentity)
        {
            revision = Isolation.Revision(ProjectPath);
            var open = processes.Select(p => new { Process = p, Path = (FileInfo)((dynamic)p).ProjectPath })
                .Where(p => p.Path != null).ToArray();
            var candidates = open.Where(p => SamePath(p.Path, ProjectPath)).Select(p => p.Process)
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
                portal = Attach((object)process);
                foreach (dynamic current in (IEnumerable)portal.Projects)
                    if (SamePath(current.Path, ProjectPath)) { project = current; break; }
                if (project == null) throw new CollectorException("PROJECT_CHANGED", "The attached project changed.");
                if (trackIdentity && !IsAlive)
                    throw new CollectorException("PROJECT_CHANGED", "Cannot confirm the attached process identity.");
                return;
            }

            if (!allowHeadless)
            {
                var paths = open.Select(p => p.Path.FullName).Where(p => !string.IsNullOrWhiteSpace(p))
                    .Distinct(StringComparer.OrdinalIgnoreCase).OrderBy(p => p, StringComparer.OrdinalIgnoreCase).ToArray();
                throw new CollectorException("PROJECT_NOT_OPEN", "No open TIA project matches " + ProjectPath)
                    { OpenProjects = paths };
            }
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

        // The daemon can alternate inspect and export on a single attachment.
        // Only an attached inventory can ignore background PEData writes.
        internal ProjectInfo InspectSnapshot() => IsAttached ? ReadProject() : Snapshot();

        internal ProjectInfo Snapshot()
        {
            CheckRevision();
            return ReadProject();
        }

        private ProjectInfo ReadProject()
        {
            if (!SamePath((FileInfo)project.Path, copy?.Project.FullName ?? ProjectPath))
                throw new CollectorException("PROJECT_CHANGED", "The attached portal switched projects.");
            return new ProjectInfo { path = ProjectPath, tia_major_version = api.Major, tia_version_key = api.Release.Key,
                // Missing save state must never authorize a stable export.
                process_id = pid, is_modified = !(Optional((object)project, "IsModified") is false),
                saved_last_modified_utc = Json.Utc(Date((object)project, "LastModified")) };
        }

        // Older versions expose some attributes only on the explicit IEngineeringObject contract.
        internal static object Optional(object item, string name)
        {
            if (item == null) return null;
            var type = item.GetType();
            try
            {
                var property = type.GetProperty(name);
                if (property != null) return property.GetValue(item);
                var contract = type.GetInterface("Siemens.Engineering.IEngineeringObject");
                var method = (contract ?? type).GetMethod("GetAttribute", new[] { typeof(string) });
                return method?.Invoke(item, new object[] { name });
            }
            catch (TargetInvocationException ex) when (ex.InnerException is NotSupportedException ||
                ex.InnerException is ArgumentException || ex.InnerException is MissingMemberException ||
                ex.InnerException?.GetType().Namespace?.StartsWith("Siemens.Engineering", StringComparison.Ordinal) == true)
            {
                return null;
            }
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
                    if (Optional((object)group, "Groups") is IEnumerable children) ReadGroups(children);
                }
            }
            ReadDevices((IEnumerable)project.Devices);
            if (Optional((object)project, "DeviceGroups") is IEnumerable groups) ReadGroups(groups);
            if (Optional(Optional((object)project, "UngroupedDevicesGroup"), "Devices") is IEnumerable ungrouped)
                ReadDevices(ungrouped);
            return result;
        }

        private static IEnumerable<dynamic> Groups(object root)
        {
            if (root == null) yield break;
            yield return root;
            if (!(Optional(root, "Groups") is IEnumerable children)) yield break;
            foreach (object child in children)
                foreach (object group in Groups(child)) yield return group;
        }

        private static DateTime Date(object item, string property)
        {
            object value = Optional(item, property);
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
            foreach (dynamic group in Groups(Optional((object)software, "TypeGroup")))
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
                    tags.Add(tag.Name, new { ExternalAccessible = Optional((object)tag, "ExternalAccessible") is true,
                        ExternalVisible = Optional((object)tag, "ExternalVisible") is true,
                        ExternalWritable = Optional((object)tag, "ExternalWritable") is true });
            }
            return data;
        }

        internal static object ReadTechnology(Cpu cpu)
        {
            var objects = new List<object>();
            foreach (object group in Groups(Optional(cpu.Software, "TechnologicalObjectGroup")))
            {
                if (!(Optional(group, "TechnologicalObjects") is IEnumerable items)) continue;
                foreach (dynamic item in items)
                    objects.Add(new { name = (string)item.Name, number = (int)item.Number, block_class = item.GetType().Name,
                        of_system_lib_element = Convert.ToString(Optional((object)item, "OfSystemLibElement")),
                        is_consistent = Optional((object)item, "IsConsistent") is true });
            }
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
