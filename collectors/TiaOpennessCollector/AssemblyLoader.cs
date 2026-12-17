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

        internal static IEnumerable<AssemblyLoader> Installed() => Discover(InstallRoots(), ReadIdentity);

        // Read PE identities first. A newer Portal may ship several older APIs.
        // Resolve still checks the full CLR reference identity for dependencies.
        internal static IEnumerable<AssemblyLoader> Discover(IEnumerable<string> roots, Func<string, AssemblyName> read)
        {
            var found = new Dictionary<string, AssemblyLoader>();
            var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (string folder in roots.SelectMany(ApiLocations))
            {
                if (!seen.Add(folder)) continue;
                foreach (string part in new[] { Prefix + ".Base", Prefix })
                {
                    var id = read(Path.Combine(folder, part + ".dll"));
                    if (id?.Name != part || id.Version == null) continue;
                    var release = TiaRelease.ForApi(id.Version);
                    if (found.ContainsKey(release.Key)) continue;
                    var loader = Probe(release, folder, read);
                    if (loader != null) found.Add(release.Key, loader);
                }
            }
            return found.Values.OrderByDescending(a => a.Release.Api);
        }

        private static bool Unavailable(Exception ex) => ex is IOException || ex is UnauthorizedAccessException ||
            ex is System.Security.SecurityException || ex is ArgumentException || ex is NotSupportedException;

        private static string[] Children(string root, string pattern = "*")
        {
            try
            {
                return Directory.Exists(root) ? Directory.GetDirectories(root, pattern)
                    .OrderByDescending(p => p, StringComparer.OrdinalIgnoreCase).ToArray() : Array.Empty<string>();
            }
            catch (Exception ex) when (Unavailable(ex)) { return Array.Empty<string>(); }
        }

        private static IEnumerable<string> InstallRoots()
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
                                using (var api = TryOpen(openness, version + @"\PublicAPI")) ReadLocations(api, roots);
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

        private static void ReadLocations(RegistryKey key, List<string> folders)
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
                    if (!Path.IsPathRooted(path)) continue;
                    if (File.Exists(path)) path = Path.GetDirectoryName(path);
                    if (Directory.Exists(path)) folders.Add(path);
                }
            }
            catch (Exception ex) when (Unavailable(ex)) { Console.Error.WriteLine(ex.Message); }
            foreach (string sub in SubKeys(key))
                using (var child = TryOpen(key, sub)) ReadLocations(child, folders);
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

        internal static AssemblyLoader Probe(TiaRelease release, string folder, Func<string, AssemblyName> read)
        {
            bool Matches(string name)
            {
                var id = read(Path.Combine(folder, name + ".dll"));
                return id?.Name == name && release.Matches(id.Version);
            }
            bool split = Matches(Prefix + ".Base") && Matches(Prefix + ".Step7");
            return split || Matches(Prefix) ? new AssemblyLoader(release, folder, split) : null;
        }

        private Assembly Resolve(object sender, ResolveEventArgs e)
        {
            var wanted = new AssemblyName(e.Name);
            if (!Release.Matches(wanted.Version) ||
                !(wanted.Name == Prefix || wanted.Name.StartsWith(Prefix + ".", StringComparison.Ordinal)) ||
                wanted.Name.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0) return null;
            string path = Path.Combine(directory, wanted.Name + ".dll");
            if (ReadIdentity(path)?.FullName != wanted.FullName) return null;
            var loadedAssembly = Assembly.LoadFrom(path);
            return loadedAssembly.FullName == wanted.FullName ? loadedAssembly : null;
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
            Assembly LoadPart(string name)
            {
                string path = Path.Combine(directory, name + ".dll");
                var identity = AssemblyName.GetAssemblyName(path);
                if (identity.Name != name || !Release.Matches(identity.Version))
                    throw new CollectorException("API_VERSION_MISMATCH", directory);
                var part = Assembly.LoadFrom(path);
                if (part.FullName != identity.FullName)
                    throw new CollectorException("API_VERSION_MISMATCH", directory);
                return part;
            }
            var api = LoadPart(modular ? Prefix + ".Base" : Prefix);
            var step = modular ? LoadPart(Prefix + ".Step7") : api;
            portal = api.GetType(Prefix + ".TiaPortal", true);
            plc = step.GetType(Prefix + ".SW.PlcSoftware", true);
            if (!Release.Matches(portal.Assembly.GetName().Version) || !Release.Matches(plc.Assembly.GetName().Version))
                throw new CollectorException("API_VERSION_MISMATCH", directory);
            var container = api.GetType(Prefix + ".HW.Features.SoftwareContainer")
                ?? api.GetType(Prefix + ".HW.ISoftwareContainer", true);
            softwareProperty = container.GetProperty("Software")
                ?? throw new MissingMemberException(container.FullName, "Software");
            var service = api.GetType(Prefix + ".IEngineeringServiceProvider", true).GetMethod("GetService", Type.EmptyTypes);
            getService = service.MakeGenericMethod(container);
            var unitProvider = step.GetType(Prefix + ".SW.Units.PlcUnitProvider");
            if (unitProvider != null)
            {
                try { getUnitProvider = service.MakeGenericMethod(unitProvider); }
                catch (ArgumentException ex) { Console.Error.WriteLine("Software units: " + ex.Message); }
            }
            exportOptions = ExportFlags(api.GetType(Prefix + ".ExportOptions", true));
        }

        internal static object ExportFlags(Type type) => Enum.Parse(type,
            Enum.IsDefined(type, "WithReadOnly") ? "WithDefaults, WithReadOnly" : "WithDefaults");

        internal IEnumerable<object> Processes() =>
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
