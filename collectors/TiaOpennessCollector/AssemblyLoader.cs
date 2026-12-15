using Microsoft.Win32;
using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;

namespace TiaOpennessCollector
{
    // The process may have to enumerate more than one generation of Portal.
    // Resolve by assembly identity, never by the newest installed DLL alone.
    internal sealed class AssemblyLoader
    {
        private const string Prefix = "Siemens.Engineering";
        private readonly string directory;
        internal readonly int Major;
        private Type portal, plc, container;
        private MethodInfo getService;
        private object exportOptions;

        private readonly Lazy<bool> loaded;

        private AssemblyLoader(int major, string folder)
        {
            Major = major;
            directory = folder;
            loaded = new Lazy<bool>(LoadOnce);
        }

        internal static IEnumerable<AssemblyLoader> Installed()
        {
            using (var hklm = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64))
            using (var root = hklm.OpenSubKey(@"SOFTWARE\Siemens\Automation\Openness"))
            {
                for (int major = 21; major >= 18; major--)
                {
                    var folders = new List<string>();
                    using (var key = root?.OpenSubKey(major + @".0\PublicAPI"))
                        ReadLocations(key, folders, 0);
                    string standard = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
                        "Siemens", "Automation", "Portal V" + major, "PublicAPI", "V" + major);
                    folders.Add(Path.Combine(standard, "net48"));
                    folders.Add(standard);
                    foreach (string folder in folders.Distinct(StringComparer.OrdinalIgnoreCase))
                    {
                        bool modular = File.Exists(Path.Combine(folder, Prefix + ".Base.dll"))
                            && File.Exists(Path.Combine(folder, Prefix + ".Step7.dll"));
                        string path = Path.Combine(folder, modular ? Prefix + ".Base.dll" : Prefix + ".dll");
                        if (!File.Exists(path) || AssemblyName.GetAssemblyName(path).Version.Major != major) continue;
                        yield return new AssemblyLoader(major, folder);
                        break;
                    }
                }
            }
        }

        private static void ReadLocations(RegistryKey key, List<string> folders, int depth)
        {
            if (key == null) return;
            foreach (string name in new[] { Prefix + ".Base", Prefix, "Path", "" })
            {
                string path = key.GetValue(name) as string;
                if (string.IsNullOrWhiteSpace(path) || !Path.IsPathRooted(path)) continue;
                if (File.Exists(path)) path = Path.GetDirectoryName(path);
                if (Directory.Exists(path))
                {
                    folders.Add(Path.Combine(path, "net48"));
                    folders.Add(path);
                }
            }
            if (depth == 2) return;
            foreach (string sub in key.GetSubKeyNames().Where(s => s == "net48" || char.IsDigit(s[0])))
                using (var next = key.OpenSubKey(sub)) ReadLocations(next, folders, depth + 1);
        }

        private Assembly Resolve(object sender, ResolveEventArgs e)
        {
            var wanted = new AssemblyName(e.Name);
            if (wanted.Version?.Major != Major ||
                !(wanted.Name == Prefix || wanted.Name.StartsWith(Prefix + ".", StringComparison.Ordinal)) ||
                wanted.Name.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0) return null;
            string path = Path.Combine(directory, wanted.Name + ".dll");
            if (!File.Exists(path) || AssemblyName.GetAssemblyName(path).FullName != wanted.FullName) return null;
            return Assembly.LoadFrom(path);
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
            var modular = File.Exists(Path.Combine(directory, Prefix + ".Base.dll")) &&
                          File.Exists(Path.Combine(directory, Prefix + ".Step7.dll"));
            if (Major == 21 && modular)
                LoadBuildApi();
            else
            {
                // V18-20 may be monolithic. Their types are not assignable to V21 types.
                var core = Assembly.LoadFrom(Path.Combine(directory, modular ? Prefix + ".Base.dll" : Prefix + ".dll"));
                var step = modular ? Assembly.LoadFrom(Path.Combine(directory, Prefix + ".Step7.dll")) : core;
                portal = core.GetType(Prefix + ".TiaPortal", true);
                plc = step.GetType(Prefix + ".SW.PlcSoftware", true);
            }
            var api = portal.Assembly;
            if (api.GetName().Version.Major != Major || plc.Assembly.GetName().Version.Major != Major)
                throw new CollectorException("API_VERSION_MISMATCH", directory);
            container = api.GetType(Prefix + ".HW.Features.SoftwareContainer", true);
            getService = api.GetType(Prefix + ".IEngineeringServiceProvider", true)
                .GetMethod("GetService", Type.EmptyTypes).MakeGenericMethod(container);
            exportOptions = Enum.Parse(api.GetType(Prefix + ".ExportOptions", true), "WithDefaults, WithReadOnly");
        }

        // Keep JIT binding of V21 references strictly after installing the resolver.
        [MethodImpl(MethodImplOptions.NoInlining)]
        private void LoadBuildApi()
        {
            portal = typeof(Siemens.Engineering.TiaPortal);
            plc = typeof(Siemens.Engineering.SW.PlcSoftware);
        }

        internal IEnumerable<object> Processes() =>
            ((IEnumerable)portal.GetMethod("GetProcesses", Type.EmptyTypes).Invoke(null, null)).Cast<object>();

        internal object StartHeadless()
        {
            var mode = Enum.Parse(portal.Assembly.GetType(Prefix + ".TiaPortalMode", true), "WithoutUserInterface");
            return Activator.CreateInstance(portal, mode);
        }

        internal object PlcOf(object deviceItem)
        {
            dynamic service = getService.Invoke(deviceItem, null);
            object software = service == null ? null : service.Software;
            return plc.IsInstanceOfType(software) ? software : null;
        }

        internal void Export(dynamic block, FileInfo output) => block.Export(output, (dynamic)exportOptions);
    }
}
