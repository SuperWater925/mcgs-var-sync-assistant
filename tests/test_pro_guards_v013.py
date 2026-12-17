"""Pro v0.1.3 regressions with anonymous byte fixtures and in-memory inspections only."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import os
from struct import pack
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from engine.adapters.hmi import mcgs_pro_bridge as pro, mcgs_pro_comments as notes, native_aliases
from engine.adapters.hmi.mcgs_pro import ProBindingConfig
from engine.ir.models import DiffAction, DiffItem, CanonicalTagIR

SCRIPTS = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts"
with patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]):
    import test_offline_pro_s7plus_sync as w
    import native_tool
    import pro_s7plus_sync as codec
    import pro_s7plus_bridge as transport
    import pro_s7plus_persistence as persistence
    import sync_plc_to_hmi_pro_s7plus as online
    import sync_plc_to_hmi_offline as offline
    import test_pro_s7plus_sync as fixture


def _pro_jet(objdata, *windows, long_values=False):
    """Jet 4 with one live row per data page and inline or chained long values."""
    pages = [bytearray(4096) for _ in range(5)]
    pages[0][4:24] = b"Standard Jet DB\0" + pack("<I", 1)

    def table(index, fields, rows):
        definition = pages[index]
        definition[0] = 2
        definition[16:20] = pack("<I", len(rows))
        n = len(fields)
        definition[45:47] = pack("<H", n)
        pos = 63 + 25 * n
        for i, (name, kind) in enumerate(fields):
            offset = 63 + 25 * i
            definition[offset] = kind
            definition[offset + 5:offset + 9] = pack("<HH", i, i)
            raw = name.encode("utf-16le")
            definition[pos:pos + 2 + len(raw)] = pack("<H", len(raw)) + raw
            pos += 2 + len(raw)
        for values in rows:
            row = pack("<H", n)
            offsets = [2]
            for (_, kind), value in zip(fields, values, strict=True):
                if kind == 4:
                    row += pack("<i", value)
                elif kind == 10:
                    row += value.encode("utf-16le")
                elif long_values and index == 4:
                    row += pack("<III", len(value), len(pages) << 8, 0)
                    while value:
                        chunk, value = value[:300], value[300:]
                        part = pack("<I", (len(pages) + 1) << 8 if value else 0) + chunk
                        long_page = bytearray(4096)
                        long_page[0] = 1
                        long_page[4:8] = b"LVAL"
                        long_page[12:16] = pack("<HH", 1, 4096 - len(part))
                        long_page[-len(part):] = part
                        pages.append(long_page)
                else:
                    row += pack("<III", 0x80000000 | len(value), 0, 0) + value
                offsets.append(len(row))
            row += b"".join(pack("<H", x) for x in reversed(offsets)) + pack("<HB", n, (1 << n) - 1)
            assert len(row) <= 4080
            page = bytearray(4096)
            page[0] = 1
            page[4:8] = pack("<I", index)
            page[12:16] = pack("<HH", 1, len(page) - len(row))
            page[-len(row):] = row
            pages.append(page)

    table(2, (("Id", 4), ("Name", 10), ("Type", 4)), [(3, "System", 1), (4, "WndDevice", 1)])
    table(3, (("strName", 10), ("lbContext", 11)),
          [("ObjData", objdata), ("MCGSVER", "McgsPro 3.5.2.12210\0".encode("utf-16le"))])
    table(4, (("iWndDevID", 4), ("lbObjects", 11)), list(enumerate(windows, 1)))
    return b"".join(pages)


def _managed_guard_source():
    """Compile the real managed parser, selectors, plan, pre-write gate and apply sequence with inert host calls."""
    native = SCRIPTS.parent / "assets/pro-native-bridge/delivery/source/sources"

    def read(file):
        return (native / file).read_text(encoding="utf-8-sig")

    def section(text, start, end):
        a = text.index(start)
        return text[a:text.index(end, a + len(start))]

    core = read("NativeUsableDeviceBatch.v10.cs")
    operation = read("NativeUsableDeviceBatch.S7Plus.cs")
    plan = read("NativeUsableDeviceBatch.S7PlusPlan.cs")
    data = read("NativeUsableDeviceBatch.S7PlusData.cs")
    fold = read("StuS7PlusCaseFold.cs")
    sources = [
        "#pragma warning disable 0649,0414\nusing System.Security.Cryptography;\n", plan,
        fold[fold.index("namespace McgsInternalBridge"):],
        "namespace McgsInternalBridge { internal static partial class NativeUsableDeviceBatch {",
        section(core, "static string Hex(byte[]", "static byte[] Unhex("),
        section(operation, "internal sealed class StatusSlots", "internal static StatusSlots DeviceStatusSlots"),
        section(read("NativeUsableDeviceBatch.S7PlusHost.cs"), "internal sealed class S7Channel", "// Resolve the x86"),
        section(data, "internal sealed class S7PlusVariable", "internal S7PlusVariable(IntPtr"), "}",
        "internal static class ProS7Native {", section(read("ProS7Native.cs"), "internal sealed class Channel {",
                                             "internal sealed class DetachedResult"), "}",
        "sealed class S7PlusData {", section(data, "internal static bool FitsScalarBudget",
                                             "internal static void RequireCreateInput"), r"""
            internal Dictionary<string,S7PlusVariable> Variables = new Dictionary<string,S7PlusVariable>();
            internal int NextId = 11;
            internal void PrepareWrite(int count) { ++preparations; }
            internal void ValidateBefore() {}
            internal void BeginWrite() { ++writes; }
            internal int Create(string name,int kind) { ++writes; return NextId++; }
            internal void Finish() {}
        }
        static int writes, preparations;
        static Row Map(object value) { return (Row)value; }
        static class NativeMemory {
            internal static void Require(bool ok,string message) { if (!ok) throw new InvalidDataException(message); }
            internal static string Hash(string path) { return NativeUsableDeviceBatch.Hash(File.ReadAllBytes(path)); }
        }
        static class ProS7Source { internal static bool IsProjectFile(string path) { throw new Exception(); } }
        static class NativeOperationTrace { internal static void BeforeMutation(string phase) { ++writes; } }
        static class NativeUsableEditPermit {
            internal static string Fixture;
            internal class Lease {
                internal void BeginApply(Row a) { ++writes; }
                internal void RequireApplying(Row a) {}
                internal void CompleteApply(Row a) {}
            }
        }
        const string Tag = "PLC.Tags.Table.Run";
        sealed class Driver {
            internal List<ProS7Native.Channel> Channels = new List<ProS7Native.Channel>();
            internal Dictionary<string,string> RootAliases = new Dictionary<string,string>{{"CPU","PLC"}};
            internal int EmptySkipped;
        }
        static class ProS7Driver {
            internal static bool IsTagDriver(string path) { return true; }
            internal static Driver Read(string ui,string project,string cache,object arg,Row report,object tree) {
                var driver=new Driver();
                driver.Channels.Add(new ProS7Native.Channel{Path=Tag,Alias="Run",NativeType=2,DataType=7,
                    RwDir=2,ProjectKey="CPU",Group="tags"});
                return driver;
            }
            internal static List<ProS7Native.Channel> ProbeChannels(string ui,object inner,Row report) {
                return Read(ui,null,null,null,report,null).Channels;
            }
        }
        sealed class Host {
            internal List<S7Channel> Channels = new List<S7Channel>();
            internal string UiPath, BlockReason;
            internal bool CanPublish=true, Warm;
            internal byte[] PublishedBlob;
            internal void PrepareFrontend(byte[] bytes,List<S7Channel> rows) { ++writes; }
            internal void PublishWithModule(byte[] bytes,List<S7Channel> rows,int batch,Dictionary<int,S7Channel> moves) { ++writes; }
        }
        sealed class Payload {
            internal string Cpu="CPU";
            internal int[] Indices=new[]{0};
            internal object Tree,Inner;
            internal byte[] Build(Driver d,List<S7Channel> rows) { ++preparations; return new byte[]{42}; }
        }
        sealed class Run {
            internal StatusSlots statusSlots=new StatusSlots();
            internal S7PlusData data=new S7PlusData();
            internal S7Options options;
            internal Host original=new Host();
            internal Row action=new Row(), report=new Row();
            internal string storage;
            Driver source;
            S7Plan plan;
            Payload payload=new Payload();
            string payloadHash="different";
            int savedWindows;
            bool changed;
            byte[] replacement;
            Row Probe() { throw new Exception(); }
            void CheckStore() {}
            void VerifyStable() { NativeMemory.Require(storage==NativeMemory.Hash(NativeUsableEditPermit.Fixture),"changed"); }
            void VerifyResult() {}
            void ExportCache() { ++writes; }
            internal void Commit() { ApplyCore(new NativeUsableEditPermit.Lease()); }
        """,
        section(operation, "internal Row Plan(bool write)", "void VerifyResult()"),
        section(operation, "Row ApplyCore(NativeUsableEditPermit.Lease lease)", "internal NativeEngineeringBatch.Unit Prepare()"),
        r"""
        }
        internal static string Check(string project,string cache,string test) {
            writes=preparations=0;
            NativeUsableEditPermit.Fixture=project;
            var op=new Run();
            op.storage=NativeMemory.Hash(project);
            op.report["cache_sha256"]=NativeMemory.Hash(cache);
            op.statusSlots.Add((IntPtr)1,"LiveOnly",10);
            foreach (var variable in new[]{new S7PlusVariable("设备0_通讯状态",1,0),new S7PlusVariable("LiveOnly",2,10),new S7PlusVariable("StateB",2,8),
                                            new S7PlusVariable("Business",2,9)})
                op.data.Variables.Add(variable.Name,variable);
            string selected=test=="reuse" || test=="toStatus" ? "StateB" : test=="live" ? "LiveOnly" : "Business";
            var target=new Row{{"cache_file",cache},{"tags",new[]{new Row{{"tag",Tag},{"var_name",selected}}}}};
            if (test=="empty" || test=="mixed") target["tags"]=new Row[0];
            if (test=="mixed" || test=="miss") target["path_prefixes"]=new[]{"PLC.Nothing"};
            if (test=="miss") target.Remove("tags");
            if (test=="forged") target["verified_status_windows"]=1;
            if (test=="stale") op.storage="bad";
            if (test=="toStatus" || test=="fromStatus") {
                target["skip_existing_channels"]=false;
                op.original.Channels.Add(new S7Channel { Tag=Tag,Kind=2,Variable=test=="fromStatus"?"StateB":"Business",
                                                         Id=test=="fromStatus"?8:9 });
            }
            try {
                op.options=new S7Options(new Row{{"target",target}},true);
                op.Plan(true);
                op.Commit();
                return "accepted:"+op.report["verified_status_windows"]+":"+writes;
            } catch (Exception error) {
                if (writes!=0 || preparations!=0) throw new Exception("Rejected after mutation or preparation",error);
                return "rejected:"+error.Message;
            }
        }
    }
    public static class AnonymousProGuard {
        public static string Run(string project,string cache,string name) {
            return NativeUsableDeviceBatch.Check(project,cache,name);
        }
    }
}
"""]
    return "\n".join(sources)


@unittest.skipUnless(sys.platform == "win32", "Managed Pro offline execution requires Windows PowerShell")
class ManagedProGuardTests(unittest.TestCase):
    def test_native_direct_import_checks_unloaded_windows_and_empty_selection_before_mutation(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        source = root / "guard.cs"
        source.write_text(_managed_guard_source(), encoding="utf-8-sig")
        cache = root / "different.aglink"
        cache.write_bytes(b"changed cache")
        objdata = w.database(w.record("StateB", 8, 2), w.record("Business", 9, 2))
        peer = w.leaf(name="Peer", status=w.channel("Status", "StateB", 8, 2))
        parent = w.token(b"CDevHalTcpip") + w.wide("Bus") + w.wide("TCP/IP") + w.words(1, 0, 0)
        parent += bytes(6) + pack("<H", 2) + w.token(b"CDevDll") + w.leaf() + pack("<H", 0x8003) + peer
        parent += bytes(6) + w.wide("") * 2 + bytes(16)
        nested = w.envelope.pack(w.document(parent))
        archive = _pro_jet(objdata, w.wnd(), nested, long_values=True)
        images = {
            "complete": archive,
            "idonly": _pro_jet(objdata, w.wnd(), w.wnd(status=w.channel("Status", "", 8, 2))),
            "broken": _pro_jet(objdata, w.wnd(), b"truncated"),
            "wrong": _pro_jet(objdata, w.wnd(), w.wnd(status=w.channel("Status", "Business", 8, 2))),
            "corrupt": _pro_jet(objdata, w.wnd(), nested[:-1] + bytes([nested[-1] ^ 1])),
            "empty": _pro_jet(objdata),
        }
        for name, image in images.items():
            (root / (name + ".MCP")).write_bytes(image)
        complete = root / "complete.MCP"
        with patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]):
            status, windows = online._disk_status(complete, transport.digest(complete))
        self.assertEqual((set(status), set(windows)), ({0, 8}, {"1", "2"}))
        script = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -Path (Join-Path $PWD 'guard.cs')
$cache=Join-Path $PWD 'different.aglink'
foreach ($test in 'reuse','toStatus','fromStatus','live','empty','mixed','miss','forged','stale','business') {
    $test + '=' + [McgsInternalBridge.AnonymousProGuard]::Run((Join-Path $PWD 'complete.MCP'),$cache,$test)
}
foreach ($file in 'broken','wrong','corrupt','empty','idonly') {
    $test=if ($file -eq 'idonly') { 'reuse' } else { 'business' }
    'file-' + $file + '=' + [McgsInternalBridge.AnonymousProGuard]::Run((Join-Path $PWD ($file+'.MCP')),$cache,$test)
}
"""
        env = dict(os.environ, USERPROFILE=str(root), HOME=str(root), TEMP=str(root), TMP=str(root),
                   LOCALAPPDATA=str(root), APPDATA=str(root))
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                cwd=root, env=env, capture_output=True, text=True, errors="replace", timeout=60,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(result.returncode, 0, result.stderr)
        outcomes = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        for key in ("reuse", "toStatus", "fromStatus", "live", "file-idonly"):
            self.assertIn("status variable", outcomes[key], outcomes)
        for key in ("empty", "mixed"):
            self.assertIn("Empty S7Plus tags", outcomes[key])
        self.assertIn("nonempty S7Plus selection", outcomes["miss"])
        self.assertIn("Unknown S7Plus option", outcomes["forged"])
        self.assertIn("preimage differs", outcomes["stale"])
        for key in ("broken", "wrong", "corrupt", "empty"):
            self.assertTrue(outcomes["file-" + key].startswith("rejected:"), outcomes)
        self.assertRegex(outcomes["business"], r"^accepted:2:[1-9]\d*$")
        self.assertEqual({name: (root / (name + ".MCP")).read_bytes() for name in images}, images)
        self.assertEqual(cache.read_bytes(), b"changed cache")


class StandaloneWindowTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]))
        self.case = fixture.SyncTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.od = w.database(w.record(fixture.NAME, 8, 2))
        self.peer = w.wnd(name="设备2", status=w.channel("通讯状态", fixture.NAME, 8, 2))
        self.queue = self.case.queue
        self.queue.variables = lambda: [dict(name=w.STATUS, native_id=0, native_type=1),
                                        dict(name=fixture.NAME, native_id=8, native_type=2)]

        def change(kind, reply):
            if kind == "device-catalog":
                row = reply["action_preimages"][0]["before"]["devices"][0]
                row.update(status_variable_name=w.STATUS, status_variable_id=0)
            if kind == online.PLAN:
                plan = reply["action_preimages"][0]["before"]
                plan["channels"][0]["create_variable"] = False
                plan["planned_variables_created"] = 0
        self.queue.change = change

    def run_cli(self, peer, *args):
        self.case.project.write_bytes(_pro_jet(self.od, w.wnd(), peer))
        with patch.object(transport, "configure", return_value=self.queue), redirect_stdout(StringIO()) as output:
            code = fixture.online.main([*self.case.args, *args])
        report = json.loads(output.getvalue())
        self.assertEqual(code, 0 if report["ok"] else 1)
        self.assertNotIn(online.IMPORT, self.queue.calls)
        self.assertNotIn("device-tree-flush", self.queue.calls)
        return report

    def test_standalone_reuse_of_status_in_unloaded_second_disk_window_is_blocked(self):
        result = self.run_cli(self.peer, "--no-save", "--no-compile")
        self.assertEqual(result["stages"]["status_windows"], {"verified": True, "count": 2})
        self.assertIn("status variable", result["errors"][0])
        evidence, slots = online._disk_status(self.case.project, transport.digest(self.case.project))
        self.assertEqual(set(evidence), {0, 8})
        self.assertEqual(set(slots), {"1", "2"})
        with self.assertRaisesRegex(ValueError, "前像"):
            online._disk_status(self.case.project, "0" * 64)

    def save_two_windows(self, after_peer):
        # The second window shares ID zero. Losing just its slot would leave
        # the global set of protected objects unchanged.
        project = self.case.project
        project.write_bytes(_pro_jet(w.database(), w.wnd(), w.wnd(name="设备2")))
        self.queue.variables = lambda: [dict(name=w.STATUS, native_id=0, native_type=1)] + (
            [dict(name=fixture.NAME, native_id=11, native_type=2)] if self.queue.existing else [])
        def live(kind, reply):
            if kind == "device-catalog":
                row = reply["action_preimages"][0]["before"]["devices"][0]
                row.update(status_variable_name=w.STATUS, status_variable_id=0)
        self.queue.change = live
        changed = w.wnd(channels=[w.channel(w.TEMP1, fixture.NAME, 11, 2)], private=w.payload((3,)))
        image = _pro_jet(w.database(w.record(fixture.NAME, 11, 2)), changed, after_peer)
        save = fixture.save_receipt
        with patch.object(transport, "configure", return_value=self.queue), patch.object(fixture, "TAG", w.TEMP1), \
                patch.object(fixture, "save_receipt", lambda path, **kw: save(path, output=image)), \
                redirect_stdout(StringIO()) as output:
            code = fixture.online.main([*self.case.args, "--no-compile"])
        report = json.loads(output.getvalue())
        self.assertEqual(code, 0 if report["ok"] else 1)
        self.assertEqual(self.queue.calls.count(online.IMPORT), 1, report)
        self.assertEqual(self.queue.calls.count("device-tree-flush"), 1, report)
        self.assertEqual(project.read_bytes(), image)
        return report

    def test_saved_two_window_jet_accepts_added_business_channel(self):
        result = self.save_two_windows(w.wnd(name="设备2"))
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(result["stages"]["saved"]["channel_count"], 1)
        self.assertFalse(result["native_compile_verified"])

    def test_saved_two_window_jet_rejects_lost_shared_status_even_with_same_object_set(self):
        result = self.save_two_windows(w.wnd(name="设备2", status=w.channel("通讯状态", "", w.UNBOUND)))
        self.assertIn("protected objects changed", result["errors"][0])
        self.assertNotIn("saved", result["stages"])

    def test_unreadable_disk_peer_blocks_mutation_even_when_live_catalog_complete(self):
        result = self.run_cli(b"truncated", "--allow-dirty")
        self.assertIn("all windows", result["errors"][0])
        self.assertNotIn(online.PLAN, self.queue.calls)

    def test_unreadable_disk_peer_keeps_read_only_preview(self):
        result = self.run_cli(b"truncated", "--dry-run")
        self.assertEqual(result["status"], "planned", result)
        self.assertFalse(result["stages"]["status_windows"]["verified"])
        self.assertFalse(result["stages"]["plan"]["apply_available"])

    def test_standalone_reuse_of_ordinary_variable_with_two_verified_windows(self):
        result = self.run_cli(w.wnd(name="设备2"), "--dry-run")
        self.assertEqual(result["status"], "planned", result)
        self.assertTrue(result["stages"]["status_windows"]["verified"])
        self.assertTrue(result["stages"]["plan"]["apply_available"])


class Export:
    def __init__(self, *windows):
        self.rows = {("WndDevice", str(i)): blob for i, blob in enumerate(windows, 1)}

    def blob(self, table, key, field):
        assert field == "lbObjects"
        return self.rows[table, key]


def scaled(path, name, ident, method):
    params = pack("<H", 1) + method + pack("<fIfI4I", 2.5, 7, -12.75, 31, 99, 10, 1, 5)
    return (w.wide(path) + w.wide(name) + w.wide("附加一") + w.wide("Reserved")
            + pack("<4IB", ident, 2, w.UNBOUND, 0, 1) + params + w.words(101, 42) + w.wide("Scale"))


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]))
        self.change = dict(old_path=w.TEMP1, old_alias="A", alias="温度", before="", kind=2, id=9)
        self.method = w.token(b"CDevDealMethodGCZH")
        self.before = scaled(w.TEMP1, "A", 9, self.method)
        self.tail = w.channel(w.INPUT, "Tail", 11)
        self.od = w.database(w.record("A", 9, 2), w.record("Tail", 11))
        self.doc = w.decode(w.wnd(channels=[self.before, self.tail], private=w.payload((3, 1)))).select("设备0")

    def plan(self, doc, od, **kwargs):
        staged, renamed = pro._stage_rebindings(native_tool, w.codec, doc, od, [self.change])
        self.assertEqual(staged.target().channels[0].processing.summary.value, "Scale")
        source = w.selection()
        source = replace(source, channels=tuple(replace(ch, access=0) for ch in source.channels))
        return w.plan(wd=doc.original_blob, od=od, native=source, renamed_od=renamed, reuse_existing_obj=True,
                      rebindings={w.TEMP2: w.TEMP1}, explicit_tags=[w.TEMP2, w.TEXT], **kwargs)

    def test_isolated_prepare_rebind_when_source_leaf_disappears(self):
        # Exercise the real allocation gate and only substitute the vendor probe.
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        if not sys.flags.isolated:
            code = ("import sys, unittest\nsys.path.insert(0, sys.argv[1])\n"
                    "unittest.main('tests.test_pro_guards_v013', argv=['offline',sys.argv[2]])")
            child = subprocess.run([sys.executable, "-B", "-X", "utf8", "-I", "-c", code,
                                    str(SCRIPTS.parents[2]), "OfflineTests." + self._testMethodName],
                                   cwd=work, capture_output=True, timeout=30, text=True, encoding="utf8",
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.assertEqual(child.returncode, 0, child.stderr)
            return
        cache = work / "synthetic.aglink"
        cache.write_bytes(w.CACHE)
        digest = pro._sha(cache)
        source = w.selection()
        db = source.tree.by_name()["data"]
        db.members = tuple(replace(m, name="液温") if m.name == "温度" else m for m in db.members)
        channels = tuple(replace(c, path=c.path.replace("温度", "液温")) for c in source.channels)
        source = replace(source, channels=channels, provenance=dict(cache_sha256=digest))
        new = w.TEMP2.replace("温度", "液温")
        symbol = "DB.液温[0]"
        manifest = dict(w.manifest(), provenance=dict(aglink_cache_sha256=digest), tags=[
            dict(plc_tag=symbol, gvl="DB", symbol_parts=["DB", "液温", [0]], container_kind="global_db", mcgs_kind=2)])
        item = dict(self.change, symbol=symbol, locked=True, writable=False, reviewed_path=new, comment="")
        request = dict(options=dict(aglink_cache=str(cache)), cpu=w.CPU, policy="tia", selected=[item])
        with patch("engine.adapters.hmi.s7_cache._vendor", return_value=work), \
                patch("s7plus_native_source.prepare_selection", return_value=source) as prepare:
            with self.assertRaisesRegex(ValueError, "方向"):
                pro._prepare_adds(native_tool, w.codec, offline, Export(self.doc.original_blob),
                                  self.doc, self.od, request, manifest)
            prepare.return_value = replace(source, channels=tuple(
                replace(ch, access=0) if ch.path in (new, w.INPUT) else ch for ch in source.channels))
            plan, proof = pro._prepare_adds(native_tool, w.codec, offline, Export(self.doc.original_blob),
                                            self.doc, self.od, request, manifest)
        row, = proof["allocations"]
        self.assertEqual((row["path"], row["objdata_id"], row["ch_index"], row["planned_access"]), (new, 9, 0, 0))
        self.assertEqual(plan["before_stats"], self.doc.s7plus_audit(self.od))
        self.assertEqual(plan["retired_channels"], [])
        self.assertTrue(plan["proofs"]["inverse_exact"])
        after = self.doc.reparse(plan["new_wd_raw"])
        self.assertEqual([c.encode() for c in after.target().channels], [scaled(new, "温度", 9, self.method), self.tail])

    def test_rebind_in_place_and_add_prove_original_wrapped_or_plain(self):
        for wrapped in (False, True):
            doc, od = self.doc, self.od
            if wrapped:
                doc = w.decode(w.envelope.pack(doc.original_blob)).select("设备0")
                od = w.envelope.pack(od)
            plan = self.plan(doc, od)
            pro._verify_allocations(offline, plan, doc.target(), {w.TEMP2: w.TEMP1})
            self.assertEqual(plan["before_stats"], doc.s7plus_audit(od))
            self.assertTrue(all(plan["proofs"].values()))
            self.assertEqual((plan["added_channel_count"], plan["rebound_channel_count"]), (1, 1))
            reread = doc.reparse(plan["new_wd_raw"])
            self.assertEqual(reread.require_selection_source().indices, (4, 1, 5))
            changed, untouched, added = reread.target().channels
            self.assertEqual(changed.encode(), scaled(w.TEMP2, "温度", 9, self.method))
            self.assertEqual(untouched.encode(), self.tail)
            self.assertEqual(added.encode(), w.channel(w.TEXT, "文本", 12, 3))
            self.assertEqual(plan["new_od_raw"], w.envelope.pack_like(od, w.database(
                w.record("温度", 9, 2), w.record("Tail", 11), w.record("文本", 12, 3))))
            self.assertEqual(doc.target().channels[0].encode(), self.before)

    def test_rename_preserves_processing_reference_and_order(self):
        tail = scaled(w.TEMP2, "B", 10, pack("<H", 0x8003))
        wd = w.wnd(channels=(self.before, tail), private=w.payload((3, 4)))
        od = w.database(w.record("A", 9, 2), w.record("B", 10, 2))
        doc = w.decode(wd).select("设备0")
        _, renamed = pro._stage_rebindings(native_tool, w.codec, doc, od, [self.change])
        source = w.selection()
        source = replace(source, channels=tuple(replace(ch, access=0) for ch in source.channels))
        plan = w.plan(wd, od, native=source, renamed_od=renamed, reuse_existing_obj=True,
                      explicit_tags=[w.TEMP1], rebindings={w.TEMP1: w.TEMP1})
        pro._verify_allocations(offline, plan, doc.target(), {w.TEMP1: w.TEMP1})
        self.assertEqual([c.encode() for c in w.decode(plan["new_wd_raw"]).target().channels],
                         [scaled(w.TEMP1, "温度", 9, self.method), tail])
        self.assertEqual(plan["added_channel_count"], 0)
        self.assertEqual(plan["allocated_objects"][0]["ch_index"], 0)

    def test_rebind_approval_and_direction_proof_cover_every_retained_and_added_index(self):
        plan = self.plan(self.doc, self.od)
        for section, index, delta in (
                ("allocated_objects", 0, dict(ch_index=1)), ("allocated_objects", 0, dict(objdata_id=11)),
                ("allocated_objects", 0, dict(native_access=2)), ("allocated_objects", 1, dict(planned_access=2)),
                ("retained_directions", 0, dict(native_access=1)), ("retained_directions", 0, dict(ch_index=0)),
                ("allocated_objects", 1, dict(ch_index=1))):
            altered = deepcopy(plan)
            altered[section][index].update(delta)
            with self.subTest(section=section, index=index, delta=delta), self.assertRaises((ValueError, RuntimeError)):
                pro._verify_allocations(offline, altered, self.doc.target(), {w.TEMP2: w.TEMP1})
        with self.assertRaises(ValueError):
            pro._verify_allocations(offline, plan, self.doc.target(), {w.TEMP2: w.INPUT})
        with self.assertRaises(ValueError):
            pro._verify_allocations(offline, plan, self.doc.target(), {})

    def test_unreviewed_change_of_objdata_enable_or_scalar_rejected(self):
        bad = w.database(w.record("温度", 9, 2), w.record("Tail", 11, flag=0))
        with self.assertRaisesRegex(ValueError, "inverse"):
            w.plan(self.doc.original_blob, self.od, renamed_od=bad, reuse_existing_obj=True,
                   rebindings={w.TEMP2: w.TEMP1}, explicit_tags=[w.TEMP2])
        original = codec.replace

        def corrupt(obj, **fields):
            if "plc_tag" in fields:
                fields["enable_field"] = 1
            return original(obj, **fields)

        with patch.object(codec, "replace", side_effect=corrupt), self.assertRaisesRegex(ValueError, "inverse"):
            self.plan(self.doc, self.od)
        with self.assertRaises(ValueError):
            w.plan(self.doc.original_blob, self.od, reuse_existing_obj=True,
                   rebindings={w.TEXT: w.TEMP1}, explicit_tags=[w.TEXT])

    def test_sibling_status_name_and_id_block_add_rebind_and_comment_across_windows(self):
        peer = w.leaf(name="设备2", status=w.channel("通讯状态", "a", 9, 2))
        single = w.document(w.token(b"CDevDll") + peer)
        both = w.document(w.token(b"CDevDll") + w.leaf(channels=[self.before], private=w.payload((3,))),
                          pack("<H", 0x8001) + peer)
        selection = w.selection()
        selection = replace(selection, channels=tuple(replace(c, hmi_name="a") for c in selection.channels))
        doc = w.decode(both).select("设备0")
        with self.assertRaisesRegex(ValueError, "状态"):
            w.plan(both, self.od, selection, reuse_existing_obj=True, explicit_tags=[w.TEMP2],
                   selector=doc.selector(doc.target()))
        with self.assertRaisesRegex(ValueError, "状态"):
            pro._stage_rebindings(native_tool, w.codec, doc, self.od, [self.change])
        for export in (Export(both), Export(self.doc.original_blob, single)):
            status = codec.window_status(export, self.od)
            self.assertEqual(set(status), {0, 9})
            for edit in ({"id": 9}, {"alias": "A"}, {"old_alias": "a"}, {"objdata_id": 9}):
                with self.assertRaisesRegex(ValueError, "状态"):
                    codec.check_status(status, [edit])
            with self.assertRaisesRegex(ValueError, "状态"):
                pro._prepare(native_tool, w.codec, offline, export, doc, self.od,
                             dict(row="1", selected=[], comments=[dict(id=9, alias="A")]), {}, {"channels": []})
            changed = w.database(w.record("A", 9, 2, flag=0), w.record("Tail", 11))
            self.assertNotEqual(status, codec.window_status(export, changed))
            codec.check_status(status, [dict(id=11, alias="Tail")])

    def test_no_implicit_retirement_of_one_shared_slot(self):
        prior = w.selection()
        prior = replace(prior, channels=tuple(replace(c, hmi_name="Shared") for c in prior.channels))
        first = w.plan(native=prior, reuse_existing_obj=True, explicit_tags=[w.INPUT, w.HIDDEN])
        table = prior.tree.by_name()["table"]
        table.members = table.members[:1]
        new = replace(prior, channels=tuple(c for c in prior.channels if c.path != w.HIDDEN))
        with self.assertRaisesRegex(ValueError, "group approval"):
            w.plan(first["new_wd_raw"], first["new_od_raw"], new, explicit_tags=[w.INPUT])


def node(name, uid, slot, *, business=False):
    def record(tag, alias, ident, kind):
        return dict(strings=[tag, alias, "", ""], scalar_uint32_bytes=w.words(ident, kind, 1, w.UNBOUND).hex())

    fields = dict(name=name, uid=uid, records=[], embedded_record=record("通讯状态", *slot, 2),
                  driver_configuration_blob_hex="abcd")
    rows = []
    if business:
        fields["records"].append(record(w.TEMP1, "Signal", 8, 2))
        rows.append(dict(tag_name=w.TEMP1, var_name="Signal", var_id=8, var_type=2, data_type=7,
                         rw_dir=2, scalar_index=3, ch_index=0, vector_index=0))
    return dict(name=name, native_fields=fields, channel_count=len(rows), channels=rows)


class OnlineTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "synthetic.MCP"
        self.path.write_bytes(b"preimage")
        self.sha = pro._sha(self.path)
        self.uid = r"Drivers\S7Plus.V2.ui"
        self.target = node("设备0", self.uid, ("", w.UNBOUND), business=True)
        self.peer = node("设备2", "Other.ui", ("Other", 0), business=True)
        self.devices = dict(ok=True, module_id=1, write_attempted=False, native_device_document_dirty_int32=0,
                            devices=[self.target, self.peer])
        self.data = dict(module_id=2, native_write_attempted=False,
                         records=[dict(name=n, native_id=i, native_type=2, comment="Old")
                                  for n, i in (("Signal", 8), ("Other", 0))])
        self.edit = dict(alias="Signal", path=w.TEMP1, id=8, kind=2, before="Old", comment="New")
        self.report = dict(stages=dict(capabilities=dict(compiled_kinds=[
            "data-edit", "device-tree-flush", "data-flush", "root-flush", online.ROOT85])))
        self.bridge = SimpleNamespace(inspect=self.inspect, expected_sha=self.sha, report=self.report,
                                      project=self.path, identity={"pid": 1}, execute=Mock())
        self.request = dict(dry_run=False, device="设备0", identity=None, edits=[self.edit],
                            editor=self.bridge.identity, expected_sha=self.sha)

    def inspect(self, phase, actions, clean):
        result = [self.devices, self.data]
        if clean:
            result += [dict(module_dirty=0, records=self.data["records"]),
                       dict(ready_if_finally_saved=True, original_worker_ready_with_existing_window=True,
                            calls_full_project_check_in_read=False)]
        return result

    def proof(self, uid):
        cfg = sha256(bytes.fromhex("abcd")).hexdigest()
        self.target["native_fields"]["uid"] = uid
        self.target.update(uid=uid, configuration_sha256=cfg, driver_path=uid, store_preflight=dict(
            supported=True, uid=uid, write_attempted=False, configuration_sha256=cfg,
            file_version="8.0.1.27", image_sha256="a"*64))

    def catalog(self):
        return online.catalog(self.bridge, "catalog", "设备0", None)

    def test_business_sharing_allowed_but_status_reuse_and_drift_refused(self):
        before = self.catalog()
        actions, expected = notes.online_actions(before, [self.edit], False)
        self.assertEqual(actions[0]["target"]["native_id"], 8)
        self.assertEqual(before.variables["signal"]["comment"], "Old")
        self.assertEqual(expected.variables["signal"]["comment"], "New")
        self.assertTrue(before.variables["other"]["is_system"])
        for label in ("SIGNAL", ""):
            self.peer.update(node("设备2", "Other.ui", (label, 8)))
            current = self.catalog()
            self.assertTrue(current.variables["signal"]["is_system"])
            for preview in (True, False):
                with self.assertRaises(ValueError):
                    notes.online_actions(current, [self.edit], preview)
            edited = deepcopy(current)
            edited.variables["signal"]["comment"] = "New"
            with self.assertRaisesRegex(ValueError, "status"):
                current.check(edited, {})
        self.peer.update(status_variable_id=0, status_variable_name="Other")
        with self.assertRaisesRegex(ValueError, "status binding"):
            self.catalog()

    def test_save_capability_precedes_first_edit(self):
        for uid in (w.UI, self.uid):
            self.proof(uid)
            report = notes.run_online(self.bridge, dict(self.request, dry_run=True), self.report)
            self.assertEqual(report["target"]["uid"], uid)
        for change in (dict(store_preflight=None), dict(driver_path=r"D:\Other\Siemens_S7plus_1200_1500_Tag.ui")):
            self.proof(w.UI)
            self.target.update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                notes.run_online(self.bridge, self.request, self.report)
        for bad in (dict(uid=w.UI), dict(file_version=""), dict(file_version="0.0.0.0"),
                    dict(supported=False), dict(image_sha256="invalid"), dict(configuration_sha256="f"*64),
                    dict(write_attempted=True), None):
            self.proof(self.uid)
            if bad is None:
                self.target.pop("store_preflight")
            else:
                self.target["store_preflight"].update(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                notes.run_online(self.bridge, self.request, self.report)
        self.proof("S7TCP.ui")
        with self.assertRaises(ValueError):
            notes.run_online(self.bridge, self.request, self.report)
        self.proof(self.uid)
        self.report["stages"]["capabilities"]["compiled_kinds"].remove("root-flush")
        with self.assertRaisesRegex(ValueError, "capabilities"):
            notes.run_online(self.bridge, self.request, self.report)
        self.bridge.execute.assert_not_called()

    def test_verified_memory_then_failed_store_reports_disk_and_never_replays(self):
        self.proof(self.uid)
        self.bridge.execute.side_effect = lambda *_: self.data["records"][0].update(comment="New")
        with patch.object(notes, "verify_edits"), patch.object(
                persistence, "save_project", side_effect=OSError("STORE failed")) as save:
            with self.assertRaisesRegex(RuntimeError, "内存已回读修改.*磁盘与前像相同.*保存未确认"):
                notes.run_online(self.bridge, self.request, self.report)
        save.assert_called_once()
        self.bridge.execute.assert_called_once()

    def test_comments_4096_utf16_units_and_no_partial_truncation(self):
        full = "🧪"*2048
        self.assertEqual(notes.comment(full), full)
        for bad in (full + "a", "字"*4095 + "🧪", "\udfff"):
            with self.assertRaises(ValueError):
                notes.comment(bad)
            with self.assertRaises(ValueError):
                notes.online_actions(self.catalog(), [dict(self.edit, comment=bad)], False)
            with self.assertRaises(ValueError):
                notes.set_notes(native_tool, w.codec, w.database(w.record("Signal", 8, 2)),
                                [dict(self.edit, before="", comment=bad)])


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.work / "synthetic.MCP"
        self.project.write_bytes(b"synthetic")
        self.sha = pro._sha(self.project)
        self.scope = self.work / "scope.json"
        self.scope.write_bytes(b"{}")
        self.pin = pro._sha(self.scope)
        self.binding = ProBindingConfig(
            hmi_device="设备0", hmi_mode="online_pro", plc_cpu="CPU-B", hmi_project_path=str(self.project),
            hmi_options=dict(scope_config=str(self.scope), scope_sha256=self.pin, evidence_dir=str(self.work)))
        self.editor = dict(process_id=41, creation_filetime=1841, native_thread_id=1, engine_sha256="a"*64,
                           editor_image_sha256="b"*64, bridge_bootstrap_scope_sha256="c"*64)

    def report(self, **fields):
        return dict(dict(ok=True, project=str(self.project), editor=self.editor, scope_sha256=self.pin,
                         project_sha256_before=self.sha, project_sha256_after=self.sha,
                         target=dict(path=["设备0"], uid=w.UI), channels={}, variables={}, cpu="CPU-B"), **fields)

    def overlapping_report(self, cpu, *, wrong_owner=False):
        from contextlib import chdir
        from pro_s7plus_payload import ProDriverPayload

        payload = ProDriverPayload.parse(w.payload())
        types = payload.tree.by_name()
        base = types[payload.tree.root]
        roots = {"CPU-A": "Line-A", "CPU-B": "Line-A.Blocks"}
        base.members = tuple(replace(base.members[0], name=name, type_name=key) for key, name in roots.items())
        types["data"].members = (replace(types["data"].members[2], name="Run", type_name="Bool"),)
        payload.tree.types += tuple(replace(types[w.CPU], name=key) for key in roots)
        payload.project_list = tuple(replace(payload.project_list[0], name=key) for key in roots)
        paths = [name + ".Blocks.DB.Run" for name in roots.values()]
        payload.indices = tuple(payload.scalar_paths().index(path) for path in paths)
        queue = fixture.FixtureQueue(self.project, self.scope)
        queue.config = payload.encode()
        queue.include_status = True
        self.project.write_bytes(_pro_jet(w.database(), w.wnd()))
        self.sha = pro._sha(self.project)
        queue.variables = lambda: [dict(native_id=0, name=w.STATUS, native_type=1)]

        def change(kind, reply):
            if kind != "device-catalog":
                return
            row = reply["action_preimages"][0]["before"]["devices"][0]
            row.update(status_variable_id=0, status_variable_name=w.STATUS, channel_count=2)
            for i, (key, path, slot) in enumerate(zip(roots, paths, payload.indices, strict=True)):
                row["native_fields"]["records"].append(dict(strings=[path, "", "", ""], extension_null=True,
                                                            scalar_uint32_bytes=w.words(w.UNBOUND, 1, 0, 1).hex()))
                row["channels"].append(dict(tag_name=path, var_name="", var_id=w.UNBOUND, var_type=1,
                                            vector_index=i, ch_index=i, scalar_index=slot, data_type=1,
                                            rw_dir=2, project_key="CPU-A" if wrong_owner else key))
        queue.change = change
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]), \
                patch.object(transport, "configure", return_value=queue), chdir(folder):
            report = pro._online_worker(dict(op="catalog", project=str(self.project), scope=str(self.scope),
                                             pin=self.pin, cpu=cpu, device="设备0", identity=None))
        return json.loads(json.dumps(report)), paths

    def test_pro_overlapping_real_tree_roots_map_only_selected_cpu_same_named_db_leaf(self):
        from engine.core.naming import native_root, channel_root, native_path

        manifest = dict(schema="mcgs-plc-tags/v1", driver_family="siemens-s7plus", tags=[
            dict(plc_tag="DB.Run", container_kind="global_db", gvl="DB", symbol_parts=["DB", "Run"])])
        for i, cpu in enumerate(("CPU-A", "CPU-B")):
            with self.subTest(cpu=cpu):
                report, paths = self.overlapping_report(cpu)
                root = report["root_aliases"][cpu]
                self.assertIsNone(native_root(paths[1]))
                self.assertEqual(native_root(paths[1], owner="Line-A.Blocks"), "Line-A.Blocks")
                self.assertEqual(native_root('Line-A.Tags."A.Blocks.B".Run'), "Line-A")
                self.assertEqual([report["available_project_keys"][p] for p in paths], ["CPU-A", "CPU-B"])
                binding = replace(self.binding, plc_cpu=cpu)
                tag = CanonicalTagIR(symbolic_path="DB.Run", hmi_channel_path=paths[1])
                self.assertEqual(native_path(binding, tag), paths[1])
                quoted = 'DB."A.Blocks.B".Run'
                self.assertEqual(native_path(binding, CanonicalTagIR(symbolic_path=quoted)),
                                 cpu + ".Blocks." + quoted)
                client = pro.ProBridge(binding, runner=Mock(return_value=report))
                choice = dict(symbol="DB.Run", tag=cpu + ".Blocks.DB.Run")
                channels, _, _ = pro._catalog(client, manifest, [choice])
                self.assertEqual(channel_root(channels), root)
                self.assertEqual(choice["tag"], paths[i])
                self.assertEqual(channels[i].symbolic_path, "DB.Run")
                self.assertEqual(channels[1-i].symbolic_path, paths[1-i])
                sibling = dict(symbol="DB.Run", tag=paths[1-i])
                with self.assertRaisesRegex(ValueError, "CPU"):
                    pro._catalog(client, manifest, [sibling])

    def test_pro_scalar_owner_must_match_native_probe_and_every_available_path(self):
        with self.assertRaisesRegex(ValueError, "CPU"):
            self.overlapping_report("CPU-B", wrong_owner=True)
        report, paths = self.overlapping_report("CPU-B")
        for edit in ("missing", "reassigned", "index", "root"):
            bad = deepcopy(report)
            if edit == "missing":
                del bad["available_project_keys"][paths[1]]
            elif edit == "reassigned":
                bad["channels"][paths[1]]["project_key"] = "CPU-A"
            elif edit == "index":
                bad["channels"][paths[1]]["scalar_index"] = 0
            else:
                bad["root_alias"] = "Line-A"
            with self.subTest(edit=edit), self.assertRaisesRegex(ValueError, "CPU"):
                pro.ProBridge(self.binding, runner=Mock(return_value=bad)).catalog()
        report.pop("available_project_keys")
        for row in report["channels"].values():
            row.pop("project_key")
        client = pro.ProBridge(self.binding, runner=Mock(return_value=report))
        with self.assertRaisesRegex(ValueError, "CPU"):
            pro._catalog(client, {"tags": []})

    def test_tia_permission_needs_positive_evidence_and_noninput(self):
        binding = replace(self.binding, s7plus_direction_policy="tia",
                          hmi_options={"native_paths": {"Input": w.INPUT}})
        tag = CanonicalTagIR(access="RW", symbolic_path="Input", external_accessible=True,
                             external_visible=True, logical_address="%MW8")
        for evidence, expected in (({}, 0), (dict(external_writable=False), 0), (dict(external_writable=True), 2),
                                   (dict(external_writable=True, external_accessible=None), 0),
                                   (dict(external_writable=True, address_area="I"), 0),
                                   (dict(external_writable=True, logical_address="EW2"), 0),
                                   (dict(external_writable=True, logical_address="%I0.1"), 0)):
            item = DiffItem(hmi_var_name="Input", new_tag=replace(tag, **evidence))
            self.assertEqual(pro._select_online(binding, [item])[0]["rw_dir"], expected)
            item = replace(item, new_tag=replace(item.new_tag, access="WO"))
            if expected:
                self.assertEqual(pro._select_online(binding, [item])[0]["rw_dir"], 1)
            else:
                with self.assertRaisesRegex(ValueError, "只写"):
                    pro._select_online(binding, [item])

    def test_manifest_direction_cannot_expand_in_native_replanning(self):
        flags = dict(ExternalAccessible=True, ExternalWritable=True)
        row = dict(symbol_parts=["DB", "X"], container_kind="global_db", external_flags=flags, rw_dir=1)
        self.assertEqual(online.tia_records([row]), [row])
        for change in (dict(external_flags={}), dict(external_flags=dict(flags, ExternalWritable=False)),
                       dict(root_logical_address="%I1.2"), dict(is_input=True),
                       dict(external_flag_evidence={"ExternalWritable": [("DB", None), ("X", True)]})):
            denied = dict(row, **change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "write-only"):
                online.tia_records([denied])
            restricted, = online.tia_records([dict(denied, rw_dir=2)])
            self.assertEqual(restricted["rw_dir"], 0)
        for invalid in (dict(rw_dir=True), dict(rw_dir=3),
                        dict(external_flag_evidence={"ExternalAccessible": [("DB", False), ("X", True)]})):
            with self.assertRaises(ValueError):
                online.tia_records([dict(row, **invalid)])

    def test_delete_refused_even_for_one_id_with_multiple_paths(self):
        for paths in ((), (w.TEMP1,), (w.TEMP1, w.TEMP2)):
            item = DiffItem(action=DiffAction.DELETE, hmi_var_id=9, approved_channel_paths=paths)
            for mode in ("offline_mcp", "online_pro"):
                with patch.object(pro, "_binding", return_value=self.project), patch.object(pro, "_worker") as worker:
                    result = pro.execute_real(replace(self.binding, hmi_mode=mode), [item], dry_run=False,
                                              raw_root=self.work, expected_sha256=self.sha)
                    self.assertFalse(result.receipt["committed"])
                    worker.assert_not_called()

    def test_old_or_current_engine_must_pin_live_name_capability_and_editor(self):
        tags = [{"var_name": "字"*256}]
        feature = "pro-s7plus-name-512/v1"
        for engine in ("a"*64, "d"*64):
            report = self.report(editor=dict(self.editor, engine_sha256=engine),
                                 stages=dict(capabilities=dict(engine_sha256=engine, features=[feature])))
            client = pro.ProBridge(self.binding, runner=Mock(return_value=report))
            client.catalog()
            with patch.object(native_aliases, "_installed_pro_bridge", side_effect=AssertionError("disk release")):
                client._check_names(tags)
                for change in (dict(features=[]), dict(engine_sha256="e"*64)):
                    prior = client.capabilities
                    client.capabilities = dict(prior, **change)
                    with self.assertRaisesRegex(ValueError, "62 字节"):
                        client._check_names(tags)
                    client.capabilities = prior
                client.editor["creation_filetime"] += 1
                with self.assertRaisesRegex(ValueError, "62 字节"):
                    client._check_names(tags)
                with self.assertRaisesRegex(ValueError, "512"):
                    client._check_names([{"var_name": "字"*257}])

    def test_other_document_must_have_clean_correlated_identity_and_hashes(self):
        other = str(self.work / "other.mcp")
        connection = self.work / "connection.json"
        connection.write_text(json.dumps(dict(scope_sha256=self.pin, scope_config=str(self.scope),
                                               target=dict(pid=41, creation_filetime=1841))), encoding="utf8")
        self.binding.hmi_options["connection"] = str(connection)
        for fields in (dict(project=other), dict(other_project=True, write_attempted=False, actual_project=other)):
            def call(**delta):
                report = self.report(**{**fields, **delta})
                pro.ProBridge(self.binding, runner=Mock(return_value=report)).catalog()

            with self.assertRaisesRegex(ValueError, "^PRO_OTHER_PROJECT$"):
                call()
            for bad in (dict(editor=dict(self.editor, creation_filetime=123)),
                        dict(editor=dict(self.editor, process_id=0)), dict(write_attempted=True),
                        dict(project_sha256_before="e"*64), dict(project_sha256_after="e"*64),
                        dict(scope_sha256="e"*64), dict(native_result_may_be_partial=True),
                        dict(actual_project=str(self.project)), dict(actual_project=str(self.work / "x/../synthetic.MCP")),
                        dict(transport_state="PRO_OTHER_PROJECT")):
                with self.assertRaises(ValueError) as caught:
                    call(**bad)
                self.assertNotEqual(str(caught.exception), "PRO_OTHER_PROJECT")

    def test_other_project_short_inspect_receipt_survives_worker_transport(self):
        from contextlib import chdir

        queue = fixture.FixtureQueue(self.project, self.scope)

        def submit(request, ident, timeout):
            self.assertEqual(request["op"], transport.INSPECT)
            self.assertTrue(request["capability_only"])
            return dict(self.editor, ok=True, op=transport.INSPECT, request_id=ident, other_project=True,
                        queue_request_sha256=sha256(queue.request_bytes(request, ident)).hexdigest(),
                        actual_project=str(self.work / "other.MCP"), write_attempted=False,
                        engineering_delivery_scope_sha256=self.pin)

        def worker(folder, request):
            with chdir(folder):
                return json.loads(json.dumps(pro._online_worker(request)))

        queue.submit = Mock(side_effect=submit)
        with patch.object(transport, "configure", return_value=queue), patch.object(pro, "_worker", side_effect=worker), \
                patch.object(pro, "_saved_status") as status:
            with self.assertRaisesRegex(ValueError, "^PRO_OTHER_PROJECT$"):
                pro.ProBridge.from_binding(self.binding).catalog()
            queue.submit.assert_called_once()
            status.assert_not_called()

    def test_locked_discovery_uses_real_client_and_structured_other_document_result(self):
        from contextlib import chdir

        accessed = []
        original = Path.open

        def locked(path, *args, **kwargs):
            if path == self.project:
                accessed.append(path)
                raise PermissionError("WinError 32")
            return original(path, *args, **kwargs)

        for other in (False, True):
            queue = fixture.FixtureQueue(self.project, self.scope)

            def submit(request, ident, timeout):
                self.assertEqual(request["op"], transport.INSPECT)
                action, = json.loads(Path(request["inspection_file"]).read_bytes())["actions"]
                self.assertTrue(action["catalog_only"])
                self.assertEqual(action["kind"], "device-catalog")
                return dict(self.editor, ok=True, write_attempted=False, op=transport.INSPECT, request_id=ident,
                            queue_request_sha256=sha256(queue.request_bytes(request, ident)).hexdigest(),
                            engineering_delivery_scope_sha256=self.pin, catalog_only=True, project_sha256=None,
                            other_project=other, actual_project=str(self.work / "other.mcp" if other else self.project),
                            root="0x12345678", inspection_completed=True, unsupported_actions=[], partial_inspection=False,
                            features=["device-catalog"], all_requested_features_available=True,
                            action_preimages=[dict(action, before=queue.devices())])

            queue.submit = Mock(side_effect=submit)

            def worker(folder, request):
                with chdir(folder):
                    return json.loads(json.dumps(pro._online_worker(request)))

            with patch.object(Path, "open", locked), patch.object(transport, "configure", return_value=queue), \
                    patch.object(pro, "_worker", side_effect=worker):
                client = pro.ProBridge.from_binding(self.binding, catalog_only=True)
                if other:
                    with self.assertRaisesRegex(ValueError, "^PRO_OTHER_PROJECT$"):
                        client.device_catalog()
                else:
                    digest, rows = client.device_catalog()
                    self.assertIsNone(digest)
                    self.assertEqual(rows[0]["name"], "设备0")
                for op in (client.COMMENTS, client.CATALOG, client.SYNC):
                    with self.assertRaisesRegex(ValueError, "只读"):
                        client._call(op)
                queue.submit.assert_called_once()
                self.assertEqual(accessed, [])
        with patch.object(Path, "open", locked), self.assertRaises(PermissionError):
            pro.ProBridge.from_binding(self.binding)

    def test_second_plan_requires_matching_native_cpu_and_aliases(self):
        args = SimpleNamespace(tia_plc="工位/CPU-B", var_prefix="", reuse_existing_obj=False)
        cache = self.work / "synthetic.aglink"
        cache.write_bytes(w.CACHE)
        digest = pro._sha(cache)
        for root in ("Line-A", "中文-站.子组"):
            aliases = {"CPU-A": root, "CPU-B": root + ".Blocks"}
            a = dict(tag=root + ".Blocks.DB.Run", project_key="CPU-A")
            b = dict(tag=root + ".Blocks.Tags.DB.Run", project_key="CPU-B")
            for explicit in (False, True):
                source = dict(path=str(cache), sha256={cache.name: digest})
                options = dict(device="设备0", import_all=not explicit, cache_file=str(cache), bind_variables=True)
                if explicit:
                    options.update(tags=[dict(tag=b["tag"])])
                importing = dict(options)
                first = dict(channels=[a, b], root_aliases=aliases)
                self.assertTrue(online.narrow_plan(first, args, source, options, importing, {}))
                self.assertEqual(options["tags"], [{"tag": b["tag"]}])
                self.assertEqual(options, importing)
                second = dict(device="设备0", channels=[b], root_aliases=aliases, cache_sha256=digest,
                              selected_project_keys=["CPU-B"], live_project_key="CPU-B")
                self.assertEqual(online.verify_source(second, options, source, None), cache)
                for bad in (dict(channels=[a, b]), dict(channels=[dict(b, project_key="CPU-A")]),
                            dict(channels=[{"tag": b["tag"]}]), dict(selected_project_keys=["CPU-A", "CPU-B"]),
                            dict(root_aliases={**aliases, "CPU-A": "Other"})):
                    with self.subTest(bad=bad), self.assertRaises((RuntimeError, ValueError)):
                        online.verify_source(dict(second, **bad), options, source, None)
            with self.assertRaises(ValueError):
                online.narrow_plan(first, args, {}, dict(tags=[a]), {}, {})
            with self.assertRaises(ValueError):
                online.root_for_tag(b["tag"], aliases)


if __name__ == "__main__":
    unittest.main()
