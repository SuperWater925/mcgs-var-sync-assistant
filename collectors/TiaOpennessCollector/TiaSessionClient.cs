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

        internal static bool AccessDenied(Exception error)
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
            CollectorException denied = null;
            foreach (var candidates in installed.GroupBy(a => a.Release.Key))
            {
                AssemblyLoader api;
                object[] processes;
                try
                {
                    api = AssemblyLoader.LoadForSession(candidates, candidates.First().Release, out processes);
                    if (version == null) version = "V" + api.Major;
                }
                catch (Exception ex)
                {
                    if (ex is CollectorException failure && failure.Code == "TIA_ACCESS_DENIED") denied = failure;
                    Console.Error.WriteLine("V" + candidates.Key + ": " + ex.GetBaseException().Message);
                    continue;
                }
                result.AddRange(DescribeProcesses(api, processes, seen, pool));
            }
            if (version == null && denied != null) throw denied;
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
                                modified = ReadModified((object)p);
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
                    error_code = code, error, open_projects = Array.Empty<string>() };
            }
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
            string[] OpenPaths() => Program.NormalizeOpenProjects(open.Select(p => p.Path.FullName));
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
                try { portal = Attach((object)process); }
                catch (CollectorException ex)
                {
                    ex.OpenProjects = OpenPaths();
                    throw;
                }
                foreach (dynamic current in (IEnumerable)portal.Projects)
                    if (SamePath(current.Path, ProjectPath)) { project = current; break; }
                if (project == null) throw new CollectorException("PROJECT_CHANGED", "The attached project changed.");
                if (trackIdentity && !IsAlive)
                    throw new CollectorException("PROJECT_CHANGED", "Cannot confirm the attached process identity.");
                StartRevision();
                return;
            }

            if (denied != null && !allowHeadless)
                throw new CollectorException("TIA_ACCESS_DENIED", "Cannot read a TIA process project path.", denied)
                    { OpenProjects = OpenPaths() };
            if (!allowHeadless)
            {
                throw new CollectorException("PROJECT_NOT_OPEN", "No open TIA project matches " + ProjectPath)
                    { OpenProjects = OpenPaths() };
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

        private static bool? ReadModified(object source)
        {
            try { return Optional(source, "IsModified") as bool?; }
            catch (TargetInvocationException ex) when (AccessDenied(ex))
            {
                throw new CollectorException("TIA_ACCESS_DENIED", "Cannot read the TIA project save state.", ex);
            }
            catch (TargetInvocationException ex) when (!SessionPool<TiaSessionClient>.ConnectionLost(ex) &&
                (ex.InnerException is NotSupportedException || ex.InnerException is MissingMemberException ||
                 ex.InnerException?.GetType().Namespace == "Siemens.Engineering"))
            {
                // The absence of a save-state signal cannot authorize publishing an attached capture.
                Console.Error.WriteLine("IsModified: " + ex.GetBaseException().Message);
                return null;
            }
        }

        private void StartRevision()
        {
            BackgroundActivity = false;
            revision = Isolation.Revision(ProjectPath);
            projectRevision = Isolation.FileRevision(ProjectPath);
            savedRevision = Json.Utc(Date((object)project, "LastModified"));
            initialModified = ReadModified((object)project);
        }

        internal void CheckRevision()
        {
            if (revision == Isolation.Revision(ProjectPath)) return;
            // PEData also changes during background indexing. Only trust the
            // live API when both the project marker and its save clock agree.
            if (IsAttached && savedRevision != null && projectRevision == Isolation.FileRevision(ProjectPath) &&
                savedRevision == Json.Utc(Date((object)project, "LastModified")) &&
                initialModified == ReadModified((object)project))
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
                process_id = pid, is_modified = ReadModified((object)project),
                saved_last_modified_utc = Json.Utc(Date((object)project, "LastModified")) };
        }

        // Some releases implement properties on an explicit interface only.
        private static PropertyInfo Property(object item, string name)
        {
            var type = item.GetType();
            return type.GetProperty(name, BindingFlags.Public | BindingFlags.Instance) ??
                type.GetInterfaces().Select(i => i.GetProperty(name)).FirstOrDefault(p => p != null);
        }

        // Only scalar attributes use GetAttribute. A missing optional navigation
        // property is normal on older releases, but a failing getter is not.
        internal static object Optional(object item, string name)
        {
            if (item == null) return null;
            var property = Property(item, name);
            if (property != null) return property.GetValue(item);
            switch (name)
            {
                case "Name": case "Number": case "IsModified": case "LastModified":
                case "ModifiedDate": case "ModifiedTimeStamp": case "InterfaceModifiedDate":
                case "ExternalAccessible": case "ExternalVisible": case "ExternalWritable":
                case "OfSystemLibElement": case "IsConsistent":
                    break;
                default: return null;
            }
            var type = item.GetType();
            var contract = type.GetInterface("Siemens.Engineering.IEngineeringObject");
            var surface = contract ?? type;
            var method = surface.GetMethod("GetAttribute", new[] { typeof(string) });
            if (method == null) return null;
            // E.g. a tag table may expose ModifiedTimeStamp but not ModifiedDate.
            // Asking for a nonexistent scalar can itself throw a vendor exception.
            var describe = surface.GetMethod("GetAttributeInfos", Type.EmptyTypes);
            if (describe != null)
            {
                if (!(describe.Invoke(item, null) is IEnumerable infos) || infos is string)
                    throw new InvalidOperationException("Invalid attribute catalog.");
                foreach (var info in infos)
                {
                    if (info == null || !(Property(info, "Name")?.GetValue(info) is string key) ||
                        string.IsNullOrWhiteSpace(key))
                        throw new InvalidOperationException("Unnamed attribute descriptor.");
                    if (key == name) return method.Invoke(item, new object[] { name });
                }
                return null;
            }
            try
            {
                return method.Invoke(item, new object[] { name });
            }
            catch (TargetInvocationException ex) when (!AccessDenied(ex) && ex.InnerException?.InnerException == null &&
                (ex.InnerException?.GetType() == typeof(NotSupportedException) ||
                 ex.InnerException?.GetType() == typeof(ArgumentException) ||
                 ex.InnerException?.GetType() == typeof(MissingMemberException)))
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

        // null means the member is absent. An exposed null or non-collection
        // must never be interpreted as a successfully enumerated empty directory.
        private static IEnumerable<object> Items(object source, string name)
        {
            var member = Property(source, name);
            if (member == null) return null;
            var value = member.GetValue(source);
            if (value is IEnumerable items && !(value is string)) return items.Cast<object>();
            throw new InvalidOperationException(name + " is null or is not a collection.");
        }

        // Normalize singleton group roots and repeated groups for traversal.
        private static IEnumerable<object> Groups(object scope, string property)
        {
            if (!property.EndsWith("Group", StringComparison.Ordinal)) return Items(scope, property);
            var member = Property(scope, property);
            return member == null ? null : new[] { member.GetValue(scope) };
        }

        private sealed class Catalog
        {
            private readonly string scope;
            private readonly Action<string, string, string, string> report;

            internal Catalog(string scope, Action<string, string, string, string> report)
            {
                this.scope = scope;
                this.report = report;
            }

            private void Failure(string path, Exception ex, string code)
            {
                var cause = ex.GetBaseException();
                report(scope, path, AccessDenied(ex) ? "TIA_ACCESS_DENIED" : code,
                    cause.GetType().Name + ": " + cause.Message);
            }

            // Keep transport failures visible to the session pool's reconnect logic.
            private static bool Recoverable(Exception ex) =>
                AccessDenied(ex) || !SessionPool<TiaSessionClient>.ConnectionLost(ex);

            internal object Read(string path, Func<object> read)
            {
                try { return read(); }
                catch (Exception ex) when (Recoverable(ex))
                {
                    Failure(path, ex, "CATALOG_READ_FAILED");
                    return null;
                }
            }

            internal object Attribute(object item, string path, string name) =>
                Read(path + "/" + name, () => Optional(item, name));

            internal string Name(object item, string path, bool optional = false)
            {
                path += "/Name";
                try
                {
                    if (optional && Property(item, "Name") == null) return null;
                    var name = Optional(item, "Name") as string;
                    if (!string.IsNullOrWhiteSpace(name)) return name;
                    if (!optional) report(scope, path, "CATALOG_MISSING_NAME", "Missing or blank name.");
                }
                catch (Exception ex) when (Recoverable(ex)) { Failure(path, ex, "CATALOG_READ_FAILED"); }
                return null;
            }

            internal List<(object Item, string Path)> Children(object parent, string path, string member,
                bool required = false)
            {
                path += "/" + member;
                var result = new List<(object, string)>();
                IEnumerable<object> children;
                try
                {
                    children = Groups(parent, member);
                    if (children == null)
                    {
                        if (required) report(scope, path, "CATALOG_MISSING_MEMBER", "Missing collection " + member + ".");
                        return result;
                    }
                }
                catch (Exception ex) when (Recoverable(ex))
                {
                    Failure(path, ex, "CATALOG_READ_FAILED");
                    return result;
                }

                // Include GetEnumerator, MoveNext, Current and Dispose in the
                // boundary. Preserve entries read before a failure for inspection.
                int index = 0;
                try
                {
                    foreach (object child in children)
                    {
                        string childPath = path + "[" + index++ + "]";
                        if (child == null) report(scope, childPath, "CATALOG_NULL_ITEM", "Null directory entry.");
                        else result.Add((child, childPath));
                    }
                }
                catch (Exception ex) when (Recoverable(ex))
                {
                    Failure(path + "[" + index + "]", ex, "CATALOG_ENUMERATION_FAILED");
                }
                return result;
            }

            // Path is for diagnostics and contains API member names and indexes.
            // FolderPath contains only the real group names below this scope's root.
            internal IEnumerable<(object Item, string Path, string[] FolderPath)> Members(object source, string path,
                string root, string collection, bool required = false)
            {
                string system = "System" + root + "s";
                bool trackFolders = root == "BlockGroup" || root == "TagTableGroup" || root == "TypeGroup";
                var pending = new Queue<(object Item, string Path, string[] FolderPath)>();
                var visited = new HashSet<object>(ByReference.Instance);
                void Enqueue(object parent, string prefix, string member, string[] ancestors, bool mandatory = false)
                {
                    foreach (var child in Children(parent, prefix, member, mandatory))
                    {
                        if (!visited.Add(child.Item)) continue;
                        bool userGroup = trackFolders && member != root && member != system;
                        string name = Name(child.Item, child.Path, optional: !userGroup);
                        // An unreadable user group cannot be flattened into its parent.
                        if (userGroup && name == null) continue;
                        var folders = trackFolders && member != root && name != null
                            ? ancestors.Append(name).ToArray() : ancestors;
                        pending.Enqueue((child.Item, name == null ? child.Path : child.Path + "/" + name, folders));
                    }
                }
                var top = Array.Empty<string>();
                Enqueue(source, path, root, top, required);
                Enqueue(source, path, system, top);
                if (trackFolders) Enqueue(source, path, root + "s", top);
                while (pending.Count != 0)
                {
                    var group = pending.Dequeue();
                    foreach (var entry in Children(group.Item, group.Path, collection, required: true))
                        yield return (entry.Item, entry.Path, group.FolderPath);
                    if (root == "UnitGroup")
                        foreach (var entry in Children(group.Item, group.Path, "SafetyUnits"))
                            yield return (entry.Item, entry.Path, group.FolderPath);
                    Enqueue(group.Item, group.Path, "Groups", group.FolderPath);
                    if (trackFolders)
                    {
                        Enqueue(group.Item, group.Path, "UserGroups", group.FolderPath);
                        Enqueue(group.Item, group.Path, root + "s", group.FolderPath);
                    }
                    Enqueue(group.Item, group.Path, system, group.FolderPath);
                }
            }
        }

        internal List<Cpu> FindCpus() => FindCpus((object)project, api.PlcOf);

        internal static List<Cpu> FindCpus(object source, Func<object, object> plcOf)
        {
            var result = new List<Cpu>();
            var failures = new List<(string Scope, string Path, string Code, string Reason)>();
            var catalog = new Catalog("devices", (scope, path, code, reason) =>
                failures.Add((scope, path, code, reason)));
            var visited = new HashSet<object>(ByReference.Instance);
            var groups = new HashSet<object>(ByReference.Instance);
            void ReadItems(object parent, string path, string deviceName, bool required)
            {
                foreach (var entry in catalog.Children(parent, path, "DeviceItems", required))
                {
                    if (!visited.Add(entry.Item)) continue;
                    string softwarePath = entry.Path + "/Software";
                    object plc = catalog.Read(softwarePath, () => plcOf(entry.Item));
                    if (plc != null)
                    {
                        string name = catalog.Name(plc, softwarePath);
                        if (name != null)
                            result.Add(new Cpu { Name = name, DeviceName = deviceName, PlcName = name, Software = plc });
                    }
                    ReadItems(entry.Item, entry.Path, deviceName, false);
                }
            }
            void ReadDevices(object group, string path)
            {
                if (!groups.Add(group)) return;
                foreach (var device in catalog.Children(group, path, "Devices", required: true))
                {
                    string name = catalog.Name(device.Item, device.Path, optional: true);
                    ReadItems(device.Item, name == null ? device.Path : device.Path + "/" + name, name, true);
                }
                foreach (var child in catalog.Children(group, path, "Groups"))
                {
                    string name = catalog.Name(child.Item, child.Path, optional: true);
                    ReadDevices(child.Item, name == null ? child.Path : child.Path + "/" + name);
                }
            }
            ReadDevices(source, "Project");
            foreach (var group in catalog.Children(source, "Project", "DeviceGroups"))
            {
                string name = catalog.Name(group.Item, group.Path, optional: true);
                ReadDevices(group.Item, name == null ? group.Path : group.Path + "/" + name);
            }
            foreach (var group in catalog.Children(source, "Project", "UngroupedDevicesGroup"))
            {
                catalog.Name(group.Item, group.Path, optional: true);
                ReadDevices(group.Item, group.Path);
            }

            // A hidden station could share a visible station's name or PLC name.
            // Every survivor carries the discovery gaps into selection and capture.
            if (failures.Count != 0 && result.Count == 0)
            {
                var error = failures.OrderByDescending(e => e.Code == "TIA_ACCESS_DENIED").First();
                throw new CollectorException(error.Code == "TIA_ACCESS_DENIED" ? error.Code : "OPENNESS_ERROR",
                    error.Path + " (" + error.Code + "): " + error.Reason);
            }
            foreach (var cpu in result)
            {
                cpu.DiscoveryIncomplete = failures.Count > 0;
                foreach (var error in failures)
                    cpu.CatalogError(error.Scope, error.Path, error.Code, error.Reason);
            }
            foreach (var duplicate in result.GroupBy(c => c.PlcName, StringComparer.OrdinalIgnoreCase).Where(g => g.Count() > 1))
                foreach (var cpu in duplicate) cpu.Name = cpu.QualifiedName;
            return result;
        }

        private static DateTime Date(object item, string property)
        {
            object value = Optional(item, property);
            return value is DateTime date ? date : DateTime.MinValue;
        }

        private IEnumerable<object> SoftwareUnits(Cpu cpu)
        {
            var catalog = new Catalog("software_units", cpu.CatalogError);
            object software = cpu.Software;
            string path = cpu.QualifiedName;
            var units = new List<object>();
            void ReadUnits(object owner, string prefix)
            {
                units.AddRange(catalog.Children(owner, prefix, "Units").Select(e => e.Item));
                units.AddRange(catalog.Children(owner, prefix, "SoftwareUnits").Select(e => e.Item));
                units.AddRange(catalog.Children(owner, prefix, "SafetyUnits").Select(e => e.Item));
                units.AddRange(catalog.Members(owner, prefix, "UnitGroup", "Units").Select(e => e.Item));
            }
            ReadUnits(software, path);
            if (units.Count == 0)
            {
                string providerPath = path + "/PlcUnitProvider";
                object provider = catalog.Read(providerPath, () => api.UnitProvider(software));
                if (provider != null)
                {
                    // A missing service is optional. An acquired service must expose
                    // at least one of the supported ways of enumerating its units.
                    var routes = new[] { "Units", "SoftwareUnits", "SafetyUnits", "UnitGroup", "SystemUnitGroups" };
                    if (catalog.Read(providerPath, () => routes.Any(r => Property(provider, r) != null)) is false)
                        cpu.CatalogError("software_units", providerPath, "CATALOG_MISSING_MEMBER",
                            "Unit provider exposes no unit collection.");
                    else ReadUnits(provider, providerPath);
                }
            }
            return units.Distinct(ByReference.Instance);
        }

        private static IEnumerable<(object Source, string Path, string Unit)> Scopes(Cpu cpu, IEnumerable<object> units)
        {
            string path = cpu.QualifiedName;
            yield return (cpu.Software, path, null);
            var catalog = new Catalog("software_units", cpu.CatalogError);
            int index = 0;
            foreach (object unit in units)
            {
                string unitPath = path + "/Units[" + index++ + "]";
                string name = catalog.Name(unit, unitPath);
                // Never reassign unreadable units to the PLC's root scope.
                if (name != null) yield return (unit, unitPath + "/" + name, name);
            }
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
            void Collect((object Source, string Path, string Unit) scope, string collection, string root,
                string member, string kind)
            {
                var catalog = new Catalog(collection, cpu.CatalogError);
                foreach (var entry in catalog.Members(scope.Source, scope.Path, root, member, required: true))
                {
                    object source = entry.Item;
                    if (collection == "db")
                    {
                        kind = source.GetType().Name;
                        if (kind != "GlobalDB" && kind != "InstanceDB" && kind != "ArrayDB") continue;
                    }
                    if (!visited.Add(source)) continue;
                    string name = catalog.Name(source, entry.Path);
                    if (name == null) continue;
                    string path = entry.Path + "/" + name;
                    DateTime Timestamp(string property) =>
                        catalog.Attribute(source, path, property) as DateTime? ?? DateTime.MinValue;
                    var modified = Timestamp("ModifiedDate");
                    if (collection == "tag_tables" && modified == DateTime.MinValue)
                        modified = Timestamp("ModifiedTimeStamp");
                    if (collection == "types")
                    {
                        var structural = Timestamp("InterfaceModifiedDate");
                        if (structural > modified) modified = structural;
                    }
                    cpu.Blocks.Add(new Block { Collection = collection, Name = name, SourceName = name, Unit = scope.Unit,
                        FolderPath = entry.FolderPath,
                        Table = collection == "tag_tables" ? source : null, Kind = kind,
                        Number = collection == "db" ? catalog.Attribute(source, path, "Number") as int? : null,
                        Modified = Json.Utc(modified), Export = file => api.Export(source, file) });
                }
            }
            foreach (var scope in Scopes(cpu, SoftwareUnits(cpu)))
            {
                if (scope.Unit != null) cpu.Units.Add(scope.Source);
                Collect(scope, "db", "BlockGroup", "Blocks", null);
                Collect(scope, "tag_tables", "TagTableGroup", "TagTables", "PlcTagTable");
                Collect(scope, "types", "TypeGroup", "Types", "PlcType");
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
            var catalog = new Catalog("tags", cpu.CatalogError);
            var data = new Dictionary<string, Dictionary<string, object>>();
            foreach (var table in cpu.In("tag_tables"))
            {
                if (included != null && !included.Contains(table.Name)) continue;
                var tags = data[table.Name] = new Dictionary<string, object>();
                var names = new HashSet<string>();
                string path = cpu.QualifiedName + "/TagTables/" + table.Name;
                foreach (var entry in catalog.Children(table.Table, path, "Tags", required: true))
                {
                    string name = catalog.Name(entry.Item, entry.Path);
                    if (name == null) continue;
                    bool? Flag(string property) =>
                        catalog.Attribute(entry.Item, entry.Path + "/" + name, property) as bool?;
                    tags.Add(Unique(name, names), new {
                        ExternalAccessible = Flag("ExternalAccessible"),
                        ExternalVisible = Flag("ExternalVisible"),
                        ExternalWritable = Flag("ExternalWritable") });
                }
            }
            return data;
        }

        internal static object ReadTechnology(Cpu cpu)
        {
            var catalog = new Catalog("technology", cpu.CatalogError);
            var objects = new List<object>();
            foreach (var scope in Scopes(cpu, cpu.Units))
                foreach (var entry in catalog.Members(scope.Source, scope.Path,
                    "TechnologicalObjectGroup", "TechnologicalObjects"))
                {
                    string name = catalog.Name(entry.Item, entry.Path);
                    if (name == null) continue;
                    object Attribute(string property) =>
                        catalog.Attribute(entry.Item, entry.Path + "/" + name, property);
                    objects.Add(new { name, number = Attribute("Number") as int?, unit_name = scope.Unit,
                        block_class = entry.Item.GetType().Name,
                        of_system_lib_element = Convert.ToString(Attribute("OfSystemLibElement")),
                        is_consistent = Attribute("IsConsistent") as bool? });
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
