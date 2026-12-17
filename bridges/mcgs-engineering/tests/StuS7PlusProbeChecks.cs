// SPDX-License-Identifier: AGPL-3.0-only
// Compile with NativeChannelProbe and both shared role sources, /main:StuS7PlusProbeChecks.
// The release callback is synthetic. No UI module or driver is loaded.
using System;
using System.IO;
using System.Runtime.InteropServices;

internal static class StuS7PlusProbeChecks {
    private static int assertions;

    private static void Expect(bool condition, string label) {
        if (!condition) throw new Exception(label);
        assertions++;
    }

    private static void ExternalString(bool fail) {
        IntPtr memory = Marshal.AllocHGlobal(32);
        int releases = 0;
        bool caught = false;
        try {
            Action<IntPtr> release = pointer => {
                Expect(pointer == memory, "release gets the external payload");
                releases++;
            };
            try {
                int size = NativeChannelProbe.WithByteString(release, header => {
                    Marshal.WriteIntPtr(header, memory);
                    Marshal.WriteInt32(header, 16, 23);
                    Marshal.WriteInt32(header, 20, 31);
                    if (fail) throw new FormatException("synthetic decode error");
                    return 23;
                });
                Expect(size == 23, "field value retained");
            } catch (FormatException) { caught = true; }
            Expect(caught == fail && releases == 1, "external payload released exactly once");
        } finally { Marshal.FreeHGlobal(memory); }
    }

    private static void CheckInlineAndInvalid() {
        int releases = 0;
        Action<IntPtr> release = pointer => releases++;
        int capacity = NativeChannelProbe.WithByteString(release, header => {
            Marshal.WriteInt32(header, 16, 15);
            return Marshal.ReadInt32(header, 20);
        });
        Expect(capacity == 15 && releases == 0, "inline storage stays with header");
        foreach (int invalid in new[] { 0, 1, 2, 3 }) {
            bool refused = false;
            try {
                NativeChannelProbe.WithByteString(release, header => {
                    Marshal.WriteInt32(header, 20, 31);
                    if (invalid == 1) Marshal.WriteIntPtr(header, header);
                    if (invalid == 2) Marshal.WriteInt32(header, 16, 32);
                    if (invalid == 3) Marshal.WriteIntPtr(header, IntPtr.Add(header, 4));
                    return true;
                });
            } catch (InvalidDataException) { refused = true; }
            Expect(refused && releases == 0, "malformed string cannot invoke release");
        }
        bool used = false, rejected = false;
        try { NativeChannelProbe.WithByteString(null, header => used = true); }
        catch (InvalidDataException) { rejected = true; }
        Expect(rejected && !used, "no allocation callback without a verified release");
    }

    public static int Main() {
        try {
            Expect(IntPtr.Size == 4, "x86");
            ExternalString(false);
            ExternalString(true);
            CheckInlineAndInvalid();
            Console.WriteLine("Stu probe managed checks passed: " + assertions);
            return 0;
        } catch (Exception error) {
            Console.Error.WriteLine(error);
            return 1;
        }
    }
}
