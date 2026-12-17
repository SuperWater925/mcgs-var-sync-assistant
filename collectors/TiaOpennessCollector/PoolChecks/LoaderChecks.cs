// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;

namespace TiaOpennessCollector
{
    internal static partial class PoolChecks
    {
        // Synthetic PE identities only. No vendor assembly is built, copied or loaded.
        private const string CoreApi = "Siemens.Engineering";
        private const string BaseApi = CoreApi + ".Base";
        private const string StepApi = CoreApi + ".Step7";
        private const string LegacyToken = "d29ec89bac048f84";
        private const string V21Token = "29bfe5fdf4ba5d3b";

        private static AssemblyName ApiPart(string name, Version version, string token) =>
            new AssemblyName(name + ", Version=" + version + ", Culture=neutral, PublicKeyToken=" + token);

        private static void CheckApiIdentity(TiaRelease release, string folder)
        {
            var version = release.Api;
            var single = ApiPart(CoreApi, version, LegacyToken);
            var core = ApiPart(BaseApi, version, V21Token);
            var step = ApiPart(StepApi, version, V21Token);
            AssemblyLoader Probe(AssemblyName legacy, AssemblyName api, AssemblyName module) =>
                AssemblyLoader.Probe(release, folder, path => Path.GetFileNameWithoutExtension(path) switch
                {
                    CoreApi => legacy,
                    BaseApi => api,
                    StepApi => module,
                    _ => null
                });

            bool legacyRelease = new[] { "14sp1", "15", "15.1", "16", "17", "18", "19", "20" }.Contains(release.Key);
            Check((Probe(single, null, null)?.Release == release) == legacyRelease, "Legacy layout " + release.Key);
            Check((Probe(null, core, step)?.Release == release) == (release.Key == "21"), "Split layout " + release.Key);
            if (!legacyRelease && release.Key != "21") return;

            string name = legacyRelease ? CoreApi : BaseApi;
            string token = legacyRelease ? LegacyToken : V21Token;
            string other = legacyRelease ? V21Token : LegacyToken;
            AssemblyLoader WithRoot(AssemblyName root) =>
                legacyRelease ? Probe(root, null, null) : Probe(null, root, step);
            var badBuild = new Version(version.Major, version.Minor, version.Build == 1 ? 0 : 1, 0);
            var badRevision = new Version(version.Major, version.Minor, version.Build, 1);
            Check(WithRoot(ApiPart(name + ".Other", version, token)) == null, "Wrong root name accepted.");
            var satellite = ApiPart(name, version, token);
            satellite.CultureName = "en-US";
            Check(WithRoot(satellite) == null, "Non-neutral root accepted.");
            Check(WithRoot(ApiPart(name, version, "null")) == null, "Unsigned root accepted.");
            Check(WithRoot(ApiPart(name, version, other)) == null, "Wrong root token accepted.");
            Check(WithRoot(ApiPart(name, badBuild, token)) == null, "Wrong root build accepted.");
            Check(WithRoot(ApiPart(name, badRevision, token)) == null, "Wrong root revision accepted.");
            Check(AssemblyLoader.RegisteredRelease(name.ToLowerInvariant(), version.ToString(), token.ToUpperInvariant())?.Key == release.Key &&
                AssemblyLoader.RegisteredRelease(name, version.ToString(), other) == null &&
                AssemblyLoader.RegisteredRelease(name, badBuild.ToString(), token) == null,
                "Registry identity did not match the release allowlist.");
            if (legacyRelease) return;

            Check(Probe(null, null, step) == null && Probe(null, core, null) == null, "Half a module pair accepted.");
            Check(Probe(null, core, core) == null, "Wrong Step7 name accepted.");
            Check(Probe(null, core, ApiPart(StepApi, version, LegacyToken)) == null, "Wrong Step7 token accepted.");
            Check(Probe(null, core, ApiPart(StepApi, new Version(20, 0, 0, 0), V21Token)) == null,
                "Mixed major versions accepted.");
            Check(Probe(null, core, ApiPart(StepApi, badBuild, V21Token)) == null &&
                Probe(null, core, ApiPart(StepApi, badRevision, V21Token)) == null, "Mixed module versions accepted.");
            Check(AssemblyLoader.ReferencesBase(core, new[] { ApiPart(BaseApi, version, V21Token) }) &&
                !AssemblyLoader.ReferencesBase(core, Array.Empty<AssemblyName>()) &&
                !AssemblyLoader.ReferencesBase(core, new[] { ApiPart(BaseApi, badBuild, V21Token) }) &&
                !AssemblyLoader.ReferencesBase(core, new[] { ApiPart(BaseApi, version, LegacyToken) }),
                "Step7 must reference the exact selected Base identity.");
        }

        private static void ConstrainedService<T>() where T : class { }

        private static void CheckLoaderFallback(string folder)
        {
            var files = new Dictionary<string, AssemblyName>(StringComparer.OrdinalIgnoreCase);
            string ApiPath(string location, string part) =>
                Path.GetFullPath(Path.Combine(folder, "PublicAPI", location, part + ".dll"));
            var v15 = TiaRelease.ForProject("test.ap15");
            var minor = TiaRelease.ForProject("test.ap15_1");
            var v21 = TiaRelease.ForProject("test.ap21");
            files[ApiPath("V15", CoreApi)] = ApiPart(CoreApi, v15.Api, LegacyToken);
            files[ApiPath("V15/net472", CoreApi)] = ApiPart(CoreApi, v15.Api, LegacyToken);
            files[ApiPath("V15.1", CoreApi)] = ApiPart(CoreApi, minor.Api, LegacyToken);
            files[ApiPath("V14 SP1", CoreApi)] = ApiPart(CoreApi, new Version(14, 0, 0, 0), LegacyToken);
            files[ApiPath("V20", CoreApi)] = ApiPart(CoreApi, new Version(20, 0, 0, 0), V21Token);
            files[ApiPath("V24.3", CoreApi)] = ApiPart(CoreApi, new Version(24, 3, 0, 0), LegacyToken);
            foreach (string location in new[] { "V21/net48", "V21/net472" })
            {
                files[ApiPath(location, BaseApi)] = ApiPart(BaseApi, v21.Api, V21Token);
                files[ApiPath(location, StepApi)] = ApiPart(StepApi, v21.Api, V21Token);
            }
            files[ApiPath("V21", BaseApi)] = ApiPart(BaseApi, v21.Api, V21Token);
            files[ApiPath("V21/netstandard2.0", StepApi)] = ApiPart(StepApi, v21.Api, V21Token);
            var damaged = ApiPath("V15/net48", CoreApi);
            int badReads = 0;
            var installed = AssemblyLoader.Discover(new[] { folder, folder }, path =>
            {
                if (path.Equals(damaged, StringComparison.OrdinalIgnoreCase))
                {
                    badReads++;
                    throw new BadImageFormatException("Invalid PE header.");
                }
                return files.TryGetValue(path, out var id) ? id : null;
            }).ToList();
            Check(badReads == 1, "Discovery should skip a damaged PE and deduplicate paths.");
            Check(installed.Select(a => a.Release.Key).SequenceEqual(new[] { "21", "21", "15.1", "15", "15" }),
                "Wrong discovery order, duplicate path, cross-directory pair or untrusted release.");
            foreach (var release in new[] { v15, v21 })
            {
                var candidates = installed.Where(a => a.Release.Key == release.Key).ToArray();
                var attempts = new List<AssemblyLoader>();
                var selected = AssemblyLoader.LoadFirst(installed, release, candidate =>
                {
                    attempts.Add(candidate);
                    if (attempts.Count == 1) throw new BadImageFormatException("Damaged candidate.");
                });
                Check(attempts.SequenceEqual(candidates) && selected == candidates[1],
                    "Did not retry the second matching candidate for " + release.Key);
            }
            Check(AssemblyLoader.LoadFirst(installed, minor, _ => { }) == installed[2], "V15.1 routed to V15.");
            Expect("OPENNESS_NOT_FOUND", () => AssemblyLoader.LoadForSession(installed, TiaRelease.ForProject("test.ap18"), out _));
            Check(AssemblyLoader.AbsoluteInstallPath(@"C:\API") && AssemblyLoader.AbsoluteInstallPath(@"\\host\share") &&
                !AssemblyLoader.AbsoluteInstallPath(@"C:relative") && !AssemblyLoader.AbsoluteInstallPath(@"\relative"),
                "Registry path depends on the working directory.");
            IEnumerable<object> Deferred(AssemblyLoader loader)
            {
                if (loader == installed[0]) throw new TargetInvocationException(new FileNotFoundException("Dependency"));
                yield return loader;
            }
            var fallback = AssemblyLoader.LoadForSession(installed, v21, out var processes, Deferred);
            Check(fallback == installed[1] && processes.Single() == fallback, "Deferred dependency failure was not retried.");
            int denied = 0;
            Expect("TIA_ACCESS_DENIED", () => AssemblyLoader.LoadForSession(installed, v21, out _, candidate =>
            {
                denied++;
                throw new TargetInvocationException(new UnauthorizedAccessException());
            }));
            Check(denied == 1, "Access denial must not trigger another process enumeration.");
            int failures = 0;
            Expect("API_VERSION_MISMATCH", () => AssemblyLoader.LoadFirst(installed, v15, _ =>
            {
                failures++;
                throw new CollectorException("API_VERSION_MISMATCH", "Replaced file.");
            }));
            Check(failures == 2, "Failed candidates must never fall through to another release.");

            var service = typeof(PoolChecks).GetMethod(nameof(ConstrainedService), BindingFlags.Static | BindingFlags.NonPublic);
            Check(AssemblyLoader.BindUnitProvider(service, null) == null, "Legacy unit service must remain optional.");
            var usable = AssemblyLoader.LoadFirst(installed, v21, candidate =>
                AssemblyLoader.BindUnitProvider(service, candidate == installed[0] ? typeof(int) : typeof(string)));
            Check(usable == installed[1], "A present but unbindable unit provider must invalidate the candidate.");
        }
    }
}
