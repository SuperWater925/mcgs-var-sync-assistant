using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

namespace McgsInternalBridge {
    internal static partial class NativeUsableDeviceBatch {
        internal sealed partial class S7Host {
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            delegate int CollectDevice(IntPtr owner);
            readonly IntPtr frontend;
            IntPtr module, backend, stream, callback, controller;
            string fingerprint, metadata, stagedHash, liveProjection;
            ProS7RoleBinding roles;
            V0 releaseFrontend, initializeFrontend;
            CollectDevice collectDevice;
            BP projectController;
            internal bool Warm { get { return frontend != IntPtr.Zero; } }
            internal string FrontendFingerprint { get { return fingerprint; } }
            internal byte[] PublishedBlob { get; private set; }

            // Hold a loader reference across the native release / reload.
            [DllImport("kernel32.dll", EntryPoint="GetModuleHandleExW", ExactSpelling=true)]
            static extern bool HoldImage(uint flags, IntPtr address, out IntPtr handle);
            [DllImport("kernel32.dll", EntryPoint="FreeLibrary", ExactSpelling=true)]
            static extern bool DropImage(IntPtr handle);
            internal void PublishWithModule(byte[] value, List<S7Channel> additions,int batch,
                Dictionary<int,S7Channel> rebind) {
                if (!Warm) { Publish(value,additions,batch,rebind); return; }
                IntPtr held;
                Check(HoldImage(4,module,out held),"cannot retain G2 while reloading");
                try {
                    Check(held==module,"retained G2 image differs");
                    Publish(value,additions,batch,rebind);
                } finally { Check(DropImage(held),"cannot release G2 loader reference"); }
            }

            // Read-only owner checks. No activation, messages or dialog dismissal.
            [DllImport("user32.dll")] static extern bool IsWindowEnabled(IntPtr window);
            [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr window);
            [DllImport("user32.dll")] static extern IntPtr GetLastActivePopup(IntPtr window);
            [DllImport("user32.dll")] static extern int GetWindowThreadProcessId(IntPtr window, out int pid);
            [DllImport("user32.dll", CharSet=CharSet.Unicode)]
            static extern int GetClassName(IntPtr window, StringBuilder name, int capacity);

            void RequireIdle() {
                api.Current();
                IntPtr app = api.Shared.Bind<NativeEngine.CdeclPointer>("GetAfxApp")();
                Check(app != IntPtr.Zero && NativeMemory.Ptr(app,NativeLayout.Offset("app.root_document")) == api.Root,
                    "frontend application owner changed");
                IntPtr frame = NativeMemory.Ptr(app,NativeLayout.Offset("app.main_frame"));
                Check(frame != IntPtr.Zero,"missing main frame");
                IntPtr window = NativeMemory.Ptr(frame,0x20);
                int pid;
                using (var process = Process.GetCurrentProcess()) {
                    Check(window != IntPtr.Zero && GetWindowThreadProcessId(window,out pid) == NativeMemory.GetCurrentThreadId()
                        && pid == process.Id && IsWindowEnabled(window),"disabled, modal or foreign main frame");
                }
                IntPtr popup = GetLastActivePopup(window);
                if (popup != IntPtr.Zero && popup != window && IsWindowVisible(popup)) {
                    var name = new StringBuilder(256);
                    Check(GetClassName(popup,name,name.Capacity) > 0 && name.ToString() != "#32770",
                        "a modal or property dialog is active");
                }
            }

            // The bytes and the selection are borrowed. Do not call the native
            // serializer at plan time. It rewrites the controller's index vector.
            string Snapshot(IntPtr owner, IntPtr front, byte[] blob, IList<S7Channel> rows) {
                Check(front != IntPtr.Zero && NativeMemory.Ptr(owner,Frontend) == front &&
                    NativeMemory.Ptr(front,0x30) == owner, "foreign frontend owner");
                var cb = NativeMemory.Ptr(front,0x18);
                var wrapper = NativeMemory.Ptr(front,0x10);
                var file = NativeMemory.Ptr(front,0x0c);
                Check(cb != IntPtr.Zero && NativeMemory.Ptr(cb,4) == NativeMemory.Add(owner,4) &&
                    NativeMemory.Ptr(front,0x24) == module && wrapper != IntPtr.Zero &&
                    NativeMemory.Ptr(wrapper,0) == roles.ControllerVtable, "frontend callback, module or wrapper differs");
                var ctrl = NativeMemory.Ptr(wrapper,roles.ControllerDeviceOffset);
                Check(ctrl != IntPtr.Zero && NativeMemory.Ptr(ctrl,0) == roles.DeviceVtable &&
                    NativeMemory.Ptr(ctrl,roles.DeviceTagManagerOffset) != IntPtr.Zero, "foreign G2 device controller");
                Check(file != IntPtr.Zero && NativeMemory.Ptr(file,4) == NativeMemory.Ptr(owner,ByteArray) &&
                    NativeMemory.Ptr(file,0x24) == IntPtr.Zero && NativeMemory.I32(file,12) == blob.Length &&
                    NativeMemory.I32(file,16) >= blob.Length && NativeMemory.I32(file,24) >= 0 &&
                    NativeMemory.I32(file,24) <= blob.Length && NativeMemory.I32(file,28) == 0,
                    "frontend stream is busy or has a different extent");
                Check(Hash(NativeChunkedRawMemory.Read(NativeMemory.Ptr(file,8),blob.Length)) == Hash(blob),
                    "frontend has pending configuration bytes");
                var expected = new S7Payload(blob,rows).Indices;
                IntPtr first = NativeMemory.Ptr(ctrl,0x58);
                long start = NativeMemory.U(first), end = NativeMemory.U(NativeMemory.Ptr(ctrl,0x5c));
                Check(end-start == 4L*expected.Count && end <= NativeMemory.U(NativeMemory.Ptr(ctrl,0x60)) &&
                    (expected.Count == 0 || first != IntPtr.Zero), "frontend selection count differs");
                if (expected.Count > 0) NativeMemory.Readable(first,checked(4*expected.Count));
                for (int i=0; i<expected.Count; ++i)
                    Check(NativeMemory.I32(first,4*i) == expected[i],"frontend selection differs at " + i);
                return NativeMemory.Hex(front) + "/" + NativeMemory.Hex(ctrl) + "/" +
                    Hash(NativeMemory.Bytes(front,0x38)) + "/" + Hash(NativeMemory.Bytes(file,0x2c));
            }

            void CaptureFrontend() {
                Evidence["frontend"] = NativeMemory.Hex(frontend);
                module = NativeMemory.Ptr(frontend,0x24);
                backend = NativeMemory.Ptr(frontend,0x10);
                stream = NativeMemory.Ptr(frontend,0x0c);
                callback = NativeMemory.Ptr(frontend,0x18);
                Evidence["frontend_module"] = NativeMemory.Hex(module);
                Evidence["frontend_stream"] = NativeMemory.Hex(stream);
                Evidence["frontend_backend"] = NativeMemory.Hex(backend);
                Check(NativeMemory.Ptr(frontend,0x30) == device && module != IntPtr.Zero &&
                    backend != IntPtr.Zero && callback != IntPtr.Zero && stream != IntPtr.Zero,
                    "incomplete or foreign frontend");
                RequireIdle();
                Check(Marshal.ReadByte(device,0xc8)==0,"device has pending frontend state");
                BindFrontend();
                controller = NativeMemory.Ptr(backend,roles.ControllerDeviceOffset);
                metadata = Hash(NativeMemory.Bytes(NativeMemory.Add(device,0x11c),0x1c));
                fingerprint = Snapshot(device,frontend,Blob,Channels);
                Evidence["frontend_fingerprint"] = fingerprint;
                Evidence["frontend_snapshot_verified"] = true;
                Evidence["frontend_sync"] = "native_release_reload_store";
            }

            void BindFrontend() {
                string path;
                using (var process = Process.GetCurrentProcess()) {
                    string program = Path.GetDirectoryName(process.MainModule.FileName);
                    path = Path.GetFullPath(Path.Combine(program,UiPath));
                    Check(path.StartsWith(Path.Combine(program,"Drivers") + Path.DirectorySeparatorChar,
                        StringComparison.OrdinalIgnoreCase),"frontend is outside the editor driver tree");
                }
                roles = ProS7RoleBinding.Resolve(module,path);
                Check(roles.UiModule == module,"selected frontend module changed");
                foreach (var export in new[]{"SvrInitDevSet","SvrSaveDevData","SvrExitDevRun"})
                    Check(roles.UiExport(export) != IntPtr.Zero,"required G2 export missing");
                releaseFrontend = api.ReleaseFrontend;
                Check(Resolve(Marshal.GetFunctionPointerForDelegate(releaseFrontend)) ==
                    api.Engine.Address(Convert.ToInt32(Evidence["release_rva"])),"guarded release disagrees with initializer");
                initializeFrontend = api.Engine.Bind<V0>(api.Engine.Address(Convert.ToInt32(Evidence["initialize_rva"])));
                collectDevice = api.Engine.Bind<CollectDevice>(api.Engine.Address(Convert.ToInt32(Evidence["collect_rva"])));
                IntPtr framed = NativeMemory.Ptr(roles.DeviceVtable,29*4);
                IntPtr save = NativeMemory.Ptr(roles.DeviceVtable,16*4);
                Unique(NativeMemory.Bytes(framed,80),"8b 06 8d 4d ? 8b 40 40 51 8b ce c7 45 fc 00 00 00 00 ff d0 84 c0");
                Unique(NativeMemory.Bytes(save,0x220),"68 ff ff 00 00 8d 8d ? ? ? ? e8");
                Unique(NativeMemory.Bytes(save,0x220),"6a 05 8d 8d ? ? ? ? e8");
                projectController = (BP)Marshal.GetDelegateForFunctionPointer(framed,typeof(BP));
            }

            void RequireOriginal() {
                RequireIdle();
                Check(NativeMemory.Ptr(device,Frontend)==frontend && NativeMemory.Ptr(frontend,0x10)==backend &&
                    NativeMemory.Ptr(frontend,0xc)==stream && NativeMemory.Ptr(frontend,0x18)==callback &&
                    Marshal.ReadByte(device,0xc8)==0 && CString(NativeMemory.Add(device,Ui),65536)==UiPath &&
                    Hash(NativeMemory.Bytes(NativeMemory.Add(device,0x11c),0x1c)) == metadata &&
                    Snapshot(device,frontend,Blob,Channels)==fingerprint, "frontend changed after inspection");
            }

            void ReleaseOwned(IntPtr owner) {
                IntPtr front=NativeMemory.Ptr(owner,Frontend);
                Check(front!=IntPtr.Zero && NativeMemory.Ptr(front,0x30)==owner &&
                    NativeMemory.Ptr(front,0x24)==module, "refusing to release foreign frontend");
                NativeOperationTrace.BeforeMutation("s7plus-release-owned-frontend");
                releaseFrontend(owner);
                Check(NativeMemory.Ptr(owner,Frontend)==IntPtr.Zero,"frontend release did not clear owner");
            }

            // Project to a private native CByteArray. Slot 29 updates selection
            // scratch state, so this function may run only under the write lease.
            byte[] ProjectCurrent(IntPtr scratch) {
                resizeBytes(NativeMemory.Add(scratch,ByteArray),0,-1);
                NativeOperationTrace.BeforeMutation("s7plus-confirm-live-store");
                Check(projectController(controller,NativeMemory.Add(scratch,ByteArray)),"frontend STORE projection failed");
                byte[] result = ReadBlob(scratch);
                S7Payload.VerifyStore(Blob,result,Channels,true);
                return result;
            }

            internal void PrepareFrontend(byte[] next, IList<S7Channel> rows) {
                if (!Warm) return;
                Check(CanPublish,BlockReason);
                RequireOriginal();
                Verify(device,Channels,originalHash);
                var free = api.DeleteDevice;
                IntPtr temp = api.CreateDevice();
                Check(temp!=IntPtr.Zero && temp!=device,"invalid projection factory return");
                api.Table(temp,"DeviceComplete");
                try {
                    Check(NativeMemory.Ptr(temp,Frontend)==IntPtr.Zero &&
                        NativeMemory.Ptr(temp,ByteArray)==NativeMemory.Ptr(device,ByteArray),"invalid projection storage");
                    foreach(int offset in new[]{0x28,0x2c,Ui})
                        SetText(NativeMemory.Add(temp,offset),CString(NativeMemory.Add(device,offset),65536));
                    foreach(int offset in new[]{0x40,0x134})
                        Marshal.WriteInt32(temp,offset,NativeMemory.I32(device,offset));
                    // The original projection must equal a fresh LOAD/STORE of
                    // the canonical bytes, even when G2 compacts outer[5].
                    liveProjection = Hash(ProjectCurrent(temp));
                    byte[] fresh = ProjectFresh(temp,Blob,Channels,true);
                    Check(Hash(fresh)==liveProjection,"live frontend has unsaved settings");
                    Evidence["frontend_original_store_sha256"]=liveProjection;
                    byte[] staged = ProjectFresh(temp,next,rows,false);
                    stagedHash = Hash(staged);
                    Evidence["frontend_staged_store_sha256"]=stagedHash;
                    Evidence["frontend_source_blob_sha256"]=Hash(next);
                    RequireOriginal();
                    Verify(device,Channels,originalHash);
                } finally { free(temp,1); }
            }

            byte[] ProjectFresh(IntPtr temp,byte[] value,IList<S7Channel> rows,bool allowEmpty) {
                resizeBytes(NativeMemory.Add(temp,ByteArray),value.Length,-1);
                IntPtr buffer=NativeMemory.Ptr(temp,ByteArray+4);
                Check(buffer!=IntPtr.Zero && buffer!=NativeMemory.Ptr(device,ByteArray+4) &&
                    NativeMemory.I32(temp,ByteArray+8)==value.Length,"invalid projection buffer");
                Marshal.Copy(value,0,buffer,value.Length);
                initializeFrontend(temp);
                IntPtr front=NativeMemory.Ptr(temp,Frontend);
                Snapshot(temp,front,value,rows);
                Check(collectDevice(temp)!=0,"private frontend STORE failed");
                byte[] stored=ReadBlob(temp);
                S7Payload.VerifyStore(value,stored,rows,allowEmpty);
                if (!allowEmpty) {
                    Snapshot(temp,front,stored,rows);
                    Check(collectDevice(temp)!=0 && NativeMemory.Ptr(temp,Frontend)==front &&
                        Hash(ReadBlob(temp))==Hash(stored),"repeated G2 STORE is unstable");
                    Evidence["frontend_repeat_store_verified"]=true;
                }
                ReleaseOwned(temp);
                return stored;
            }

            void RetireVerifiedFrontend() {
                Check(stagedHash!=null && liveProjection!=null,"missing leased frontend preflight");
                RequireOriginal();
                ReleaseOwned(device);
                Evidence["frontend_retired"]=true;
                Verify(device,Channels,originalHash);
            }

            void ReloadAndVerify(byte[] next,IList<S7Channel> rows) {
                RequireIdle();
                initializeFrontend(device);
                IntPtr front=NativeMemory.Ptr(device,Frontend);
                Snapshot(device,front,next,rows);
                Check(collectDevice(device)!=0 && NativeMemory.Ptr(device,Frontend)==front,"reloaded STORE failed");
                byte[] actual=ReadBlob(device);
                Check(Hash(actual)==stagedHash,"published STORE differs from isolated projection");
                S7Payload.VerifyStore(next,actual,rows,false);
                Snapshot(device,front,actual,rows);
                Verify(device,rows,stagedHash);
                Check(CString(NativeMemory.Add(device,Ui),65536)==UiPath &&
                    Hash(NativeMemory.Bytes(NativeMemory.Add(device,0x11c),0x1c))==metadata,
                    "frontend reload changed the project UID or driver metadata");
                PublishedBlob=actual;
                Evidence["frontend_reloaded"]=true;
                Evidence["frontend_store_verified"]=true;
                Evidence["frontend_cache_reencoded"]=stagedHash!=Hash(next);
                Evidence["frontend_after"]=NativeMemory.Hex(front);
            }

            void RestoreOriginal() {
                Check(NativeMemory.Ptr(device,Frontend)==IntPtr.Zero,"rollback still owns a replacement frontend");
                initializeFrontend(device);
                Snapshot(device,NativeMemory.Ptr(device,Frontend),Blob,Channels);
                Verify(device,Channels,originalHash);
                Check(CString(NativeMemory.Add(device,Ui),65536)==UiPath &&
                    Hash(NativeMemory.Bytes(NativeMemory.Add(device,0x11c),0x1c))==metadata &&
                    ReadRow(NativeMemory.Add(device,Status)).Same(status), "rollback changed device metadata");
                Evidence["frontend_original_reloaded"]=true;
            }
        }
    }
}
