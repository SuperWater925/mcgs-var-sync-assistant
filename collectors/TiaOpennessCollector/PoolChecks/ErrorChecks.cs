// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Collections;
using System.Collections.Generic;
using System.ComponentModel;
using System.IO;
using System.Linq;
using System.Reflection;

namespace TiaOpennessCollector
{
    internal static partial class PoolChecks
    {
        internal sealed class InaccessibleProcess
        {
            public FileInfo ProjectPath => throw new UnauthorizedAccessException();
        }

        private static void ErrorChecks()
        {
            void Verify(Exception error, string expectedCode, string expectedMessage, params string[] expectedPaths)
            {
                var json = Program.Failure(error, "inspect", out string code);
                var fields = (Dictionary<string, object>)Json.Codec.DeserializeObject(json);
                Check(Equals(fields["ok"], false) && Equals(fields["schema"], Json.Schema) &&
                    Equals(fields["command"], "inspect"), "Invalid failure envelope for " + expectedCode);
                Check(code == expectedCode && Equals(fields["error_code"], code),
                    "Failure code changed for " + expectedCode);
                Check(Equals(fields["error"], expectedMessage), "Wrong failure message for " + expectedCode);
                Check(fields["open_projects"] is IList paths && paths.Cast<string>().SequenceEqual(expectedPaths),
                    "Missing or incorrect project array for " + expectedCode);
            }

            const string keyword = @"C:\Ambiguous Pro DB or table\Access denied\未打开.ap21";
            string longPath = @"C:\A\" + new string('长', 150) + "\\" + new string('中', 150) + @"\工程.AP15_1";
            const string other = @"D:\B\拒绝访问.als19";
            const string share = @"\\example\share\工程.ams20";
            var missing = new CollectorException("PROJECT_NOT_OPEN", "No open TIA project matches " + keyword)
            {
                OpenProjects = new[] { other, longPath, longPath.ToLowerInvariant(), @"d:/b/拒绝访问.ALS19",
                    null, "", "  ", "relative.ap20", @"C:relative.ap20", @"\rooted.ap20", @"\\host\file.ap20",
                    @"C:\bad.ap20.txt", @"C:\bad.zap15_2_3", @"C:\bad*.ap20", @"C:\bad:stream.ap20",
                    "C:\\bad\0.ap21", "C:\\bad\r\n.ap21", "C:\\bad.ap21\t", "C:\\bad\u007f.ap21" }
            };
            Verify(new TargetInvocationException(new TargetInvocationException(missing)),
                "PROJECT_NOT_OPEN", missing.Message, longPath, other);
            Verify(new InvalidOperationException("Access denied", missing),
                "PROJECT_NOT_OPEN", missing.Message, longPath, other);
            Verify(new CollectorException("PROJECT_NOT_OPEN", keyword) { OpenProjects = Array.Empty<string>() },
                "PROJECT_NOT_OPEN", keyword);
            Verify(new CollectorException("PROJECT_CHANGED", keyword, new UnauthorizedAccessException()),
                "PROJECT_CHANGED", keyword);
            Verify(new CollectorException("TIA_ACCESS_DENIED", "Denied by TIA", new IOException("disk")),
                "TIA_ACCESS_DENIED", "Denied by TIA");
            Verify(new TargetInvocationException(new Win32Exception(5, "Win32 failure")),
                "TIA_ACCESS_DENIED", "Win32 failure");
            Verify(new UnauthorizedAccessException("Denied"), "TIA_ACCESS_DENIED", "Denied");
            Verify(new Exception("拒绝访问"), "TIA_ACCESS_DENIED", "拒绝访问");
            Verify(new IOException("disk"), "IO_ERROR", "disk");
            Verify(new Exception("unclassified"), "OPENNESS_ERROR", "unclassified");
            Check(Program.NormalizeOpenProjects(new[] { @"\\?\UNC\example\share\工程.ams20", share })
                .SequenceEqual(new[] { share }), "UNC project paths must deduplicate without contacting the share.");
            Check(Program.NormalizeOpenProjects(new[] { @"  C:/Lab/Archive.ZAP21  ", @"\\?\C:\Lab\archive.zap21" })
                .SequenceEqual(new[] { @"C:\Lab\Archive.ZAP21" }), "Drive paths should normalize before deduplication.");

            var api = new AssemblyLoader(TiaRelease.ForProject(First), Sample, true);
            using (var client = new TiaSessionClient(api, new Options { Project = First }))
            {
                var readable = new FakeProcess { ProjectPath = new FileInfo(Second) };
                var denied = Expect("TIA_ACCESS_DENIED", () =>
                    client.Connect(new object[] { new InaccessibleProcess(), readable }, false));
                Verify(denied, "TIA_ACCESS_DENIED", denied.Message, Second);
                var target = new FakeProcess { ProjectPath = new FileInfo(First), Denial = new UnauthorizedAccessException() };
                var attach = Expect("TIA_ACCESS_DENIED", () => client.Connect(new[] { readable, target }, false));
                Verify(attach, "TIA_ACCESS_DENIED", attach.Message, First, Second);
            }

            var candidates = new List<AssemblyLoader> { api, new AssemblyLoader(api.Release, Sample + "-alt", true),
                new AssemblyLoader(TiaRelease.ForProject("demo.ap15_1"), Sample, false),
                new AssemblyLoader(TiaRelease.ForProject("demo.ap15"), Sample, false) };
            var ready = (Dictionary<string, object>)Json.Codec.DeserializeObject(Daemon.Ready(1, candidates));
            Check(ready["installed_version_keys"] is IList keys &&
                keys.Cast<string>().SequenceEqual(new[] { "21", "15.1", "15" }),
                "The daemon must advertise each version key once without losing minor versions.");
        }
    }
}
