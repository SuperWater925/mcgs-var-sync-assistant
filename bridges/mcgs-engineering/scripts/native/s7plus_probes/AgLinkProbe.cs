using System;
using System.IO;
using System.Runtime.InteropServices;

internal static class AgLinkProbe
{
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool SetDllDirectory(string path);

    [DllImport("AGLink40.dll", ExactSpelling = true, CharSet = CharSet.Ansi, CallingConvention = CallingConvention.StdCall)]
    private static extern uint AGL_Symbolic_LoadTIAProjectSymbols(string path, out IntPtr root, uint options);

    [DllImport("AGLink40.dll", ExactSpelling = true, CharSet = CharSet.Ansi, CallingConvention = CallingConvention.StdCall)]
    private static extern uint AGL_Symbolic_LoadAGLinkSymbolsFromFile(string path, out IntPtr root);

    [DllImport("AGLink40.dll", ExactSpelling = true, CharSet = CharSet.Ansi, CallingConvention = CallingConvention.StdCall)]
    private static extern uint AGL_Symbolic_SaveAGLinkSymbolsToFile(IntPtr root, string path);

    [DllImport("AGLink40.dll", ExactSpelling = true, CallingConvention = CallingConvention.StdCall)]
    private static extern uint AGL_Symbolic_GetChildCount(IntPtr root, out uint count);

    [DllImport("AGLink40.dll", ExactSpelling = true, CallingConvention = CallingConvention.StdCall)]
    private static extern uint AGL_Symbolic_FreeHandle(IntPtr root);

    [DllImport("AGLink40.dll", ExactSpelling = true, CallingConvention = CallingConvention.StdCall)]
    private static extern uint AGL_GetErrorCodeName(uint code, out IntPtr name);

    private static string StatusName(uint code)
    {
        IntPtr name;
        return AGL_GetErrorCodeName(code, out name) == 0 && name != IntPtr.Zero
            ? Marshal.PtrToStringAnsi(name)
            : "(unnamed)";
    }

    static int Main(string[] args)
    {
        if (args.Length != 5 || (args[0] != "project" && args[0] != "cache"))
        {
            Console.Error.WriteLine("Usage: AgLinkProbe.exe project|cache <dll-dir> <input> <output> <options>");
            return 2;
        }

        string input = Path.GetFullPath(args[2]);
        string output = Path.GetFullPath(args[3]);
        if (!File.Exists(input) || File.Exists(output) || !SetDllDirectory(Path.GetFullPath(args[1])))
            throw new IOException("Input/DLL directory missing or output exists.");

        IntPtr root;
        uint status;
        uint options = UInt32.Parse(args[4]);
        Console.WriteLine("mode={0} input={1} options={2}", args[0], input, options);
        if (args[0] == "project")
            status = AGL_Symbolic_LoadTIAProjectSymbols(input, out root, options);
        else
            status = AGL_Symbolic_LoadAGLinkSymbolsFromFile(input, out root);
        Console.WriteLine("load=0x{0:X8} root_nonnull={1} name={2}", status, root != IntPtr.Zero, StatusName(status));
        if (status != 0 || root == IntPtr.Zero)
            return 3;

        try
        {
            uint children;
            uint childStatus = AGL_Symbolic_GetChildCount(root, out children);
            Console.WriteLine("child_count=0x{0:X8} count={1}", childStatus, children);
            uint saveStatus = AGL_Symbolic_SaveAGLinkSymbolsToFile(root, output);
            FileInfo saveFile = new FileInfo(output);
            Console.WriteLine("save=0x{0:X8} output_exists={1} output_bytes={2}",
                saveStatus, saveFile.Exists, saveFile.Exists ? saveFile.Length : 0);
            return saveStatus == 0 && saveFile.Exists && saveFile.Length > 0 ? 0 : 4;
        }
        finally
        {
            Console.WriteLine("free=0x{0:X8}", AGL_Symbolic_FreeHandle(root));
        }
    }
}
