using System;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;

namespace McgsInternalBridge {
    public static partial class EngineEntry {
        private sealed partial class StuDocument {
            private const string S7PlusManagerOwnerRtti =
                ".?AV?$_Ref_count_obj@VDeviceTagAddress@DevTagAddressNS@@@std@@";
            private const string S7PlusTreeRtti = ".?AVVirtualTree@@";

            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate IntPtr S7PlusRegistryFind(IntPtr self, IntPtr output, IntPtr key);
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate IntPtr S7PlusRegistryEnd(IntPtr self, IntPtr output);
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate IntPtr S7PlusPublishPointer(IntPtr self);
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate long S7PlusPublishSize(IntPtr self);
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate IntPtr S7PlusPublishWideAssign(IntPtr self, [MarshalAs(UnmanagedType.LPWStr)] string value);
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate int S7PlusPublishReadCache(IntPtr self, int mode, IntPtr buffer);

            private static T S7PlusPublishBind<T>(IntPtr code) where T : class {
                return Marshal.GetDelegateForFunctionPointer(code, typeof(T)) as T;
            }

            [StructLayout(LayoutKind.Sequential)]
            private struct S7PlusMemoryRegion {
                internal IntPtr Base, AllocationBase;
                internal uint AllocationProtection;
                internal UIntPtr Length;
                internal uint State, Protection, Type;
            }

            [DllImport("kernel32.dll", EntryPoint = "VirtualQuery", ExactSpelling = true)]
            private static extern UIntPtr S7PlusVirtualQuery(IntPtr address, out S7PlusMemoryRegion region, UIntPtr size);

            private static IntPtr S7PlusPtr(IntPtr address, int offset) {
                return StuNativeProfile.Pointer(address, offset);
            }

            private static void RequireS7PlusWritableWord(IntPtr address) {
                S7PlusMemoryRegion region;
                Require(address != IntPtr.Zero && (address.ToInt32() & 3) == 0 &&
                    StuNativeProfile.Readable(address, 4, false), "S7Plus manager implementation field is invalid.");
                Require(S7PlusVirtualQuery(address, out region,
                    new UIntPtr((uint)Marshal.SizeOf(typeof(S7PlusMemoryRegion)))) != UIntPtr.Zero &&
                    region.State == 0x1000 && region.Protection == 0x04,
                    "S7Plus manager implementation field is outside a writable owner.");
            }

            private static bool S7PlusBytes(IntPtr code, int offset, params byte[] bytes) {
                IntPtr start = IntPtr.Add(code, offset);
                if (!StuNativeProfile.Readable(start, bytes.Length, true)) return false;
                for (int i = 0; i < bytes.Length; i++)
                    if (Marshal.ReadByte(start, i) != bytes[i]) return false;
                return true;
            }

            private static IntPtr S7PlusRelativeTarget(IntPtr caller, int at, byte opcode) {
                Require(S7PlusBytes(caller, at, opcode) &&
                    StuNativeProfile.Readable(IntPtr.Add(caller, at + 1), 4, true),
                    "S7Plus expected a verified relative branch.");
                IntPtr target = IntPtr.Add(caller, unchecked(at + 5 + Marshal.ReadInt32(caller, at + 1)));
                Require(StuNativeProfile.Readable(target, 1, true), "S7Plus branch target is outside executable memory.");
                return target;
            }

            private sealed class S7PlusRegistryMap {
                private readonly IntPtr map;
                private readonly S7PlusRegistryFind find;
                private readonly S7PlusRegistryEnd end;

                internal S7PlusRegistryMap(IntPtr register, IntPtr unregister, int addFind, int addEnd,
                    int dropFind, int dropEnd) {
                    map = RegistryOperand(register, addFind);
                    Require(map == RegistryOperand(register, addEnd) && map == RegistryOperand(unregister, dropFind) &&
                        map == RegistryOperand(unregister, dropEnd) && S7PlusPtr(map, 0) != IntPtr.Zero,
                        "S7Plus host registration map layout did not match.");
                    IntPtr findCode = S7PlusRelativeTarget(register, addFind, 0xe8);
                    IntPtr endCode = S7PlusRelativeTarget(register, addEnd, 0xe8);
                    Require(findCode == S7PlusRelativeTarget(unregister, dropFind, 0xe8) &&
                        endCode == S7PlusRelativeTarget(unregister, dropEnd, 0xe8) && findCode != endCode,
                        "S7Plus register/unregister lookup roles disagree.");
                    find = (S7PlusRegistryFind)Marshal.GetDelegateForFunctionPointer(findCode, typeof(S7PlusRegistryFind));
                    end = (S7PlusRegistryEnd)Marshal.GetDelegateForFunctionPointer(endCode, typeof(S7PlusRegistryEnd));
                }

                private static IntPtr RegistryOperand(IntPtr routine, int callOffset) {
                    Require(S7PlusBytes(routine, callOffset - 5, 0xb9) &&
                        StuNativeProfile.Readable(IntPtr.Add(routine, callOffset - 4), 4, true),
                        "S7Plus host map operand did not match.");
                    return new IntPtr(Marshal.ReadInt32(routine, callOffset - 4));
                }

                internal bool Contains(IntPtr tree) {
                    IntPtr buffer = Marshal.AllocHGlobal(12);
                    try {
                        IntPtr key = IntPtr.Add(buffer, 8);
                        Marshal.WriteIntPtr(key, tree);
                        IntPtr sentinel = S7PlusPtr(map, 0);
                        Marshal.WriteIntPtr(buffer, IntPtr.Zero);
                        Marshal.WriteIntPtr(buffer, 4, IntPtr.Zero);
                        Require(end(map, buffer) == buffer && S7PlusPtr(buffer, 0) == sentinel &&
                            sentinel != IntPtr.Zero, "S7Plus host registry end iterator differs.");
                        IntPtr found = IntPtr.Add(buffer, 4);
                        Require(find(map, found, key) == found && S7PlusPtr(found, 0) != IntPtr.Zero,
                            "S7Plus host registry lookup did not return an iterator.");
                        return S7PlusPtr(found, 0) != sentinel;
                    } finally {
                        Marshal.FreeHGlobal(buffer);
                    }
                }
            }

            private sealed class S7PlusTreeRegistry {
                private readonly S7PlusRegistryMap primary, secondary;

                internal S7PlusTreeRegistry(RegisterTagTreeFn register, UnregisterTagTreeFn unregister) {
                    // The delegates come from the existing profile's verified host registration roles.
                    IntPtr add = Marshal.GetFunctionPointerForDelegate(register);
                    IntPtr drop = Marshal.GetFunctionPointerForDelegate(unregister);
                    primary = new S7PlusRegistryMap(add, drop, 0x32, 0x40, 0x13, 0x21);
                    Require(S7PlusBytes(add, 0x12c, 0x0f, 0xb6, 0x4d, 0x10, 0x51,
                        0x8b, 0x55, 0x0c, 0x52, 0x8b, 0x45, 0x08, 0x50, 0xe8) &&
                        S7PlusBytes(drop, 0x36, 0x8b, 0x4d, 0x08, 0x51, 0xe8),
                        "S7Plus host secondary registry call shape differs.");
                    IntPtr addSecondary = S7PlusRelativeTarget(add, 0x139, 0xe8);
                    IntPtr dropSecondary = S7PlusRelativeTarget(drop, 0x3a, 0xe8);
                    secondary = new S7PlusRegistryMap(addSecondary, dropSecondary, 0x32, 0x40, 0x13, 0x21);
                }

                internal bool Contains(IntPtr tree) {
                    bool left = primary.Contains(tree);
                    bool right = secondary.Contains(tree);
                    Require(left == right, "S7Plus primary and secondary host registration maps disagree.");
                    return left;
                }
            }

            private sealed class S7PlusCachePublication : IDisposable {
                private const int MaxBytes = 128 * 1024 * 1024;
                private readonly StuS7PlusRoleBinding roles;
                private readonly IntPtr controller, fileOwner, aliasObject, originalName, stagedName, pathString;
                private readonly string originalPath, originalDigest, stagePath, expectedDigest;
                private readonly byte[] originalKey, selectedKey;
                private bool keyChanged;
                private readonly int expectedLength;
                private readonly NativeVoid destroy;
                private readonly S7PlusPublishReadCache read;
                private readonly Dictionary<string, object> result;
                private bool redirected;

                internal S7PlusCachePublication(StuS7PlusRoleBinding roles, IntPtr controller, byte[] bytes,
                    string directory, Dictionary<string, object> result, string persisted, string selected) {
                    Require(bytes != null && bytes.Length >= 8 && bytes.Length <= MaxBytes &&
                        BitConverter.ToUInt64(bytes, 0) == 0x00004b4e494c4741UL,
                        "Stu S7Plus raw cache has an invalid AGLINK header or extent.");
                    this.roles = roles;
                    this.controller = controller;
                    this.result = result;
                    fileOwner = S7PlusPtr(controller, 0x90);
                    aliasObject = S7PlusPtr(controller, roles.DeviceProjectKeyOffset);
                    IntPtr owner = S7PlusPtr(controller, 0x94);
                    Require(fileOwner != IntPtr.Zero && owner != IntPtr.Zero &&
                        S7PlusPtr(owner, 0) == roles.DeviceCacheOwnerVtable &&
                        S7PlusPtr(owner, 0xc) == fileOwner && StuNativeProfile.Word(owner, 4) > 0 &&
                        StuNativeProfile.Readable(fileOwner, 0x14, false),
                        "Stu S7Plus raw-cache owner could not be verified.");
                    RequireS7PlusWritableWord(fileOwner);
                    read = S7PlusPublishBind<S7PlusPublishReadCache>(roles.DeviceCacheRead);
                    originalName = S7PlusPtr(fileOwner, 0);
                    originalPath = StuNativeProfile.Text(fileOwner, 0, 32767);
                    Require(originalPath.Length == 0 || Path.IsPathRooted(originalPath),
                        "Stu S7Plus raw-cache predecessor path is relative.");
                    originalDigest = File.Exists(originalPath) ? FingerprintCache() : null;
                    originalKey = ReadS7PlusAlias(aliasObject);
                    Require(DecodeS7PlusKey(originalKey) == persisted, "Stu S7Plus project key changed during planning.");
                    selectedKey = StuNameComparer.Instance.Equals(persisted, selected) ? originalKey : EncodeS7PlusKey(selected);
                    expectedLength = bytes.Length;
                    expectedDigest = Digest(bytes);
                    var folder = new DirectoryInfo(Path.GetFullPath(directory));
                    Directory.CreateDirectory(folder.FullName);
                    stagePath = Path.Combine(folder.FullName, Guid.NewGuid().ToString("N") + "_2");
                    var construct = S7PlusPublishBind<S7PlusPublishPointer>(roles.MfcCStringConstruct);
                    var assign = S7PlusPublishBind<S7PlusPublishWideAssign>(roles.MfcCStringAssign);
                    destroy = S7PlusPublishBind<NativeVoid>(roles.MfcCStringDestroy);
                    pathString = Marshal.AllocHGlobal(4);
                    bool constructed = false, staged = false;
                    try {
                        using (var file = new FileStream(stagePath, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                            staged = true;
                            file.Write(bytes, 0, bytes.Length);
                            file.Flush(true);
                        }
                        Require(new FileInfo(stagePath).Length == expectedLength && FileDigest(stagePath) == expectedDigest,
                            "Stu S7Plus raw-cache staged file readback differs.");
                        Marshal.WriteIntPtr(pathString, IntPtr.Zero);
                        construct(pathString);
                        constructed = true;
                        assign(pathString, stagePath);
                        Require(StuNativeProfile.Text(pathString, 0, 32767) == stagePath,
                            "Stu S7Plus raw cache path differs after native CStringW assignment.");
                        stagedName = S7PlusPtr(pathString, 0);
                    } catch {
                        if (constructed) destroy(pathString);
                        Marshal.FreeHGlobal(pathString);
                        if (staged) File.Delete(stagePath);
                        throw;
                    }
                    result["publish_staged_cache_path"] = stagePath;
                    result["publish_expected_raw_cache_sha256"] = expectedDigest;
                }

                private static string Digest(byte[] bytes) {
                    using (var sha = SHA256.Create())
                        return BitConverter.ToString(sha.ComputeHash(bytes)).Replace("-", "").ToLowerInvariant();
                }

                private static string FileDigest(string path) {
                    using (var file = File.OpenRead(path))
                    using (var sha = SHA256.Create())
                        return BitConverter.ToString(sha.ComputeHash(file)).Replace("-", "").ToLowerInvariant();
                }

                private string FingerprintCache(int requiredLength = 0) {
                    IntPtr buffer = Marshal.AllocHGlobal(roles.MemoryBufferBytes);
                    var construct = S7PlusPublishBind<S7PlusPublishPointer>(roles.BufferCreate);
                    var drop = S7PlusPublishBind<NativeVoid>(roles.BufferDestroy);
                    bool initialized = false;
                    try {
                        Marshal.Copy(new byte[roles.MemoryBufferBytes], 0, buffer, roles.MemoryBufferBytes);
                        construct(buffer);
                        initialized = true;
                        Require(S7PlusPtr(buffer, 0) == roles.BufferVtable && read(fileOwner, 1, buffer) == 0,
                            "Stu S7Plus native cache reader failed.");
                        long length = S7PlusPublishBind<S7PlusPublishSize>(S7PlusPtr(roles.BufferVtable, 0))(buffer);
                        Require(length >= 8 && length <= MaxBytes && (requiredLength == 0 || length == requiredLength),
                            "Stu S7Plus native raw-cache length differs.");
                        IntPtr data = S7PlusPublishBind<S7PlusPublishPointer>(S7PlusPtr(roles.BufferVtable, 0x20))(buffer);
                        Require(StuNativeProfile.Readable(data, (int)length, false),
                            "Stu S7Plus native raw-cache buffer is unreadable.");
                        var bytes = new byte[(int)length];
                        Marshal.Copy(data, bytes, 0, bytes.Length);
                        return Digest(bytes);
                    } finally {
                        if (initialized) drop(buffer);
                        Marshal.FreeHGlobal(buffer);
                    }
                }

                private void SetKey(byte[] bytes) {
                    StuS7PlusNative.AssignProjectKey(roles, aliasObject, bytes);
                    Require(Digest(ReadS7PlusAlias(aliasObject)) == Digest(bytes),
                        "Stu S7Plus PLC project key did not read back.");
                }

                internal void Check(bool expectRedirected) {
                    Require(redirected == expectRedirected && S7PlusPtr(controller, 0x90) == fileOwner &&
                        S7PlusPtr(controller, roles.DeviceProjectKeyOffset) == aliasObject &&
                        Digest(ReadS7PlusAlias(aliasObject)) == Digest(keyChanged ? selectedKey : originalKey) &&
                        S7PlusPtr(fileOwner, 0) == (expectRedirected ? stagedName : originalName) &&
                        S7PlusPtr(pathString, 0) == (expectRedirected ? originalName : stagedName),
                        "Stu S7Plus native cache owner, filename or PLC display alias changed.");
                }

                internal void Redirect() {
                    Check(false);
                    Require((File.Exists(originalPath) ? FingerprintCache() : null) == originalDigest,
                        "Stu S7Plus raw-cache preimage changed.");
                    RequireS7PlusWritableWord(fileOwner);
                    Marshal.WriteIntPtr(fileOwner, stagedName);
                    Marshal.WriteIntPtr(pathString, originalName);
                    redirected = true;
                    if (selectedKey != originalKey) {
                        try {
                            SetKey(selectedKey);
                            keyChanged = true;
                        } catch {
                            SetKey(originalKey);
                            throw;
                        }
                    }
                    VerifyPublished();
                }

                internal void VerifyPublished() {
                    Check(true);
                    Require(FingerprintCache(expectedLength) == expectedDigest &&
                        (File.Exists(originalPath) ? FileDigest(originalPath) : null) == originalDigest,
                        "Stu S7Plus native raw cache or original cache differs.");
                    result["publish_raw_cache_verified"] = true;
                    result["publish_plc_alias_preserved"] = !keyChanged;
                    result["publish_project_key_verified"] = true;
                }

                internal void Restore() {
                    if (!redirected) return;
                    Check(true);
                    if (keyChanged) {
                        SetKey(originalKey);
                        keyChanged = false;
                    }
                    RequireS7PlusWritableWord(fileOwner);
                    Marshal.WriteIntPtr(fileOwner, originalName);
                    Marshal.WriteIntPtr(pathString, stagedName);
                    redirected = false;
                    Check(false);
                    Require((File.Exists(originalPath) ? FingerprintCache() : null) == originalDigest,
                        "Stu S7Plus raw-cache preimage did not restore.");
                    result["publish_raw_cache_verified"] = false;
                    result["publish_raw_cache_rollback_verified"] = true;
                }

                public void Dispose() {
                    destroy(pathString);
                    Marshal.FreeHGlobal(pathString);
                    if (!redirected && File.Exists(stagePath) && FileDigest(stagePath) == expectedDigest)
                        File.Delete(stagePath);
                    result["publish_staged_cache_retained"] = redirected;
                }
            }

            private static byte[] ReadS7PlusAlias(IntPtr aliasObject) {
                int length = StuNativeProfile.Word(aliasObject, 16);
                int capacity = StuNativeProfile.Word(aliasObject, 20);
                Require(capacity >= 15 && length >= 0 && length <= capacity && length < Int32.MaxValue,
                    "Stu S7Plus PLC display alias layout is invalid.");
                IntPtr value = capacity < 16 ? aliasObject : S7PlusPtr(aliasObject, 0);
                Require(StuNativeProfile.Readable(value, length + 1, false) && Marshal.ReadByte(value, length) == 0,
                    "Stu S7Plus PLC display alias is not terminated.");
                var bytes = new byte[length];
                Marshal.Copy(value, bytes, 0, length);
                return bytes;
            }

            private static string DecodeS7PlusKey(byte[] bytes) {
                string value = new UTF8Encoding(false, true).GetString(bytes);
                Require(value.IndexOf('\0') < 0, "Embedded NUL in the Stu PLC key.");
                return value;
            }

            private static byte[] EncodeS7PlusKey(string value) {
                Require(!String.IsNullOrWhiteSpace(value) && value.IndexOf('\0') < 0, "Invalid Stu PLC key.");
                return new UTF8Encoding(false, true).GetBytes(value);
            }

            private string ReadS7PlusLiveProjectKey(DeviceRecord target, StuS7PlusRoleBinding roles,
                out Dictionary<string, string> aliases) {
                int size = 0;
                Require(target.UiModuleHandle == roles.UiModule &&
                    StuNativeProfile.TryReadModuleImageSize(roles.UiModule, out size),
                    "Stu S7Plus project-key module identity differs.");
                // Cache role resolution attests the same outer TLV serializer family.
                Require(roles.DeviceCacheRead != IntPtr.Zero, "Stu S7Plus project-key serializer is unavailable.");
                var owner = new S7PlusPublishOwner(roles, size, target.WrapperPointer);
                byte[] bytes = ReadS7PlusAlias(S7PlusPtr(owner.Controller, roles.DeviceProjectKeyOffset));
                aliases = owner.Tree == IntPtr.Zero ? null : StuS7PlusNative.ReadSavedRoots(roles, owner.Holder);
                return DecodeS7PlusKey(bytes);
            }

            private sealed class S7PlusPublishOwner {
                private readonly StuS7PlusRoleBinding roles;
                private readonly int imageSize;
                private readonly IntPtr wrapper, owner, alias;
                internal readonly IntPtr Controller;
                internal readonly IntPtr Holder, Extra, Impl, Tree;

                internal S7PlusPublishOwner(StuS7PlusRoleBinding roles, int imageSize, IntPtr wrapper) {
                    this.roles = roles;
                    this.imageSize = imageSize;
                    this.wrapper = wrapper;
                    Require(roles.ControllerDeviceOffset == 8 && roles.DeviceTagManagerOffset == 0x50 &&
                        roles.DeviceTagManagerOwnerOffset == 0x54, "S7Plus publication owner layout is unavailable.");
                    Require(HasRtti(wrapper, S7PlusWrapperRtti), "S7Plus publication wrapper RTTI differs.");
                    Controller = S7PlusPtr(wrapper, roles.ControllerDeviceOffset);
                    Require(HasRtti(Controller, S7PlusControllerRtti), "S7Plus publication controller RTTI differs.");
                    Holder = S7PlusPtr(Controller, roles.DeviceTagManagerOffset);
                    owner = S7PlusPtr(Controller, roles.DeviceTagManagerOwnerOffset);
                    alias = S7PlusPtr(Controller, 0x64);
                    CheckOwner();
                    RequireS7PlusWritableWord(Holder);

                    IntPtr extraGetter = S7PlusPtr(S7PlusPtr(Controller, 0), 24 * 4);
                    Require(StuNativeProfile.InModuleRange(roles.UiModule, imageSize, extraGetter, 4, true) &&
                        S7PlusBytes(extraGetter, 0, 0x8d, 0x41, 0x38, 0xc3),
                        "S7Plus publication extra-attribute getter shape differs.");
                    Extra = IntPtr.Add(Controller, 0x38);
                    Require(StuNativeProfile.Readable(Extra, 12, false), "S7Plus extra-attribute layout is unreadable.");
                    Require(StuNativeProfile.InModuleRange(roles.UiModule, imageSize, roles.ManagerGetTree, 7, true) &&
                        S7PlusBytes(roles.ManagerGetTree, 0, 0x8b, 0x09, 0xe9),
                        "S7Plus publication tree getter holder layout differs.");
                    IntPtr getter = S7PlusRelativeTarget(roles.ManagerGetTree, 2, 0xe9);
                    Require(StuNativeProfile.InModuleRange(roles.UiModule, imageSize, getter, 0x2f, true) &&
                        S7PlusBytes(getter, 0, 0x56, 0x8b, 0xf1, 0x8b, 0x46, 0x50, 0x85, 0xc0) &&
                        S7PlusBytes(getter, 0xa, 0x83, 0x78, 0x08, 0x00) &&
                        S7PlusBytes(getter, 0x23, 0x8b, 0x46, 0x50, 0x5e, 0x8b, 0x40, 0x08, 0xc3),
                        "S7Plus publication tree getter cache layout differs.");
                    Impl = CurrentImpl;
                    Tree = CurrentTree;
                }

                private bool HasRtti(IntPtr current, string expected) {
                    if (!StuNativeProfile.Readable(current, 4, false) ||
                        !String.Equals(StuNativeProfile.TryReadForeignRtti(current, roles.UiModule, imageSize),
                            expected, StringComparison.Ordinal)) return false;
                    IntPtr locator = S7PlusPtr(S7PlusPtr(current, 0), -4);
                    return StuNativeProfile.Word(locator, 4) == 0;
                }

                internal void CheckOwner() {
                    Require(S7PlusPtr(wrapper, roles.ControllerDeviceOffset) == Controller &&
                        S7PlusPtr(Controller, roles.DeviceTagManagerOffset) == Holder &&
                        S7PlusPtr(Controller, roles.DeviceTagManagerOwnerOffset) == owner &&
                        owner != IntPtr.Zero && Holder == IntPtr.Add(owner, 0xc) &&
                        HasRtti(owner, S7PlusManagerOwnerRtti) && S7PlusPtr(owner, 0) == roles.ManagerOwnerVtable &&
                        StuNativeProfile.Word(owner, 4) == 2 && StuNativeProfile.Word(owner, 8) == 1 &&
                        S7PlusPtr(Controller, 0x64) == alias && alias != IntPtr.Zero &&
                        S7PlusPtr(alias, 4) == Holder && S7PlusPtr(alias, 8) == owner,
                        "S7Plus publication owner or secondary alias changed.");
                }

                internal IntPtr CurrentImpl { get { return S7PlusPtr(Holder, 0); } }

                internal IntPtr CurrentTree {
                    get {
                        IntPtr impl = CurrentImpl;
                        Require(StuNativeProfile.Readable(impl, 0x58, false),
                            "S7Plus manager implementation has an invalid extent.");
                        IntPtr cache = S7PlusPtr(impl, 0x50);
                        IntPtr tree = S7PlusPtr(cache, 8);
                        Require(tree == IntPtr.Zero || HasRtti(tree, S7PlusTreeRtti),
                            "S7Plus materialized tree RTTI differs.");
                        return tree;
                    }
                }
            }

            private sealed class S7PlusPublishLease : IDisposable {
                private readonly StuDocument document;
                private readonly DeviceRecord target;
                private readonly RegisterTagTreeFn register;
                private readonly UnregisterTagTreeFn unregister;
                private readonly SyncDeviceChannelsFn sync;
                private readonly S7PlusTreeRegistry registry;
                private readonly S7PlusPublishOwner original, candidate;
                private readonly S7PlusCachePublication cache;
                private readonly StuS7PlusNative.DetachedController detached;
                private readonly Dictionary<string, object> result;
                private readonly List<ChannelRecord> channelBefore;
                private readonly int thread;
                private readonly bool originalRegistered;
                private bool attempted, exchanged, syncAttempted, committed, disposed;

                internal S7PlusPublishLease(StuDocument document, DeviceRecord target, StuS7PlusRoleBinding roles,
                    StuS7PlusNative.DetachedController detached, byte[] rawCache, string cacheStageDir,
                    Dictionary<string, object> result, string persisted, string selected) {
                    this.document = document;
                    this.target = target;
                    this.detached = detached;
                    this.result = result;
                    thread = Thread.CurrentThread.ManagedThreadId;
                    Require(target.UiModuleHandle == roles.UiModule, "Stu S7Plus target module identity changed.");
                    int size;
                    Require(StuNativeProfile.TryReadModuleImageSize(roles.UiModule, out size),
                        "Stu S7Plus publication image is missing.");
                    original = new S7PlusPublishOwner(roles, size, target.WrapperPointer);
                    candidate = new S7PlusPublishOwner(roles, size, detached.Wrapper);
                    Require(candidate.Holder == detached.Manager && original.Holder != candidate.Holder &&
                        original.Impl != candidate.Impl && candidate.Tree != IntPtr.Zero &&
                        original.Tree != candidate.Tree,
                        "Stu S7Plus publication states are not independent and materialized.");

                    register = document.Abi.Bind<RegisterTagTreeFn>("register_tag_tree");
                    unregister = document.Abi.Bind<UnregisterTagTreeFn>("unregister_tag_tree");
                    document.Abi.CheckSlot(target.DataTagPointer, "device_data_tag", 48, "device_data_sync_channels");
                    sync = document.Abi.Bind<SyncDeviceChannelsFn>("device_data_sync_channels");
                    registry = new S7PlusTreeRegistry(register, unregister);
                    Require(!registry.Contains(candidate.Tree) && !registry.Contains(IntPtr.Zero),
                        "Stu S7Plus candidate or null root was already registered.");
                    originalRegistered = original.Tree != IntPtr.Zero && registry.Contains(original.Tree);
                    channelBefore = document.ReadDeviceChannels(target.DataTagPointer, true);
                    Require(!channelBefore.Exists(row => row.ChIndex != -2) || originalRegistered,
                        "Stu S7Plus existing channels require a registered original tree.");
                    cache = new S7PlusCachePublication(roles, original.Controller, rawCache, cacheStageDir, result,
                        persisted, selected);
                    result["publish_original_tree_materialized"] = original.Tree != IntPtr.Zero;
                    result["publish_original_tree_registered"] = originalRegistered;
                    result["publish_candidate_tree_materialized"] = true;
                    result["publish_disposition"] = "prepared";
                }

                private void CheckThread() {
                    Require(Thread.CurrentThread.ManagedThreadId == thread,
                        "Stu S7Plus publication must finish on the same editor UI thread.");
                }

                private void CheckTarget() {
                    Require(document.context.Ptr(target.Pointer, "device_dll_tag_helper") == target.HelperPointer &&
                        document.context.Ptr(target.Pointer, "device_dll_tag_data") == target.DataTagPointer &&
                        document.context.Ptr(target.HelperPointer, "device_helper_module") == target.UiModuleHandle &&
                        document.context.Ptr(target.HelperPointer, "device_helper_wrapper") == target.WrapperPointer,
                        "Stu S7Plus publication target no longer matches the prepared device.");
                }

                private void CheckState(bool swapped) {
                    CheckTarget();
                    original.CheckOwner();
                    candidate.CheckOwner();
                    Require(original.CurrentImpl == (swapped ? candidate.Impl : original.Impl) &&
                        candidate.CurrentImpl == (swapped ? original.Impl : candidate.Impl) &&
                        original.CurrentTree == (swapped ? candidate.Tree : original.Tree) &&
                        candidate.CurrentTree == (swapped ? original.Tree : candidate.Tree),
                        "Stu S7Plus publication implementation or tree changed outside the lease.");
                }

                private void Exchange(bool swap) {
                    CheckState(!swap);
                    RequireS7PlusWritableWord(original.Holder);
                    RequireS7PlusWritableWord(candidate.Holder);
                    Marshal.WriteIntPtr(original.Holder, swap ? candidate.Impl : original.Impl);
                    Marshal.WriteIntPtr(candidate.Holder, swap ? original.Impl : candidate.Impl);
                    exchanged = swap;
                    CheckState(swap);
                }

                private bool ChannelsMatch(bool complete) {
                    var now = document.ReadDeviceChannels(target.DataTagPointer, true);
                    if (now.Count != channelBefore.Count) return false;
                    for (int i = 0; i < now.Count; i++) {
                        ChannelRecord old = channelBefore[i], current = now[i];
                        if (old.ChIndex != current.ChIndex ||
                            !String.Equals(old.TagName, current.TagName, StringComparison.Ordinal) ||
                            !String.Equals(old.VarName, current.VarName, StringComparison.Ordinal))
                            return false;
                        if (complete && (old.VarType != current.VarType || old.DataType != current.DataType ||
                            old.RwDir != current.RwDir || !String.Equals(old.ExtraName, current.ExtraName, StringComparison.Ordinal) ||
                            !String.Equals(old.Comment, current.Comment, StringComparison.Ordinal)))
                            return false;
                    }
                    return true;
                }

                internal void Publish() {
                    CheckThread();
                    Require(!attempted && !disposed, "Stu S7Plus publication lease has already run.");
                    CheckState(false);
                    Require(!registry.Contains(candidate.Tree) && !registry.Contains(IntPtr.Zero) &&
                        (original.Tree == IntPtr.Zero || registry.Contains(original.Tree) == originalRegistered) &&
                        ChannelsMatch(true), "Stu S7Plus publication preimage changed.");
                    attempted = true;
                    result["read_only"] = false;
                    result["write_attempted"] = true;
                    result["native_result_may_be_partial"] = true;
                    result["publish_disposition"] = "unregister_old";
                    if (originalRegistered) {
                        unregister(original.Tree);
                        Require(!registry.Contains(original.Tree), "Stu S7Plus original tree remained registered.");
                    }
                    result["publish_disposition"] = "redirect_raw_cache";
                    cache.Redirect();
                    result["publish_disposition"] = "exchange_driver_state";
                    Exchange(true);
                    result["publish_disposition"] = "register_new";
                    register(candidate.Tree, original.Extra, 1);
                    Require(registry.Contains(candidate.Tree), "Stu S7Plus published tree did not register.");
                    result["publish_new_tree_registered"] = true;
                    if (channelBefore.Exists(row => row.ChIndex != -2)) {
                        result["publish_disposition"] = "sync_existing_channels";
                        syncAttempted = true;
                        Require(sync(target.DataTagPointer) && ChannelsMatch(false),
                            "Stu S7Plus existing channel synchronization changed channel identities or failed.");
                    }
                    result["publish_existing_channels_synced"] = syncAttempted;
                    result["publish_disposition"] = "published";
                }

                internal void Commit() {
                    CheckThread();
                    Require(attempted && exchanged && !committed && !disposed,
                        "Stu S7Plus publication has no state to commit.");
                    CheckState(true);
                    Require(registry.Contains(candidate.Tree) &&
                        (original.Tree == IntPtr.Zero || !registry.Contains(original.Tree)),
                        "Stu S7Plus publication registration changed before commit.");
                    cache.VerifyPublished();
                    committed = true;
                    result["publish_disposition"] = "committed";
                }

                private void Restore() {
                    CheckState(exchanged);
                    // A later host action may already have added channels or rebound variables.
                    // Restoring an older tree under those rows can orphan their native references.
                    Require(ChannelsMatch(false), "Stu S7Plus channel writes prevent safe tree-only rollback.");
                    if (registry.Contains(candidate.Tree)) {
                        unregister(candidate.Tree);
                        Require(!registry.Contains(candidate.Tree), "Stu S7Plus candidate tree remained registered.");
                    }
                    if (exchanged) Exchange(false);
                    cache.Restore();
                    if (originalRegistered && !registry.Contains(original.Tree))
                        register(original.Tree, original.Extra, 1);
                    Require(original.Tree == IntPtr.Zero || registry.Contains(original.Tree) == originalRegistered,
                        "Stu S7Plus original registration was not restored.");
                    if (syncAttempted)
                        Require(originalRegistered && sync(target.DataTagPointer),
                            "Stu S7Plus could not refresh channel metadata after restoring the original tree.");
                    Require(ChannelsMatch(true), "Stu S7Plus original channel metadata did not round-trip.");
                    result["publish_disposition"] = "restored";
                    result["publish_native_tree_rollback_verified"] = true;
                    result["publish_new_tree_registered"] = false;
                }

                public void Dispose() {
                    if (disposed) return;
                    disposed = true;
                    try {
                        CheckThread();
                        if (attempted && !committed) Restore();
                    } catch (Exception error) {
                        result["publish_disposition"] = "rollback_incomplete";
                        result["publish_native_tree_rollback_verified"] = false;
                        result["publish_rollback_error"] = error.Message;
                        result["native_result_may_be_partial"] = true;
                    } finally {
                        try {
                            CheckThread();
                            if (attempted) {
                                CheckState(exchanged);
                                IntPtr held = candidate.CurrentTree;
                                // Host maps can hold borrowed native tree references. Keep a still
                                // referenced wrapper alive for the process if registry proof fails.
                                Require(held == IntPtr.Zero || !registry.Contains(held),
                                    "Stu S7Plus detached wrapper retains a registered tree.");
                            }
                            detached.Dispose();
                            result["publish_detached_released"] = true;
                        } catch (Exception error) {
                            result["publish_detached_released"] = false;
                            result["publish_detached_release_error"] = error.Message;
                            result["native_result_may_be_partial"] = attempted;
                        }
                        try {
                            CheckThread();
                            cache.Dispose();
                        } catch (Exception error) {
                            result["publish_cache_release_error"] = error.Message;
                            result["native_result_may_be_partial"] = attempted;
                        }
                    }
                }
            }

            private S7PlusPublishLease PrepareS7PlusPublication(DeviceRecord target, StuS7PlusRoleBinding roles,
                byte[] inner, byte[] cache, string cacheStageDir, Dictionary<string, object> result,
                string persisted, string selected) {
                VerifyFeature(Abi, DeviceFreeTagImportAction);
                Require(target.IsTagDevice && target.WrapperPointer != IntPtr.Zero && target.ColdLoaded,
                    "Stu S7Plus publication target is not available.");
                var detached = StuS7PlusNative.OpenDetached(roles, inner);
                try {
                    return new S7PlusPublishLease(this, target, roles, detached, cache, cacheStageDir, result,
                        persisted, selected);
                } catch {
                    detached.Dispose();
                    throw;
                }
            }
        }
    }
}
