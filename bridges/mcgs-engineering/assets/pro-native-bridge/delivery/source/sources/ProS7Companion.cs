using System;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using McgsInternalBridge;

internal sealed partial class ProS7RoleBinding
{
    private const int ApiStorageBytes = 0x3a0;
    private const uint SearchDllLoadDirectory = 0x100;
    private const uint SearchApplicationDirectory = 0x200;
    private const uint SearchSystem32 = 0x800;

    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    private delegate int OriginalCompanionInitialize(IntPtr owner, IntPtr dllPath);

    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    private delegate void OriginalCompanionRelease(IntPtr owner);

    [DllImport("kernel32.dll", EntryPoint = "LoadLibraryExW", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern IntPtr LoadCompanionModule(string fileName, IntPtr file, uint flags);

    [DllImport("kernel32.dll", EntryPoint = "GetModuleHandleExW", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool AcquireCompanionModule(uint flags, string fileName, out IntPtr module);

    [DllImport("kernel32.dll", EntryPoint = "FreeLibrary", ExactSpelling = true, SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool FreeCompanionModule(IntPtr module);

    internal bool CompanionInitializedForRequest { get; private set; }
    internal int? CompanionActivationStatus { get; private set; }

    internal IDisposable EnsureCompanion()
    {
        Check(UiBase != IntPtr.Zero && ag != null, "S7Plus companion requires the live, verified driver image.");
        string sibling = Path.Combine(Path.GetDirectoryName(path), "AGLink40.dll");
        Check((File.GetAttributes(sibling) & (FileAttributes.Directory | FileAttributes.ReparsePoint)) == 0,
            "S7Plus companion is not a regular driver-sibling file.");

        IntPtr existing;
        if (AcquireCompanionModule(0, sibling, out existing))
        {
            using (var guarded = new CompanionLease(this, existing))
            {
                VerifyCompanionModule(existing, sibling);
                return guarded.Transfer();
            }
        }

        LocateCompanionRoles();
        var initialize = (OriginalCompanionInitialize)Marshal.GetDelegateForFunctionPointer(
            Bound("CompanionInitialize"), typeof(OriginalCompanionInitialize));
        var release = (OriginalCompanionRelease)Marshal.GetDelegateForFunctionPointer(
            Bound("CompanionRelease"), typeof(OriginalCompanionRelease));

        // The platform owns the absolute module reference. The driver's original
        // initializer separately owns its API table and runs its activation path.
        IntPtr preloaded = LoadCompanionModule(sibling, IntPtr.Zero,
            SearchDllLoadDirectory | SearchApplicationDirectory | SearchSystem32);
        if (preloaded == IntPtr.Zero)
            throw new InvalidOperationException("Unable to load the exact S7Plus AGLink companion. Win32 error " +
                Marshal.GetLastWin32Error() + ".");
        using (var guarded = new CompanionLease(this, preloaded))
        {
            VerifyCompanionModule(preloaded, sibling);
            IntPtr api = Marshal.AllocHGlobal(ApiStorageBytes);
            guarded.OwnApi(api, release);
            Marshal.Copy(new byte[ApiStorageBytes], 0, api, ApiStorageBytes);
            IntPtr nativePath = Marshal.StringToHGlobalUni(sibling);
            try
            {
                int activation = initialize(api, nativePath);
                CompanionActivationStatus = activation;
                // The vendor returns small nonnegative license classes as well as zero.
                // The native symbol read still verifies its own authorization and status.
                Check(Marshal.ReadIntPtr(api) == preloaded && activation >= 0,
                    "The original S7Plus companion initializer did not activate its exact sibling (status 0x" +
                    unchecked((uint)activation).ToString("X8") + ").");
                CompanionInitializedForRequest = true;
                return guarded.Transfer();
            }
            finally { Marshal.FreeHGlobal(nativePath); }
        }
    }

    private void VerifyCompanionModule(IntPtr module, string sibling)
    {
        RequireModulePath(module, sibling);
        foreach (string name in new[] {
            "AGL_Activate", "AGL_Symbolic_LoadTIAProjectSymbols",
            "AGL_Symbolic_LoadAGLinkSymbolsFromFile", "AGL_Symbolic_SaveAGLinkSymbolsToFile",
            "AGL_Symbolic_FreeHandle",
        })
        {
            Export(ag, module, name);
            ag.VerifyLoaded(module, new Site { Rva = ag.ExportRva(name), Length = 12, Code = true });
        }
    }

    internal void LocateCompanionRoles()
    {
        if (roles.ContainsKey("CompanionInitialize"))
            return;

        int initializer = Code("CompanionInitialize",
            "55 8B EC 83 EC 28 A1 ?? ?? ?? ?? 33 C5 89 45 FC 8B 45 08 57 50 8B F9 FF 15 ?? ?? ?? ?? 89 45 D8 85 C0 0F 84 ?? ?? ?? ?? 53 56 8B 35 ?? ?? ?? ?? 68 ?? ?? ?? ?? 50 89 07 B3 01 FF D6 33 C9");
        int loadLibrary = ui.ImportName("kernel32.dll", "LoadLibraryW");
        int getProcAddress = ui.ImportName("kernel32.dll", "GetProcAddress");
        int activateLiteral = Unique(ui.Find(Encoding.ASCII.GetBytes("AGL_Activate\0")
            .Select(value => (int)value).ToArray(), false), "original companion activation literal");
        Check(ui.HasRelocatedTarget(initializer + 25, loadLibrary) &&
            ui.HasRelocatedTarget(initializer + 44, getProcAddress) &&
            ui.HasRelocatedTarget(initializer + 49, activateLiteral),
            "The original S7Plus companion loader or activation witness differs.");

        int earlyExit = checked(initializer + 40 + ui.Displacement(initializer + 36));
        ExpectCode("CompanionActivationCall", earlyExit - 0x2f,
            "0F 57 C0 8D 45 DC 50 8B CF 88 55 DC 66 0F D6 45 DD 66 0F D6 45 E5 66 0F D6 45 ED 89 55 F5 88 55 F9 E8 ?? ?? ?? ?? 8D 45 DC 50 8B 47 08 FF D0 8B 4D FC 33 CD 5F E8 ?? ?? ?? ?? 8B E5 5D C2 04 00");
        int release = Code("CompanionRelease",
            "56 8B F1 8B 06 85 C0 0F 84 ?? ?? ?? ?? 50 FF 15 ?? ?? ?? ?? C7 46 08 00 00 00 00 C7 46 0C 00 00 00 00 C7 46 10 00 00 00 00");
        Check(ui.HasRelocatedTarget(release + 16, ui.ImportName("kernel32.dll", "FreeLibrary")),
            "The original S7Plus companion release is missing its FreeLibrary witness.");
        int releaseTail = checked(release + 13 + ui.Displacement(release + 9));
        ExpectCode("CompanionReleaseExit", releaseTail - 10,
            "C7 06 00 00 00 00 C6 46 04 00 5E C3");

        if (UiBase == IntPtr.Zero) return; // File-only role discovery.
        foreach (var role in roles.Where(entry => entry.Key.StartsWith("Companion", StringComparison.Ordinal)))
            ui.VerifyLoaded(UiBase, role.Value);
    }

    private sealed class CompanionLease : IDisposable
    {
        private readonly ProS7RoleBinding binding;
        private readonly IntPtr module;
        private IntPtr api;
        private OriginalCompanionRelease release;
        private bool transferred;

        internal CompanionLease(ProS7RoleBinding binding, IntPtr module)
        {
            this.binding = binding;
            this.module = module;
        }

        internal void OwnApi(IntPtr storage, OriginalCompanionRelease ownerRelease)
        {
            api = storage;
            release = ownerRelease;
        }

        internal IDisposable Transfer()
        {
            binding.AgLinkBase = module;
            transferred = true;
            return new ActiveCompanion(this);
        }

        public void Dispose()
        {
            if (!transferred)
                Close();
        }

        private void Close()
        {
            try
            {
                if (api != IntPtr.Zero && Marshal.ReadIntPtr(api) != IntPtr.Zero)
                    release(api);
            }
            finally
            {
                if (api != IntPtr.Zero)
                    Marshal.FreeHGlobal(api);
                binding.AgLinkBase = IntPtr.Zero;
                FreeCompanionModule(module);
            }
        }

        private sealed class ActiveCompanion : IDisposable
        {
            private CompanionLease lease;

            internal ActiveCompanion(CompanionLease lease) { this.lease = lease; }

            public void Dispose()
            {
                var previous = lease;
                lease = null;
                if (previous != null)
                    previous.Close();
            }
        }
    }
}
