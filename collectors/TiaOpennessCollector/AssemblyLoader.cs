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
        private MethodInfo getService;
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
            var automation = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
                "Siemens", "Automation");
            using (var hklm = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64))
            using (var root = hklm.OpenSubKey(@"SOFTWARE\Siemens\Automation\Openness"))
            {
                var locations = new Dictionary<string, List<string>>();
                foreach (var host in TiaRelease.All)
                {
                    var folders = locations[host.Key] = new List<string>();
                    using (var key = root?.OpenSubKey(host.RegistryVersion + @"\PublicAPI"))
                        ReadLocations(key, folders, 0);
                    folders.Add(Path.Combine(automation, host.Portal, "PublicAPI"));
                }
                foreach (var release in TiaRelease.All)
                {
                    // An installation may include older APIs. Check the native host
                    // first, then newer hosts. Never infer a release from its host.
                    var hosts = TiaRelease.All.Where(r => r.Api >= release.Api).Reverse();
                    var candidates = hosts.SelectMany(h => locations[h.Key])
                        .SelectMany(folder => ApiLocations(folder, release))
                        .Distinct(StringComparer.OrdinalIgnoreCase);
                    foreach (string folder in candidates)
                    {
                        var loader = Probe(release, folder, ReadIdentity);
                        if (loader == null) continue;
                        yield return loader;
                        break;
                    }
                }
            }
        }

        internal static IEnumerable<string> ApiLocations(string folder, TiaRelease release)
        {
            var parent = new DirectoryInfo(folder);
            while (parent != null && !parent.Name.Equals("PublicAPI", StringComparison.OrdinalIgnoreCase))
                parent = parent.Parent;
            if (parent != null)
            {
                var api = Path.Combine(parent.FullName, release.ApiFolder);
                yield return Path.Combine(api, "net48");
                yield return api;
            }
            yield return Path.Combine(folder, "net48");
            yield return folder;
        }

        private static void ReadLocations(RegistryKey key, List<string> folders, int depth)
        {
            if (key == null) return;
            foreach (string name in new[] { Prefix + ".Base", Prefix, "Path", "" })
            {
                string path = key.GetValue(name) as string;
                if (string.IsNullOrWhiteSpace(path) || !Path.IsPathRooted(path)) continue;
                if (File.Exists(path)) path = Path.GetDirectoryName(path);
                if (Directory.Exists(path)) folders.Add(path);
            }
            if (depth == 2) return;
            foreach (string sub in key.GetSubKeyNames().Where(s => s.Equals("net48", StringComparison.OrdinalIgnoreCase)
                || Version.TryParse(s, out _)))
                using (var next = key.OpenSubKey(sub)) ReadLocations(next, folders, depth + 1);
        }

        private static AssemblyName ReadIdentity(string path)
        {
            if (!File.Exists(path)) return null;
            try { return AssemblyName.GetAssemblyName(path); }
            catch (Exception ex) when (ex is BadImageFormatException || ex is IOException ||
                                        ex is UnauthorizedAccessException) { return null; }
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
            getService = api.GetType(Prefix + ".IEngineeringServiceProvider", true)
                .GetMethod("GetService", Type.EmptyTypes).MakeGenericMethod(container);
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

        internal void Export(dynamic block, FileInfo output) => block.Export(output, (dynamic)exportOptions);
    }
}
