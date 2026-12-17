"""Detached S7Plus selection and readback, without loading a vendor driver."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts"


def setUpModule():
    global probe
    unittest.addModuleCleanup(sys.path.__setitem__, slice(None), sys.path[:])
    sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "native")]
    import s7plus_native_source as probe


PATHS = ("Line-A.Blocks.控制 - 一组.DB.Level", "Line-A.Blocks.控制 - 一组.DB.Pump[3].Run")


def transcript():
    meta, rows = [], []
    for i, path in enumerate(PATHS):
        comment = r"测试\t量程\\状态\n"
        meta.append(f"meta\t{path}\t0\t0\t{i}\t{comment}\t{path}\t{path}\t{path}\tBool")
        rows.append(f"record\t{i}\t{path}\t{path}\tLine_A_电机{i}\t{comment}\t0\t-1\t-1\t1\t{i*2}\t1")
    return "\r\n".join([*meta, "selected_channel_count=2", *rows]).encode("utf-8-sig")


class NativeChannelTests(unittest.TestCase):
    def test_unicode_paths_array_and_directions_survive_dto_round_trip(self):
        rows = probe._records(transcript(), set(PATHS))
        self.assertEqual([(r.path, r.access, r.is_array_element) for r in rows],
                         [(PATHS[0], 0, False), (PATHS[1], 2, True)])
        self.assertEqual(rows[1].hmi_name, "Line_A_电机1")
        self.assertEqual(rows[0].comment, "测试\t量程\\状态\n")

    def test_absent_or_contradictory_native_evidence_is_never_filled_in(self):
        with self.assertRaisesRegex(probe.CodecError, "expected=2.*records=0.*missing=2"):
            probe._records(b"selected_channel_count=0\r\n", set(PATHS))
        data = transcript()
        for source, target in ((b"selected_channel_count=2", b"selected_channel_count=1"),
                               (b"meta\t", b"missing\t"), (b"record\t0", b"record\t1"),
                               (b"Line-A.", b"Line_A."), (b"\t1\t2\t1", b"\t1\t3\t1"),
                               (b"\\t", b"\\n")):
            with self.subTest(source=source), self.assertRaises(probe.CodecError):
                probe._records(data.replace(source, target, 1), set(PATHS))

    def test_probe_crash_or_timeout_keeps_diagnostics_and_rejects_partial_output(self):
        args = ["NativeChannelProbe.exe", "input.tree", "@query.txt"]
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "output.tsv"
            result = subprocess.CompletedProcess(args, 0xC0000005, b"partial", b"error")
            with patch.object(probe.subprocess, "run", return_value=result), self.assertRaisesRegex(
                    probe.CodecError, "0xC0000005.*native access violation"):
                probe._execute(args, Path(folder), log, 60, metadata=True)
            self.assertEqual(log.read_bytes(), result.stdout)
            self.assertEqual(log.with_suffix(".stderr.log").read_bytes(), result.stderr)
            timeout = subprocess.TimeoutExpired(args, 60, b"timed", b"out")
            with patch.object(probe.subprocess, "run", side_effect=timeout), self.assertRaisesRegex(
                    probe.CodecError, "timed out during detached channel readback"):
                probe._execute(args, Path(folder), log, 60, metadata=True)
            self.assertEqual(log.read_bytes(), timeout.stdout)

    @unittest.skipUnless(os.name == "nt", "Requires the x86 .NET Framework compiler")
    def test_x86_cstring_selection_requires_no_tree_row_and_unwinds_on_failure(self):
        compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework/v4.0.30319/csc.exe"
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "Check.cs"
            source.write_text(MANAGED, encoding="utf-8-sig")
            exe = source.with_suffix(".exe")
            for cmd in ([compiler, "/nologo", "/platform:x86", "/warnaserror", "/main:Check",
                         "/reference:System.Core.dll", f"/out:{exe}", source,
                         probe.PROBES / "NativeChannelProbe.cs", *probe.PROBE_DEPENDENCIES], [exe]):
                result = subprocess.run(cmd, cwd=folder, capture_output=True, timeout=60,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


# Emulate only the MFC string header and the selection call. No tree pointer
# exists in this harness, so a valid native selection cannot depend on a row lookup.
MANAGED = r"""
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

class Check {
    static int Main() {
        var paths = new [] {"Line-A.Blocks.控制组.DB.X", "Line-A.Blocks.控制组.DB.Axis[2].Y"};
        if (IntPtr.Size != 4) return 1;
        foreach (string mode in new [] {"ok", "empty", "corrupt", "rejected", "exception"}) {
            int created = 0, selected = 0, described = 0, destroyed = 0;
            bool refused = false;
            var device = new IntPtr(42);
            IntPtr memory = Marshal.AllocHGlobal(512);
            try {
                NativeChannelProbe.SelectPaths(paths, device,
                    s => { created++; return s; },
                    (s, p) => {
                        byte[] text = Encoding.Unicode.GetBytes(p + "\0");
                        Marshal.WriteInt32(memory, 4, p.Length);
                        Marshal.WriteInt32(memory, 8, mode == "corrupt" ? 1 : p.Length);
                        Marshal.Copy(text, 0, IntPtr.Add(memory, 16), text.Length);
                        Marshal.WriteIntPtr(s, mode == "empty" ? IntPtr.Zero : IntPtr.Add(memory, 16));
                        return s;
                    },
                    s => { destroyed++; },
                    (dev, s) => {
                        if (dev != device || Marshal.PtrToStringUni(Marshal.ReadIntPtr(s)) != paths[selected++])
                            throw new Exception("incorrect device or wide path");
                        return mode == "rejected" ? 0x100 : 0x101;
                    },
                    p => {
                        if (p != paths[described++] || selected != described)
                            throw new Exception("metadata out of sequence");
                        if (mode == "exception") throw new InvalidDataException();
                    });
            } catch (InvalidDataException) { refused = true; }
            finally { Marshal.FreeHGlobal(memory); }
            if (created != 1 || destroyed != 1 || refused != (mode != "ok")) return 2;
            if (selected != (mode == "ok" ? 2 : mode == "empty" || mode == "corrupt" ? 0 : 1)) return 3;
            if (described != (mode == "ok" ? 2 : mode == "exception" ? 1 : 0)) return 4;
        }
        return 0;
    }
}
"""
