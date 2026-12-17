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
        private string revision, projectRevision, savedRevision, openedPath;
        private bool? initialModified;
        internal bool BackgroundActivity { get; private set; }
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
                if ((ex is CollectorException failure && failure.Code == "TIA_ACCESS_DENIED") ||
                    ex is UnauthorizedAccessException || ex is System.Security.SecurityException ||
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
            StartRevision();
            return SamePath((FileInfo)project.Path, ProjectPath);
        }

        private static bool SamePath(FileInfo path, string target) =>
            path != null && Isolation.SamePath(path.FullName, target);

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
                result.AddRange(DescribeProcesses(api, processes, seen, pool));
            }
            if (version == null && installed.Count > 0)
                throw new CollectorException("OPENNESS_UNAVAILABLE", "No installed API could enumerate TIA sessions.");
            return result;
        }

        internal static IEnumerable<object> DescribeProcesses(AssemblyLoader api, IEnumerable<object> processes,
            HashSet<int> seen, SessionPool<TiaSessionClient> pool = null)
        {
            foreach (dynamic process in processes)
            {
                int id = 0;
                FileInfo path = null;
                bool? modified = null;
                string last = null, error = null, code = null;
                try
                {
                    id = process.Id;
                    if (seen.Contains(id)) continue;
                    path = process.ProjectPath;
                    if (path != null)
                    {
                        var state = pool?.TrySnapshot(api.Release.Key, path.FullName, id, s => s.InspectSnapshot());
                        if (state != null)
                        {
                            modified = state.is_modified;
                            last = state.saved_last_modified_utc;
                        }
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
                }
                catch (Exception ex)
                {
                    code = AccessDenied(ex) ? "TIA_ACCESS_DENIED" : "OPENNESS_ERROR";
                    error = ex.GetBaseException().Message;
                    Console.Error.WriteLine("PID " + id + ": " + error);
                }
                if (id != 0) seen.Add(id);
                yield return new { process_id = id, tia_major_version = api.Major, tia_version_key = api.Release.Key,
                    project_path = path?.FullName, is_modified = modified, project_last_modified_utc = last,
                    error_code = code, error };
            }
        }

        internal void Connect(bool trackIdentity = false)
        {
            Connect(api.Processes(), trackIdentity);
        }

        internal void Connect(IEnumerable<object> processes, bool trackIdentity)
        {
            var open = new List<(object Process, FileInfo Path)>();
            Exception denied = null;
            foreach (dynamic process in processes)
            {
                try
                {
                    FileInfo path = process.ProjectPath;
                    if (path != null) open.Add(((object)process, path));
                }
                catch (Exception ex) when (AccessDenied(ex)) { denied = ex; }
                catch (Exception ex) when (SessionPool<TiaSessionClient>.ConnectionLost(ex))
                { Console.Error.WriteLine("Process disappeared: " + ex.Message); }
            }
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
                StartRevision();
                return;
            }

            if (denied != null && !allowHeadless)
                throw new CollectorException("TIA_ACCESS_DENIED", "Cannot read a TIA process project path.", denied);
            if (!allowHeadless)
            {
                var paths = open.Select(p => p.Path.FullName).Where(p => !string.IsNullOrWhiteSpace(p))
                    .Distinct(StringComparer.OrdinalIgnoreCase).OrderBy(p => p, StringComparer.OrdinalIgnoreCase).ToArray();
                throw new CollectorException("PROJECT_NOT_OPEN", "No open TIA project matches " + ProjectPath)
                    { OpenProjects = paths };
            }
            StartRevision();
            copy = new Isolation(ProjectPath);
            CheckRevision();
            Console.Error.WriteLine("Opening isolated copy: " + copy.Project.FullName);
            portal = api.StartHeadless();
            pid = portal.GetCurrentProcess().Id;
            project = copy.Archive ? RetrieveArchive((object)portal.Projects, copy) : portal.Projects.Open(copy.Project);
            openedPath = ((FileInfo)project.Path).FullName;
            if (copy.Archive) Isolation.RequireChild(copy.Root, openedPath);
            else if (!SamePath(project.Path, copy.Project.FullName))
                throw new CollectorException("PROJECT_MISMATCH", "TIA opened an unexpected project.");
        }

        internal static object RetrieveArchive(object projects, Isolation snapshot)
        {
            // Let the installed Openness version unpack its own format. Never
            // extract arbitrary archive entries or open them in the source tree.
            var target = Directory.CreateDirectory(Path.Combine(snapshot.Root, "retrieved"));
            foreach (var method in projects.GetType().GetMethods().Where(m => m.Name == "Retrieve")
                .OrderBy(m => m.GetParameters().Length))
            {
                var args = method.GetParameters();
                if (args.Length < 2 || args[0].ParameterType != typeof(FileInfo) || args[1].ParameterType != typeof(DirectoryInfo)
                    || args.Skip(2).Any(p => !p.IsOptional)) continue;
                return method.Invoke(projects, new object[] { snapshot.Project, target }
                    .Concat(args.Skip(2).Select(p => Type.Missing)).ToArray());
            }
            throw new CollectorException("ARCHIVE_UNSUPPORTED", "This Openness API has no compatible Projects.Retrieve. Restore the archive and select the restored project.");
        }

        private void StartRevision()
        {
            BackgroundActivity = false;
            revision = Isolation.Revision(ProjectPath);
            projectRevision = Isolation.FileRevision(ProjectPath);
            savedRevision = Json.Utc(Date((object)project, "LastModified"));
            initialModified = Optional((object)project, "IsModified") as bool?;
        }

        internal void CheckRevision()
        {
            if (revision == Isolation.Revision(ProjectPath)) return;
            // PEData also changes during background indexing. Only trust the
            // live API when both the project marker and its save clock agree.
            if (IsAttached && savedRevision != null && projectRevision == Isolation.FileRevision(ProjectPath) &&
                savedRevision == Json.Utc(Date((object)project, "LastModified")) &&
                initialModified == (Optional((object)project, "IsModified") as bool?))
            {
                BackgroundActivity = true;
                return;
            }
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
            if (!SamePath((FileInfo)project.Path, openedPath ?? ProjectPath))
                throw new CollectorException("PROJECT_CHANGED", "The attached portal switched projects.");
            return new ProjectInfo { path = ProjectPath, tia_major_version = api.Major, tia_version_key = api.Release.Key,
                process_id = pid, is_modified = Optional((object)project, "IsModified") as bool?,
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

        // Engineering objects from different stations can compare equal by
        // value. De-duplicate repeated traversal of the same instance only.
        private sealed class ByReference : IEqualityComparer<object>
        {
            internal static readonly ByReference Instance = new ByReference();
            bool IEqualityComparer<object>.Equals(object x, object y) => ReferenceEquals(x, y);
            int IEqualityComparer<object>.GetHashCode(object item) =>
                System.Runtime.CompilerServices.RuntimeHelpers.GetHashCode(item);
        }

        private static IEnumerable<object> Items(object source, string name) =>
            (Optional(source, name) as IEnumerable)?.Cast<object>() ?? Enumerable.Empty<object>();

        internal List<Cpu> FindCpus() => FindCpus((object)project, api.PlcOf);

        internal static List<Cpu> FindCpus(object source, Func<object, object> plcOf)
        {
            var result = new List<Cpu>();
            var visited = new HashSet<object>(ByReference.Instance);
            void ReadItems(object parent, string deviceName)
            {
                foreach (object item in Items(parent, "DeviceItems"))
                {
                    if (!visited.Add(item)) continue;
                    object plc = plcOf(item);
                    if (plc == null) ReadItems(item, deviceName);
                    else
                    {
                        string name = Optional(plc, "Name") as string;
                        if (!string.IsNullOrWhiteSpace(name))
                            result.Add(new Cpu { Name = name, DeviceName = deviceName, PlcName = name, Software = plc });
                    }
                }
            }
            void ReadDevices(object group)
            {
                foreach (object device in Items(group, "Devices")) ReadItems(device, Optional(device, "Name") as string);
                foreach (object child in Items(group, "Groups")) ReadDevices(child);
            }
            ReadDevices(source);
            foreach (var group in Items(source, "DeviceGroups")) ReadDevices(group);
            ReadDevices(Optional(source, "UngroupedDevicesGroup"));
            foreach (var duplicate in result.GroupBy(c => c.PlcName, StringComparer.OrdinalIgnoreCase).Where(g => g.Count() > 1))
                foreach (var cpu in duplicate) cpu.Name = cpu.QualifiedName;
            return result;
        }

        // System groups may be exposed on the scope or on a nested group.
        private static IEnumerable<object> Groups(object scope, string property)
        {
            string system = "System" + property + "s";
            var pending = new Queue<object>();
            var visited = new HashSet<object>(ByReference.Instance);
            void Enqueue(object parent, string name)
            {
                foreach (object child in Items(parent, name)) pending.Enqueue(child);
            }
            object root = Optional(scope, property);
            if (root != null) pending.Enqueue(root);
            Enqueue(scope, system);
            while (pending.Count > 0)
            {
                var group = pending.Dequeue();
                if (group == null || !visited.Add(group)) continue;
                yield return group;
                Enqueue(group, "Groups");
                Enqueue(group, system);
            }
        }

        private static DateTime Date(object item, string property)
        {
            object value = Optional(item, property);
            return value is DateTime date ? date : DateTime.MinValue;
        }

        private IEnumerable<object> SoftwareUnits(Cpu cpu)
        {
            object software = cpu.Software;
            var units = Items(software, "Units").Concat(Items(software, "SoftwareUnits"))
                .Concat(Groups(software, "UnitGroup").SelectMany(g => Items(g, "Units"))).ToList();
            if (units.Count == 0)
            {
                object provider = null;
                try { provider = api.UnitProvider(software); }
                catch (TargetInvocationException ex) when (!SessionPool<TiaSessionClient>.ConnectionLost(ex))
                { cpu.Warnings.Add("Software units: " + ex.GetBaseException().Message); }
                if (provider != null)
                {
                    units.AddRange(Items(provider, "Units"));
                    units.AddRange(Groups(provider, "UnitGroup").SelectMany(g => Items(g, "Units")));
                }
            }
            return units.Distinct(ByReference.Instance);
        }

        private static string Unique(string key, ISet<string> used)
        {
            if (used.Add(key)) return key;
            int index = 2;
            while (!used.Add(key + "#" + index)) index++;
            return key + "#" + index;
        }

        internal void ReadInventory(Cpu cpu)
        {
            var visited = new HashSet<object>(ByReference.Instance);
            void Add(object source, string unit, string collection, string kind, int? number = null)
            {
                if (!visited.Add(source)) return;
                var name = Optional(source, "Name") as string;
                if (string.IsNullOrEmpty(name))
                {
                    cpu.Warnings.Add("Unnamed " + kind + " in " + (unit ?? cpu.Name));
                    return;
                }
                var modified = Date(source, "ModifiedDate");
                if (collection == "tag_tables" && modified == DateTime.MinValue)
                    modified = Date(source, "ModifiedTimeStamp");
                if (collection == "types")
                {
                    var structural = Date(source, "InterfaceModifiedDate");
                    if (structural > modified) modified = structural;
                }
                cpu.Blocks.Add(new Block { Collection = collection, Name = name, SourceName = name, Unit = unit,
                    Table = collection == "tag_tables" ? source : null, Kind = kind, Number = number,
                    Modified = Json.Utc(modified), Export = file => api.Export(source, file) });
            }
            cpu.Units.AddRange(SoftwareUnits(cpu));
            foreach (var scope in new[] { cpu.Software }.Concat(cpu.Units))
            {
                var unit = ReferenceEquals(scope, cpu.Software) ? null : Optional(scope, "Name") as string;
                foreach (object group in Groups(scope, "BlockGroup"))
                    foreach (object block in Items(group, "Blocks"))
                    {
                        string kind = block.GetType().Name;
                        if (kind == "GlobalDB" || kind == "InstanceDB" || kind == "ArrayDB")
                            Add(block, unit, "db", kind, Optional(block, "Number") as int?);
                    }
                foreach (object group in Groups(scope, "TagTableGroup"))
                    foreach (object table in Items(group, "TagTables"))
                        Add(table, unit, "tag_tables", "PlcTagTable");
                foreach (object group in Groups(scope, "TypeGroup"))
                    foreach (object type in Items(group, "Types")) Add(type, unit, "types", "PlcType");
            }
            foreach (var collection in cpu.Blocks.GroupBy(b => b.Collection))
            {
                var used = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                foreach (var same in collection.GroupBy(b => b.SourceName ?? b.Name, StringComparer.OrdinalIgnoreCase))
                    foreach (var block in same)
                    {
                        block.SourceName = block.SourceName ?? block.Name;
                        var key = same.Count() > 1 && !string.IsNullOrEmpty(block.Unit)
                            ? block.Unit + "/" + block.SourceName : block.SourceName;
                        block.Name = Unique(key, used);
                    }
            }
        }

        internal static object ReadTags(Cpu cpu, ISet<string> included = null)
        {
            var data = new Dictionary<string, Dictionary<string, object>>();
            foreach (var table in cpu.In("tag_tables"))
            {
                if (included != null && !included.Contains(table.Name)) continue;
                var tags = data[table.Name] = new Dictionary<string, object>();
                var names = new HashSet<string>();
                foreach (object tag in Items(table.Table, "Tags"))
                {
                    string name = Optional(tag, "Name") as string;
                    if (string.IsNullOrEmpty(name)) continue;
                    tags.Add(Unique(name, names), new {
                        ExternalAccessible = Optional(tag, "ExternalAccessible") as bool?,
                        ExternalVisible = Optional(tag, "ExternalVisible") as bool?,
                        ExternalWritable = Optional(tag, "ExternalWritable") as bool? });
                }
            }
            return data;
        }

        internal static object ReadTechnology(Cpu cpu)
        {
            var objects = new List<object>();
            foreach (var scope in new[] { cpu.Software }.Concat(cpu.Units))
                foreach (object group in Groups(scope, "TechnologicalObjectGroup"))
                    foreach (object item in Items(group, "TechnologicalObjects"))
                        objects.Add(new { name = Optional(item, "Name") as string, number = Optional(item, "Number") as int?,
                            unit_name = ReferenceEquals(scope, cpu.Software) ? null : Optional(scope, "Name") as string,
                            block_class = item.GetType().Name,
                            of_system_lib_element = Convert.ToString(Optional(item, "OfSystemLibElement")),
                            is_consistent = Optional(item, "IsConsistent") as bool? });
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
