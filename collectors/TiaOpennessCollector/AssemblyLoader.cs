using Microsoft.Win32;
using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;

namespace TiaOpennessCollector
{
    // The process may have to enumerate more than one generation of Portal.
    // Resolve by assembly identity, never by the newest installed DLL alone.
    internal sealed class AssemblyLoader
    {
        private const string Prefix = "Siemens.Engineering";
        private const string BaseName = Prefix + ".Base";
        private const string StepName = Prefix + ".Step7";
        private readonly string directory;
        internal readonly TiaRelease Release;
        internal int Major => Release.Major;
        private readonly bool modular;
        private Type portal, plc;
        private PropertyInfo softwareProperty;
        private MethodInfo getService, getUnitProvider;
        private object exportOptions;
        private readonly Lazy<bool> loaded;

        internal AssemblyLoader(TiaRelease release, string folder, bool modular)
        {
            Release = release;
            directory = folder;
            this.modular = modular;
            loaded = new Lazy<bool>(LoadOnce);
        }

        internal static IEnumerable<AssemblyLoader> Installed()
        {
            // A registered file can also be reached through a sibling API or
            // Program Files. Keep its HKLM constraint for every discovery path.
            var registrations = new Dictionary<string, TiaRelease>(StringComparer.OrdinalIgnoreCase);
            var roots = InstallRoots(registrations).ToArray();
            return Discover(roots, path =>
            {
                var identity = ReadIdentity(path);
                if (!registrations.TryGetValue(path, out var expected)) return identity;
                return expected != null && expected.Matches(identity?.Version) ? identity : null;
            });
        }

        // Read PE identities first. A newer Portal may ship several older APIs.
        // Resolve still checks the full CLR reference identity for dependencies.
        internal static IEnumerable<AssemblyLoader> Discover(IEnumerable<string> roots, Func<string, AssemblyName> read)
        {
            var found = new List<AssemblyLoader>();
            var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (string folder in roots.SelectMany(ApiLocations))
            {
                if (!seen.Add(folder)) continue;
                foreach (string part in new[] { BaseName, Prefix })
                {
                    try
                    {
                        var root = read(Path.Combine(folder, part + ".dll"));
                        var release = TiaRelease.ForApi(root?.Version);
                        if (release == null || part != RootName(release)) continue;
                        var loader = Probe(release, folder, read, root);
                        if (loader != null) found.Add(loader);
                    }
                    catch (Exception ex) when (ex is BadImageFormatException || Unavailable(ex))
                    {
                        // Damage in one PE or its strong-name metadata is local to this candidate.
                        continue;
                    }
                }
            }
            // OrderBy is stable, so equal versions retain installation priority.
            return found.OrderByDescending(a => a.Release.Api);
        }

        // Some dependencies are resolved only on the first GetProcesses call.
        // Materialize once per candidate and never retry a real attachment.
        internal static AssemblyLoader LoadForSession(IEnumerable<AssemblyLoader> installed, TiaRelease release,
            out object[] processes, Func<AssemblyLoader, IEnumerable<object>> enumerate = null)
        {
            object[] rows = null;
            var selected = LoadFirst(installed, release, candidate =>
            {
                if (enumerate == null) candidate.Load();
                try { rows = (enumerate == null ? candidate.Processes() : enumerate(candidate)).ToArray(); }
                catch (Exception ex) when (TiaSessionClient.AccessDenied(ex))
                {
                    throw new CollectorException("TIA_ACCESS_DENIED", "Cannot enumerate TIA processes.", ex);
                }
            });
            processes = rows;
            return selected;
        }

        internal static AssemblyLoader LoadFirst(IEnumerable<AssemblyLoader> installed, TiaRelease release,
            Action<AssemblyLoader> load)
        {
            Exception failure = null;
            foreach (var candidate in installed.Where(a => release.Matches(a.Release.Api)))
            {
                try
                {
                    load(candidate);
                    return candidate;
                }
                catch (Exception ex) when (Unavailable(ex) || ex is BadImageFormatException ||
                    ex is TypeLoadException || ex is ReflectionTypeLoadException || ex is MemberAccessException ||
                    ex is AmbiguousMatchException || ex is InvalidOperationException || ex is TargetInvocationException ||
                    ex is TypeInitializationException || ex is CollectorException { Code: "API_VERSION_MISMATCH" })
                {
                    Console.Error.WriteLine(release.ApiFolder + ": " + ex.GetBaseException().Message);
                    failure = ex;
                }
            }
            if (failure != null) System.Runtime.ExceptionServices.ExceptionDispatchInfo.Capture(failure).Throw();
            throw new CollectorException("OPENNESS_NOT_FOUND", "No .NET Framework PublicAPI for " + release.ApiFolder);
        }

        private static bool Unavailable(Exception ex) => ex is IOException || ex is UnauthorizedAccessException ||
            ex is System.Security.SecurityException || ex is System.Security.Cryptography.CryptographicException ||
            ex is ArgumentException || ex is NotSupportedException;

        private static string[] Children(string root, string pattern = "*")
        {
            try
            {
                return Directory.Exists(root) ? Directory.GetDirectories(root, pattern)
                    .OrderByDescending(p => p, StringComparer.OrdinalIgnoreCase).ToArray() : Array.Empty<string>();
            }
            catch (Exception ex) when (Unavailable(ex)) { return Array.Empty<string>(); }
        }

        private static IEnumerable<string> InstallRoots(Dictionary<string, TiaRelease> registrations)
        {
            string configured = Environment.GetEnvironmentVariable("TIA_OPENNESS_DIR");
            if (!string.IsNullOrWhiteSpace(configured))
            {
                foreach (string entry in configured.Split(Path.PathSeparator))
                {
                    string path = Environment.ExpandEnvironmentVariables(entry.Trim().Trim('"'));
                    if (Directory.Exists(path)) yield return Path.GetFullPath(path);
                }
                yield break;
            }

            var roots = new List<string>();
            foreach (var view in new[] { RegistryView.Registry64, RegistryView.Registry32 })
            {
                try
                {
                    using (var machine = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, view))
                    using (var automation = machine.OpenSubKey(@"SOFTWARE\Siemens\Automation"))
                    {
                        using (var openness = automation?.OpenSubKey("Openness"))
                            foreach (string version in SubKeys(openness))
                                using (var api = TryOpen(openness, version + @"\PublicAPI")) ReadLocations(api, roots, registrations);
                        using (var products = automation?.OpenSubKey("_InstalledSW"))
                            foreach (string name in SubKeys(products).Where(s => s.StartsWith("TIAP", StringComparison.OrdinalIgnoreCase)))
                                using (var global = TryOpen(products, name + @"\Global")) ReadLocations(global, roots);
                    }
                }
                catch (Exception ex) when (Unavailable(ex)) { Console.Error.WriteLine(view + ": " + ex.Message); }
            }
            foreach (var kind in new[] { Environment.SpecialFolder.ProgramFiles, Environment.SpecialFolder.ProgramFilesX86 })
            {
                string baseDir = Environment.GetFolderPath(kind);
                if (baseDir.Length != 0) roots.AddRange(Children(Path.Combine(baseDir, "Siemens", "Automation"), "Portal*"));
            }
            foreach (string root in roots.Distinct(StringComparer.OrdinalIgnoreCase)) yield return root;
        }

        private static string[] SubKeys(RegistryKey key)
        {
            try { return key?.GetSubKeyNames() ?? Array.Empty<string>(); }
            catch (Exception ex) when (Unavailable(ex)) { return Array.Empty<string>(); }
        }

        private static RegistryKey TryOpen(RegistryKey key, string name)
        {
            try { return key.OpenSubKey(name); }
            catch (Exception ex) when (Unavailable(ex)) { return null; }
        }

        internal static TiaRelease RegisteredRelease(string component, string version, string token)
        {
            if (!Version.TryParse(version, out var api)) return null;
            var release = TiaRelease.ForApi(api);
            return release?.PublicKeyToken != null && string.Equals(component, RootName(release), StringComparison.OrdinalIgnoreCase) &&
                release.PublicKeyToken.Equals(token, StringComparison.OrdinalIgnoreCase) ? release : null;
        }

        internal static bool AbsoluteInstallPath(string path) =>
            path.Length >= 3 && ((path[1] == ':' && (path[2] == '\\' || path[2] == '/') &&
            ((path[0] >= 'A' && path[0] <= 'Z') || (path[0] >= 'a' && path[0] <= 'z'))) ||
            path.StartsWith(@"\\", StringComparison.Ordinal));

        private static void ReadLocations(RegistryKey key, List<string> folders,
            Dictionary<string, TiaRelease> registrations = null)
        {
            if (key == null) return;
            try
            {
                foreach (string name in key.GetValueNames())
                {
                    if (name.Length > 0 && !name.StartsWith(Prefix, StringComparison.OrdinalIgnoreCase) &&
                        !name.Equals("Path", StringComparison.OrdinalIgnoreCase)) continue;
                    if (!(key.GetValue(name) is string path)) continue;
                    path = path.Trim().Trim('"');
                    if (!AbsoluteInstallPath(path)) continue;
                    if (File.Exists(path))
                    {
                        path = Path.GetFullPath(path);
                        if (registrations != null && (name.Equals(Prefix, StringComparison.OrdinalIgnoreCase) ||
                            name.Equals(BaseName, StringComparison.OrdinalIgnoreCase)))
                        {
                            var release = RegisteredRelease(name, key.GetValue("AssemblyVersion") as string,
                                key.GetValue("PublicKeyToken") as string);
                            if (registrations.TryGetValue(path, out var prior) && prior?.Key != release?.Key)
                                release = null;
                            registrations[path] = release;
                            if (release == null) continue;
                        }
                        path = Path.GetDirectoryName(path);
                    }
                    if (Directory.Exists(path)) folders.Add(path);
                }
            }
            catch (Exception ex) when (Unavailable(ex)) { Console.Error.WriteLine(ex.Message); }
            foreach (string sub in SubKeys(key))
                using (var child = TryOpen(key, sub)) ReadLocations(child, folders, registrations);
        }

        internal static IEnumerable<string> ApiLocations(string folder)
        {
            // Allow an override pointing to the host, PublicAPI, a version folder,
            // or a concrete target framework. Probe sibling APIs under PublicAPI.
            var current = new DirectoryInfo(folder);
            var parent = current;
            while (parent != null && !parent.Name.Equals("PublicAPI", StringComparison.OrdinalIgnoreCase))
                parent = parent.Parent;
            string api = parent?.FullName ?? Path.Combine(current.FullName, "PublicAPI");
            foreach (string location in new[] { current.FullName, api }.Concat(Children(api)).Concat(Children(current.FullName, "V*")))
            {
                foreach (string framework in new[] { "net48", "net472", "netstandard2.0" })
                    yield return Path.Combine(location, framework);
                yield return location;
            }
        }

        private static AssemblyName ReadIdentity(string path)
        {
            if (!File.Exists(path)) return null;
            try { return AssemblyName.GetAssemblyName(path); }
            catch (Exception ex) when (ex is BadImageFormatException || Unavailable(ex)) { return null; }
        }

        private static string RootName(TiaRelease release) => release.Modular ? BaseName : Prefix;

        private static bool MatchesPart(TiaRelease release, string name, AssemblyName id)
        {
            if (release.PublicKeyToken == null || id?.Name != name || !release.Matches(id.Version) ||
                !string.IsNullOrEmpty(id.CultureName) ||
                (name != RootName(release) && !(release.Modular && name == StepName))) return false;
            var token = id.GetPublicKeyToken();
            return token != null && token.Length == 8 &&
                release.PublicKeyToken.Equals(BitConverter.ToString(token).Replace("-", ""), StringComparison.OrdinalIgnoreCase);
        }

        internal static AssemblyLoader Probe(TiaRelease release, string folder, Func<string, AssemblyName> read) =>
            Probe(release, folder, read, read(Path.Combine(folder, RootName(release) + ".dll")));

        private static AssemblyLoader Probe(TiaRelease release, string folder, Func<string, AssemblyName> read,
            AssemblyName root)
        {
            if (!MatchesPart(release, RootName(release), root)) return null;
            if (release.Modular && !MatchesPart(release, StepName, read(Path.Combine(folder, StepName + ".dll"))))
                return null;
            return new AssemblyLoader(release, folder, release.Modular);
        }

        internal static bool ReferencesBase(AssemblyName api, IEnumerable<AssemblyName> references)
        {
            var bases = references.Where(r => r.Name == BaseName).ToArray();
            return bases.Length == 1 && bases[0].FullName == api.FullName;
        }

        // LoadFrom unifies equal CLR identities even when a previous candidate
        // failed after loading only Base. LoadFile keeps each path distinct and
        // Resolve supplies its dependencies from the same candidate directory.
        private static Assembly LoadExact(string path, AssemblyName expected)
        {
            var part = Assembly.LoadFile(path);
            if (part.FullName != expected.FullName || !path.Equals(part.Location, StringComparison.OrdinalIgnoreCase))
                throw new CollectorException("API_VERSION_MISMATCH", path);
            return part;
        }

        private Assembly Resolve(object sender, ResolveEventArgs e)
        {
            var wanted = new AssemblyName(e.Name);
            if (!Release.Matches(wanted.Version) ||
                !(wanted.Name == Prefix || wanted.Name.StartsWith(Prefix + ".", StringComparison.Ordinal)) ||
                wanted.Name.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0) return null;
            // Session enumeration can advance to a second directory after the
            // first API bound but could not enumerate. Never mix those roots.
            var requester = e.RequestingAssembly;
            var source = requester?.GetName().Name;
            if ((source == Prefix || source?.StartsWith(Prefix + ".", StringComparison.Ordinal) == true) &&
                (requester.IsDynamic || !Path.Combine(directory, source + ".dll").Equals(
                    requester.Location, StringComparison.OrdinalIgnoreCase)))
                return null;
            if ((wanted.Name == Prefix || wanted.Name == BaseName || wanted.Name == StepName) &&
                !MatchesPart(Release, wanted.Name, wanted)) return null;
            string path = Path.Combine(directory, wanted.Name + ".dll");
            if (ReadIdentity(path)?.FullName != wanted.FullName) return null;
            return LoadExact(path, wanted);
        }

        internal void Load() => _ = loaded.Value;

        private bool LoadOnce()
        {
            AppDomain.CurrentDomain.AssemblyResolve += Resolve;
            try
            {
                BindApi();
                return true;
            }
            catch
            {
                AppDomain.CurrentDomain.AssemblyResolve -= Resolve;
                throw;
            }
        }

        private void BindApi()
        {
            AssemblyName CheckPart(string name)
            {
                string path = Path.Combine(directory, name + ".dll");
                var identity = AssemblyName.GetAssemblyName(path);
                if (!MatchesPart(Release, name, identity))
                    throw new CollectorException("API_VERSION_MISMATCH", path);
                return identity;
            }
            // Recheck both files before loading either one. A daemon may have
            // discovered these paths long before its first request.
            if (modular != Release.Modular) throw new CollectorException("API_VERSION_MISMATCH", directory);
            var root = CheckPart(RootName(Release));
            var module = modular ? CheckPart(StepName) : null;
            var api = LoadExact(Path.Combine(directory, root.Name + ".dll"), root);
            var step = modular ? LoadExact(Path.Combine(directory, StepName + ".dll"), module) : api;
            if (modular && !ReferencesBase(api.GetName(), step.GetReferencedAssemblies()))
                throw new CollectorException("API_VERSION_MISMATCH", directory);
            portal = api.GetType(Prefix + ".TiaPortal", true);
            plc = step.GetType(Prefix + ".SW.PlcSoftware", true);
            if (portal.Assembly != api || plc.Assembly != step)
                throw new CollectorException("API_VERSION_MISMATCH", directory);
            if (portal.GetMethod("GetProcesses", Type.EmptyTypes) == null)
                throw new MissingMethodException(portal.FullName, "GetProcesses");
            var container = api.GetType(Prefix + ".HW.Features.SoftwareContainer")
                ?? api.GetType(Prefix + ".HW.ISoftwareContainer", true);
            softwareProperty = container.GetProperty("Software")
                ?? throw new MissingMemberException(container.FullName, "Software");
            var provider = api.GetType(Prefix + ".IEngineeringServiceProvider", true);
            var service = provider.GetMethod("GetService", Type.EmptyTypes)
                ?? throw new MissingMethodException(provider.FullName, "GetService");
            getService = service.MakeGenericMethod(container);
            var unitProvider = step.GetType(Prefix + ".SW.Units.PlcUnitProvider");
            getUnitProvider = BindUnitProvider(service, unitProvider);
            exportOptions = ExportFlags(api.GetType(Prefix + ".ExportOptions", true));
        }

        internal static MethodInfo BindUnitProvider(MethodInfo service, Type unitProvider) =>
            unitProvider == null ? null : service.MakeGenericMethod(unitProvider);

        internal static object ExportFlags(Type type) => Enum.Parse(type,
            Enum.IsDefined(type, "WithReadOnly") ? "WithDefaults, WithReadOnly" : "WithDefaults");

        private IEnumerable<object> Processes() =>
            ((IEnumerable)portal.GetMethod("GetProcesses", Type.EmptyTypes).Invoke(null, null)).Cast<object>();

        internal object StartHeadless()
        {
            var mode = Enum.Parse(portal.Assembly.GetType(Prefix + ".TiaPortalMode", true), "WithoutUserInterface");
            return Activator.CreateInstance(portal, mode);
        }

        internal object PlcOf(object deviceItem)
        {
            object service = getService.Invoke(deviceItem, null);
            object software = service == null ? null : softwareProperty.GetValue(service);
            return plc.IsInstanceOfType(software) ? software : null;
        }

        internal object UnitProvider(object software)
        {
            if (getUnitProvider == null || !getUnitProvider.DeclaringType.IsInstanceOfType(software)) return null;
            return getUnitProvider.Invoke(software, null);
        }

        internal void Export(dynamic block, FileInfo output) => block.Export(output, (dynamic)exportOptions);
    }
}
