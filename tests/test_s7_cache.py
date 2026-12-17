"""Offline S7Plus acceptance. Never open the test source in an editor or write to it."""
from dataclasses import replace
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import time
import tempfile
from types import SimpleNamespace
import unittest
import zipfile
from unittest.mock import patch

from engine.adapters.hmi import mcgs_stu_batch as batch, mcgs_stu_bridge as stu, s7_cache
from engine.adapters.hmi.mcgs_stu_cleanup import DELETE, McgsStuCleanupBridge
from engine.adapters.plc.simaticml import SimaticML
from engine.core.diff_engine import build_plan
from engine.core.rollback import create_backup
from engine.ir.models import BindingConfig, DiffAction, DiffItem
from tests.external_samples import native_enabled, sample


_ROOT = Path(__file__).resolve().parents[1]
_SAMPLE = sample("STU_BLANK_PROJECT")
_RAW = sample("TIA_RAW")
_PROJECT = sample("TIA_PROJECT")
_MANIFEST = sample("TIA_MANIFEST")
_RECEIPT = sample("TIA_CACHE_RECEIPT")
_CACHE = _RECEIPT.with_name("latest.aglink")
_FILES = (_SAMPLE, _PROJECT, *(_PROJECT.parent / k for k in s7_cache._COMPONENTS),
          _MANIFEST, _RAW / "collector_receipt.json", _RECEIPT, _CACHE)
_AVAILABLE = (native_enabled() and os.name == "nt"
              and all(p.is_file() and not p.is_symlink() for p in _FILES))


def _hashes():
    return {str(p): stu._sha(p) for p in _FILES}


def isolated_sample(work: Path):
    """Pair the replay export with its verified saved snapshot in a private directory."""
    if not _AVAILABLE:
        raise unittest.SkipTest("需要显式提供 V21 工程、采集目录、清单、符号缓存和空白 Stu 样本")
    work = Path(work).resolve()
    raw, project, mcs = work / "raw", work / "PLC" / _PROJECT.name, work / "空白工程.MCS"
    (project.parent / "System").mkdir(parents=True)
    receipt = json.loads(_RECEIPT.read_bytes())
    saved = {k.replace("\\", "/"): v for k, v in receipt["staged_project_pre_post_sha256"].items()}
    for key in (project.name, *s7_cache._COMPONENTS):
        shutil.copyfile(_PROJECT.parent / key, project.parent / key)
        if stu._sha(project.parent / key) != saved[key]:
            raise ValueError(f"离线 TIA 测试快照不符 {key}")
    shutil.copyfile(_SAMPLE, mcs)
    shutil.copyfile(mcs, Path(str(mcs) + ".bak"))
    shutil.copytree(_RAW, raw)
    capture = json.loads((raw / "collector_receipt.json").read_bytes())
    origin = json.loads(_MANIFEST.read_bytes())["project"]
    if (capture["cpu_name"] != origin["device_name"] or Path(capture["project"]["path"]).name != project.name
            or capture["project"]["saved_last_modified_utc"] != origin["saved_last_modified_utc"]):
        raise ValueError("测试副本与采集工程保存版本不符")
    # Only the replay receipt's paths change. Never rewrite the source receipt or XML.
    capture["raw_root"] = str(raw)
    for key in ("project", "project_before", "project_after"):
        capture[key]["path"] = str(project)
    (raw / "collector_receipt.json").write_text(json.dumps(capture, ensure_ascii=False), encoding="utf-8")
    binding = BindingConfig(hmi_device="设备0", name="空白设备验收", hmi_project_path=str(mcs), plc_project_path=str(project),
                            hmi_mode="offline_mcs", plc_cpu=capture["cpu_name"], hmi_driver="siemens_s7plus",
                            s7plus_direction_policy="tia")
    return binding, raw


class CacheGenerationTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.work / "PLC" / "项目.ap21"
        (self.project.parent / "System").mkdir(parents=True)
        self.project.write_bytes(b"metadata")
        for name in s7_cache._COMPONENTS:
            (self.project.parent / name).write_bytes(name.encode())
        (self.project.parent / "unrelated.txt").write_bytes(b"do not copy")
        self.before = s7_cache._fingerprints(self.project)
        self.output = self.work / "symbols.aglink"
        self.driver = self.work / "trusted"
        self.driver.mkdir()
        for component in ("S7Plus-V9.2.ui", "AGLink40.dll", "dependency.dll"):
            (self.driver / component).write_bytes(component.encode())
        self.enterContext(patch.object(s7_cache, "_vendor", return_value=self.driver))
        self.compiler = self.enterContext(patch.object(s7_cache, "_build_probe", side_effect=self.build))
        self.calls = []

    def build(self, work, sources, pins, name):
        self.assertTrue(set(s7_cache._ROLE_SOURCES).issubset(sources))
        for file, expected in s7_cache._driver_hashes(self.driver).items():
            self.assertIn(file.encode(), pins)
            self.assertIn(expected.encode(), pins)
        (work / (name + ".exe")).write_bytes(b"test-only" + b"".join(sources.values()) + pins)

    def probe(self, command, work):
        exe, vendor, staged, cache = command
        self.calls.append(staged.name)
        self.assertEqual(exe.name, "G2SymbolProbe.exe")
        self.assertEqual(vendor, self.work / "trusted")
        self.assertTrue(staged.is_relative_to(work))
        self.assertFalse((staged.parent / "unrelated.txt").exists())
        self.assertFalse(staged.samefile(self.project))
        self.assertEqual(stu._sha(staged), self.before[self.project.name])
        if staged.suffix == ".ap21":
            return json.dumps(dict(activation=1, module_verified=True, load="0xFFFA0075", root_nonnull=False))
        cache.write_bytes(s7_cache._AGLINK + b"sample")
        return json.dumps(dict(activation=0, module_verified=True, load="0x00000000", root_nonnull=True, children=2, save=0, free=0))

    def test_companion_gets_only_three_files_and_isolated_v20_alias(self):
        with patch.object(s7_cache, "_process", side_effect=self.probe):
            mode = s7_cache._generate(self.project, self.before, "mcgs_stu", self.output)
        self.assertEqual(mode, "alias_ap20")
        self.assertEqual(self.calls, ["S7PlusInput.ap21", "S7PlusInput.ap20"])
        self.assertEqual(self.output.read_bytes(), s7_cache._AGLINK + b"sample")
        self.assertEqual(s7_cache._fingerprints(self.project), self.before)
        self.assertFalse(self.project.with_suffix(".ap20").exists())

    def test_prepare_s7_preserves_verified_qualified_input_for_bare_single_cpu_and_reuse(self):
        raw = self.work / "raw"
        table = raw / "tag_tables" / "Signals.xml"
        table.parent.mkdir(parents=True)
        table.write_bytes(b'<SW.Tags.PlcTagTable Name="Signals"><SW.Tags.PlcTag Name="Ready" '
                          b'DataTypeName="Bool" /></SW.Tags.PlcTagTable>')
        receipt = dict(ok=True, schema="tia-openness-collector/v1", command="export", access_mode="attach",
                       raw_root=str(raw), cpu_name="CPU_1", plc_name="CPU_1", device_name="Line-A",
                       qualified_name="Line-A/CPU_1", project=dict(path=str(self.project), tia_major_version=21,
                       saved_last_modified_utc="2026-01-01T00:00:00Z", is_modified=False),
                       capture=dict(saved_revision_stable=True, save_state_known=True, preview_only=False, complete=True),
                       cache_index={"tag_tables/Signals.xml": dict(collection="tag_tables", name="Signals",
                                                                   sha256=stu._sha(table))})
        evidence = raw / "collector_receipt.json"
        evidence.write_text(json.dumps(receipt))
        cfg = BindingConfig(plc_project_path=str(self.project), plc_cpu="line-A/CPU_1")
        root = self.work / "cache"
        with patch.object(s7_cache, "_process", side_effect=self.probe), \
                patch.object(s7_cache, "_cached_paths", return_value=({}, self.work / "map.json")):
            result = s7_cache.prepare_s7(cfg, raw, root)
            self.assertEqual(result.plc_cpu, cfg.plc_cpu)
            self.assertEqual(s7_cache.prepare_s7(cfg, raw, root, reuse_only=True), result)
            rules = s7_cache._skill()[1]
            manifest = rules.load_manifest(result.hmi_options["tia_tags_manifest"], tia_plc=cfg.plc_cpu)
            self.assertEqual(manifest["plc"]["qualified_name"], "Line-A/CPU_1")
            self.assertEqual(manifest["plc"]["name"], "CPU_1")
            self.assertEqual(len(manifest["tags"]), 1)
            with self.assertRaisesRegex(ValueError, "CPU"):
                s7_cache.prepare_s7(replace(cfg, plc_cpu="Line-B/CPU_1"), raw, root, reuse_only=True)
            receipt["device_name"] = "Line-B"
            evidence.write_text(json.dumps(receipt))
            with self.assertRaisesRegex(ValueError, "身份"):
                s7_cache.prepare_s7(cfg, raw, root)
            self.assertEqual(self.calls, ["S7PlusInput.ap21", "S7PlusInput.ap20"])

    def test_manifest_key_prunes_preview_stage_and_recovery_before_hashing(self):
        raw = self.work / "raw"
        production = raw / "db" / "DB.xml"
        production.parent.mkdir(parents=True)
        production.write_bytes(b"<DB/>")
        model = s7_cache._skill()[0]
        receipt = {"cache_index": {}}

        def key():
            return s7_cache._manifest_key(raw, receipt, model.COLLECTIONS)

        before = key()
        for prefix in (".preview-", ".stage-", ".recovered-"):
            private = raw / (prefix + "a"*32) / "db" / "DB.xml"
            private.parent.mkdir(parents=True, exist_ok=True)
            private.write_bytes(b"<private/>")
        with patch.object(model, "xml_inputs", wraps=model.xml_inputs) as enumeration, \
                patch.object(s7_cache, "_sha", wraps=s7_cache._sha) as digest:
            self.assertEqual(key(), before)
            enumeration.assert_called_once_with(raw)
            digest.assert_called_once_with(production)
        production.write_bytes(b"<DB name='changed'/>")
        self.assertNotEqual(key(), before)
        receipt["cache_index"] = {"db/DB.xml": {"sha256": "0"*64}}
        with self.assertRaisesRegex(ValueError, "XML"):
            key()

    def test_all_native_extensions_and_saved_snapshot_manifest_round_trip(self):
        raw = self.work / "raw"
        fixtures = Path(__file__).parent / "fixtures"
        for name in s7_cache._skill()[0].COLLECTIONS:
            shutil.copytree(fixtures / name, raw / name)
        for extra in fixtures.glob("*.json"):
            shutil.copyfile(extra, raw / extra.name)
        index = {path.relative_to(raw).as_posix(): dict(collection=path.parent.name, name=path.stem, sha256=stu._sha(path))
                 for path in raw.glob("*/*.xml") if path.parent.name in ("db", "types", "tag_tables", "technology")}
        for suffix in (".ap14", ".ap15", ".ap15_1", ".ap16", ".ap17", ".ap18", ".ap19", ".ap20",
                       ".ap21", ".ap22_1", ".als27", ".ams27_1", ".zap31"):
            key = s7_cache.tia_version_key(suffix)
            with self.subTest(key=key), patch.object(s7_cache, "_process", side_effect=self.probe), \
                    patch.object(s7_cache, "_cached_paths", return_value=({}, self.work / "map.json")):
                self.project = self.project.with_suffix(suffix.upper())
                self.project.write_bytes(b"metadata")
                self.before = s7_cache._fingerprints(self.project)
                self.calls.clear()
                cfg = BindingConfig(plc_project_path=str(self.project))
                project = dict(path=str(self.project), tia_major_version=int(re.search(r"\d+", suffix).group()), tia_version_key=key,
                               saved_last_modified_utc="2026-01-01T00:00:00Z", is_modified=False)
                receipt = dict(ok=True, schema="tia-openness-collector/v1", command="export", project=project,
                               capture=dict(saved_revision_stable=True, save_state_known=True, preview_only=False,
                                            complete=True), access_mode="attach", cpu_name="CPU",
                               raw_root=str(raw), cache_index=index)
                (raw / "collector_receipt.json").write_text(json.dumps(receipt))
                result = s7_cache.prepare_s7(cfg, raw, self.work / "cache")
                opts = result.hmi_options
                rules = s7_cache._skill()[1]
                manifest = rules.load_manifest(opts["tia_tags_manifest"], tia_plc="CPU")
                proof = manifest["provenance"]
                self.assertEqual(proof[s7_cache.snapshot_key(self.project)], s7_cache._fingerprints(self.project.resolve()))
                self.assertEqual(proof["aglink_cache_sha256"], stu._sha(opts["aglink_cache"]))
                tags, *_ = SimaticML().read(raw, receipt, {})
                tag = next(tag for tag in tags if tag.eligibility == "eligible")
                item = DiffItem(canonical_key=tag.canonical_key, symbolic_path=tag.symbolic_path, new_tag=tag)
                self.assertEqual(stu._manifest(result, raw, [item])["manifest_sha256"], manifest["manifest_sha256"])
                self.assertEqual(s7_cache.prepare_s7(cfg, raw, self.work / "cache", reuse_only=True), result)
                expected = ["S7PlusInput" + suffix]
                if suffix == ".ap21":
                    expected.append("S7PlusInput.ap20")
                self.assertEqual(self.calls, expected)
                changed = self.project if suffix.startswith(".zap") else self.project.parent / s7_cache._COMPONENTS[0]
                changed.write_bytes(key.encode())
                with self.assertRaisesRegex(ValueError, "指纹"):
                    s7_cache.prepare_s7(cfg, raw, self.work / "cache", reuse_only=True)

    @unittest.skipUnless(os.name == "nt", "Requires the .NET Framework compiler")
    def test_compiled_g2_extension_filter_without_loading_the_driver(self):
        # A different entry point exercises just the predicate, never the native worker.
        csc = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework/v4.0.30319/csc.exe"
        harness = self.work / "Check.cs"
        harness.write_text("""
using System.Collections.Generic;
static class G2Pins { internal static Dictionary<string,string> Files = new Dictionary<string,string>(); }
static class Check {
    static void Main(string[] args) {
        foreach (string path in args) System.Console.Write(!G2SymbolProbe.IsTiaProject(path) ? '0' :
            G2SymbolProbe.CanRetryAlias(path) ? '2' : '1');
    }
}
""")
        exe = self.work / "Check.exe"
        subprocess.run([csc, "/nologo", "/noconfig", "/reference:System.dll", "/reference:System.Web.Extensions.dll",
                        "/reference:System.Core.dll", "/platform:x86", "/main:Check", "/out:" + str(exe),
                        harness, s7_cache._PROBE_SOURCE,
                        *(_ROOT / "bridges/mcgs-engineering/assets/stu-native/src" / name for name in s7_cache._ROLE_SOURCES)],
                       cwd=self.work, check=True, capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
        names = ["x.AP" + s for s in ("14", "15", "15_1", "16", "17", "18", "19", "20", "21",
                                     "13", "15_0", "15_2", "22", "21.zip", "16_1")]
        names.extend(["x.als24", "x.AMS23_2", "x.ZaP202", "x.ap21_", "x.ZIP20", "x.ALS_1"])
        expected = "".join("0" if Path(n).suffix not in s7_cache.TIA_VERSIONS else
                           "2" if int(re.search(r"\d+", n).group()) >= 21 else "1" for n in names)
        self.assertEqual(subprocess.check_output([exe, *names], cwd=self.work, timeout=10,
                                                creationflags=subprocess.CREATE_NO_WINDOW), expected.encode())

    @unittest.skipUnless(os.name == "nt", "Requires the .NET Framework compiler")
    def test_pro_reads_direct_first_and_checks_every_synthetic_export(self):
        self._check_aglink_source("pro-native-bridge/delivery/source/sources/ProS7Source.cs",
                                  "ProS7Source", "ProS7RoleBinding")

    @unittest.skipUnless(os.name == "nt", "Requires the .NET Framework compiler")
    def test_stu_reads_direct_first_and_checks_every_synthetic_export(self):
        self._check_aglink_source("stu-native/src/StuS7PlusSource.cs", "S7PlusSource", "StuS7PlusRoleBinding")

    def _check_aglink_source(self, relative, source_type, role_type):
        # Compile the original source unchanged. Only the test's in-memory exports are synthetic.
        shutil.copyfile(_ROOT / "bridges/mcgs-engineering/assets" / relative, self.work / "Source.cs")
        harness = r"""
using System;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Collections.Generic;
namespace McgsInternalBridge {
    sealed class RoleType {
        internal IntPtr AgLink = new IntPtr(1);
        readonly List<Delegate> callbacks = new List<Delegate>();
        internal IntPtr AgLinkExport(string name) {
            string method = name.Substring("AGL_Symbolic_".Length);
            string type = method == "LoadTIAProjectSymbols" ? "LoadProjectFn" :
                method == "GetChildCount" ? "ChildCountFn" :
                method == "SaveAGLinkSymbolsToFile" ? "SaveCacheFn" : "FreeRootFn";
            Delegate fn = Delegate.CreateDelegate(typeof(SourceType).GetNestedType(type, BindingFlags.NonPublic),
                                                  this, method);
            callbacks.Add(fn);
            return Marshal.GetFunctionPointerForDelegate(fn);
        }
        string scenario, log = "";
        bool archive;
        public int LoadTIAProjectSymbols(IntPtr path, ref IntPtr root, uint options) {
            string file = Marshal.PtrToStringAnsi(path);
            string suffix = Path.GetExtension(file);
            log += suffix;
            if (File.ReadAllText(file) != "marker") throw new Exception("input changed");
            string folder = Path.GetDirectoryName(file), system = Path.Combine(folder, "System");
            if (folder == Environment.CurrentDirectory || File.Exists(Path.Combine(system, "PEData.tmp")))
                throw new Exception("unexpected input");
            foreach (string name in new[] {"PEData.idx", "PEData-2.IDX", "PEData.plf", "PEData-3.plf"}) {
                string staged = Path.Combine(system, name);
                if (archive ? File.Exists(staged) : File.ReadAllText(staged) != name)
                    throw new Exception("storage mismatch " + name);
            }
            string output = Path.Combine(folder, "symbols.aglink");
            if (scenario == "existing" || scenario == "premature") File.WriteAllText(output, "partial");
            if (scenario == "directory") Directory.CreateDirectory(output);
            if (scenario == "rejected-change") {
                File.WriteAllText(file, "edited");
                return unchecked((int)0xFFFA0075u);
            }
            if (scenario == "storage-change") File.WriteAllText(Path.Combine(system, "PEData-2.IDX"), "modified");
            if (scenario == "storage-added") File.WriteAllText(Path.Combine(system, "PEData-4.idx"), "new");
            if (scenario == "marker-change") File.WriteAllText(file, "edited");
            if (scenario.StartsWith("alias:")) {
                scenario = scenario.Substring(6);
                return unchecked((int)0xFFFA0075u);
            }
            if (scenario == "null") return 0;
            if (scenario == "unsupported" || scenario == "existing" || scenario == "directory")
                return unchecked((int)0xFFFA0075u);
            if (scenario == "other-null") return 3;
            root = new IntPtr(123);
            if (scenario == "other") return 3;
            if (scenario == "nonnull") return unchecked((int)0xFFFA0075u);
            return 0;
        }
        public int GetChildCount(IntPtr root, out uint count) {
            log += "C"; count = scenario == "empty" ? 0u : 1u;
            return scenario == "child" ? 5 : 0;
        }
        public int SaveAGLinkSymbolsToFile(IntPtr root, IntPtr path) {
            log += "S";
            byte[] data = new byte[] {65,71,76,73,78,75,0,0,1,2,3,4,5,6,7,8};
            if (scenario == "bad-header") data[0] = 0;
            if (scenario == "truncated") Array.Resize(ref data, 8);
            File.WriteAllBytes(Marshal.PtrToStringAnsi(path), data);
            return scenario == "save" ? 6 : 0;
        }
        public int FreeHandle(IntPtr root) {
            if (root != new IntPtr(123)) throw new Exception("invalid handle");
            log += "F";
            return scenario == "release" ? 7 : 0;
        }
        static void Check(string suffix, string scenario, string expected, bool success) {
            var fake = new RoleType { scenario = scenario, archive = suffix.StartsWith(".zap") };
            string path = Path.GetFullPath("input" + suffix);
            File.WriteAllText(path, "marker");
            using (var source = new SourceType(path, null, fake)) {
                bool ok = false;
                try { ok = source.Read().Length == 16; } catch (InvalidOperationException) {}
                if (ok != success || fake.log != suffix + expected || source.AliasUsed != expected.StartsWith(".ap20")
                        || File.ReadAllText(path) != "marker")
                    throw new Exception(scenario + " " + fake.log + " returned=" + ok);
            }
        }
        static int Main() {
            try { Verify(); return 0; }
            catch (Exception error) { Console.Error.WriteLine(error.Message); return 1; }
        }
        static void Verify() {
            Directory.CreateDirectory("System");
            foreach (string name in new[] {"PEData.idx", "PEData-2.IDX", "PEData.plf", "PEData-3.plf", "PEData.tmp"})
                File.WriteAllText(Path.Combine("System", name), name);
            foreach (string suffix in new [] {".ap21", ".ALS23_1", ".ams24", ".zap24"}) {
                Check(suffix, "direct", "CSF", true);
                Check(suffix, "alias:direct", ".ap20CSF", true);
            }
            Check(".ap19", "unsupported", "", false);
            Check(".ap20", "unsupported", "", false);
            Check(".ap21", "existing", "", false);
            Check(".ap21", "directory", "", false);
            Check(".ap21", "rejected-change", "", false);
            Check(".ap21", "alias:unsupported", ".ap20", false);
            foreach (bool retry in new [] {false, true}) {
                string mode = retry ? "alias:" : "", calls = retry ? ".ap20" : "";
                Check(".ap21", mode+"null", calls, false);
                Check(".ap21", mode+"other-null", calls, false);
                Check(".ap21", mode+"nonnull", calls+"F", false);
                Check(".ap21", mode+"other", calls+"F", false);
                foreach (string fault in new[] {"empty", "child", "premature"})
                    Check(".ap21", mode+fault, calls+"CF", false);
                foreach (string fault in new[] {"save", "release", "bad-header", "truncated",
                                                "storage-change", "storage-added", "marker-change"})
                    Check(".ap21", mode+fault, calls+"CSF", false);
            }
        }
    }
}
"""
        (self.work / "Check.cs").write_text(harness.replace("SourceType", source_type).replace("RoleType", role_type),
                                           encoding="utf-8")
        csc = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework/v4.0.30319/csc.exe"
        env = dict(os.environ, TMP=str(self.work), TEMP=str(self.work))
        for command in ([csc, "/nologo", "/noconfig", "/reference:System.dll", "/platform:x86",
                         "/out:Check.exe", "Check.cs", "Source.cs"], [self.work / "Check.exe"]):
            run = subprocess.run(command, cwd=self.work, env=env, capture_output=True,
                                 timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_newer_project_error_retries_only_the_isolated_alias(self):
        project = self.project.with_suffix(".AP24_1")
        project.write_bytes(b"metadata")
        calls = []

        def convert(command, work):
            staged = command[2]
            calls.append(staged.suffix)
            if staged.suffix == ".ap24_1":
                return json.dumps(dict(activation=1, module_verified=True, load="0xFFFA0075", root_nonnull=False))
            self.assertEqual(staged.read_bytes(), project.read_bytes())
            return self.probe(command, work)

        with patch.object(s7_cache, "_process", side_effect=convert):
            mode = s7_cache._generate(project, s7_cache._fingerprints(project), "mcgs_pro", self.output)
        self.assertEqual(mode, "alias_ap20")
        self.assertEqual(calls, [".ap24_1", ".ap20"])
        self.assertFalse(project.with_suffix(".ap20").exists())

    def test_zip_archive_stages_only_the_chosen_marker_and_its_storage(self):
        archive = self.project.with_suffix(".zap24")
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("LineA/Unit.AP24", b"metadata")
            package.writestr("LineA/System/PEData-2.plf", b"storage")
            package.writestr("LineA/../../outside.txt", b"ignore")
        before = s7_cache._fingerprints(archive)
        self.assertEqual(set(before), {archive.name})

        def convert(command, work):
            staged = command[2]
            self.assertEqual(staged.suffix, ".ap24")
            self.assertEqual(staged.read_bytes(), b"metadata")
            self.assertEqual((staged.parent / "System/PEData-2.plf").read_bytes(), b"storage")
            self.assertFalse((work / "outside.txt").exists())
            command[-1].write_bytes(s7_cache._AGLINK + b"data")
            return json.dumps(dict(activation=0, module_verified=True, load="0x00000000", root_nonnull=True, children=1, save=0, free=0))

        with patch.object(s7_cache, "_process", side_effect=convert):
            self.assertEqual(s7_cache._generate(archive, before, "mcgs_stu", self.output), "direct_ap24")
        self.assertEqual(before, s7_cache._fingerprints(archive))

    def test_session_without_pedata_and_variable_project_storage(self):
        session = self.work / "local" / "Line.ams31"
        session.parent.mkdir()
        session.write_bytes(b"session")
        self.assertEqual(s7_cache._fingerprints(session), {session.name: stu._sha(session)})
        extra = self.project.parent / "System/PEData-7.plf"
        extra.write_bytes(b"additional")
        self.assertEqual(s7_cache._fingerprints(self.project)["System/PEData-7.plf"], stu._sha(extra))
        self.assertEqual(s7_cache._local(self.work / "local/../PLC" / self.project.name), self.project.resolve())
        with self.assertRaisesRegex(ValueError, "超出"):
            s7_cache._private(self.driver, "../PLC/" + self.project.name)

    @unittest.skipUnless(os.name == "nt", "Requires the .NET Framework compiler")
    def test_standalone_probes_compile_with_role_binding_without_a_driver(self):
        csc = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework/v4.0.30319/csc.exe"
        bridge = _ROOT / "bridges/mcgs-engineering"
        for name in ("NativeTreeProbe", "NativeChannelProbe", "AgLinkProbe"):
            with self.subTest(name=name):
                result = subprocess.run([
                    csc, "/nologo", "/noconfig", "/utf8output", "/warnaserror", "/reference:System.dll",
                    "/reference:System.Core.dll", "/platform:x86", "/out:" + str(self.work / (name + ".exe")),
                    bridge / "scripts/native/s7plus_probes" / (name + ".cs"),
                    *(bridge / "assets/stu-native/src" / n for n in s7_cache._ROLE_SOURCES)
                ], cwd=self.work, capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(result.returncode, 0, result.stdout.decode("utf-8", "replace"))

    def test_old_project_rejection_never_gets_an_ap20_alias(self):
        project = self.project.with_suffix(".AP15_1")
        project.write_bytes(b"older")
        report = dict(activation=1, module_verified=True, load="0xFFFA0075", root_nonnull=False)
        with patch.object(s7_cache, "_process", return_value=json.dumps(report)) as run, self.assertRaises(ValueError):
            s7_cache._generate(project, s7_cache._fingerprints(project), "mcgs_pro", self.output)
        run.assert_called_once()
        self.assertFalse(self.output.exists())

    def test_probe_digest_reuse_and_tamper_rejection(self):
        root = self.work / "cache"
        def compile_probe():
            return s7_cache._probe(root, components=s7_cache._driver_hashes(self.driver))

        exe, digest = compile_probe()
        self.assertEqual(compile_probe(), (exe, digest))
        self.compiler.assert_called_once()
        dependency = self.driver / "dependency.dll"
        original = dependency.read_bytes()
        dependency.write_bytes(b"patched")
        self.assertNotEqual(compile_probe()[0], exe)
        dependency.write_bytes(original)
        source = self.work / "G2SymbolProbe.cs"
        source.write_bytes(s7_cache._PROBE_SOURCE.read_bytes() + b"\n")
        with patch.object(s7_cache, "_PROBE_SOURCE", source):
            self.assertNotEqual(compile_probe()[0], exe)
        self.assertEqual(self.compiler.call_count, 3)
        exe.write_bytes(b"untrusted")
        with self.assertRaisesRegex(ValueError, "探针缓存"):
            compile_probe()

    def test_unverified_companion_never_falls_back_or_publishes(self):
        for change in (dict(activation=-1), dict(activation=True), dict(module_verified=False),
                       dict(returncode=124), dict(error="load failed"),
                       dict(root_nonnull=True), dict(root_nonnull=None), dict(root_nonnull=0), dict(save=0),
                       dict(load="0x00000001"), dict(load="0x00000000", root_nonnull=True, children=0, save=0, free=0),
                       dict(load="0x00000000", root_nonnull=True, children=1, save=0, free=2)):
            report = dict(activation=1, module_verified=True, load="0xFFFA0075", root_nonnull=False)
            report.update(change)
            with self.subTest(change=change), patch.object(
                    s7_cache, "_process", return_value=json.dumps(report)) as run:
                with self.assertRaises(ValueError):
                    s7_cache._generate(self.project, self.before, "mcgs_stu", self.output)
                run.assert_called_once()
                self.assertFalse(self.output.exists())

    def test_different_alias_or_component_never_publishes(self):
        for key in ("S7PlusInput.ap21", "S7PlusInput.ap20", *s7_cache._COMPONENTS):
            def corrupt(command, work):
                receipt = self.probe(command, work)
                if command[2].suffix == ".ap20":
                    (command[2].parent / key).write_bytes(b"changed")
                return receipt
            with self.subTest(key=key), patch.object(s7_cache, "_process", side_effect=corrupt), \
                    self.assertRaisesRegex(ValueError, "隔离副本"):
                s7_cache._generate(self.project, self.before, "mcgs_stu", self.output)
            self.assertFalse(self.output.exists())

    def test_unsupported_with_output_or_missing_root_never_falls_back(self):
        for fault in ("missing-root", "cache", "tree", "alias", "claimed-output", "digest", "added-storage"):
            def reject(command, work):
                staged, cache = command[-2:]
                report = dict(activation=0, module_verified=True, load="0xFFFA0075", root_nonnull=False)
                if fault == "missing-root":
                    del report["root_nonnull"]
                elif fault == "cache":
                    cache.write_bytes(s7_cache._AGLINK + b"stale")
                elif fault == "tree":
                    Path(str(cache) + ".tree").write_bytes(b"stale")
                elif fault == "alias":
                    staged.with_suffix(".ap20").write_bytes(b"stale")
                elif fault == "claimed-output":
                    report["output_exists"] = True
                elif fault == "digest":
                    report["tree_sha256"] = "0"*64
                elif fault == "added-storage":
                    (staged.parent / "System/PEData-4.idx").write_bytes(b"extra")
                return json.dumps(report)
            with self.subTest(fault=fault), patch.object(s7_cache, "_process", side_effect=reject) as probe:
                with self.assertRaises(ValueError):
                    s7_cache._generate(self.project, self.before, "mcgs_stu", self.output)
                probe.assert_called_once()
                self.assertFalse(self.output.exists())

    def test_failed_prefetch_neither_publishes_nor_teaches_an_alias(self):
        calls = []

        def request(exe, digest, vendor, *, staged, output):
            calls.append(staged.suffix)
            if staged.suffix == ".ap21":
                return dict(load="0xFFFA0075", root_nonnull=False)
            output.write_bytes(s7_cache._AGLINK + b"sample")
            Path(str(output) + ".tree").write_bytes(b"tree")
            return dict(load="0x00000000", root_nonnull=True, children=2, save=0, free=0,
                        cache_sha256=stu._sha(output), tree_sha256="0"*64)

        with patch.object(s7_cache, "_G2_WORKER", SimpleNamespace(request=request)):
            for _ in range(2):
                job = {}
                with self.assertRaisesRegex(ValueError, "原生树"):
                    s7_cache._generate(self.project, self.before, "mcgs_stu", self.output, job=job)
                self.assertEqual(job, {})
                self.assertFalse(self.output.exists())
        self.assertEqual(calls, [".ap21", ".ap20"] * 2)

    def test_alias_preference_covers_storage_membership_and_same_length_replacements(self):
        extra = self.project.parent / "System/PEData-2.idx"
        with patch.object(s7_cache, "_process", side_effect=self.probe):
            for i, content in enumerate((None, b"123", b"123", b"456", b"456")):
                if content is not None:
                    extra.write_bytes(content)
                self.calls.clear()
                s7_cache._generate(self.project, s7_cache._fingerprints(self.project), "mcgs_stu",
                                   self.work / f"item-{i}.aglink")
                self.assertEqual(self.calls, (["S7PlusInput.ap21"] if i in (0, 1, 3) else []) + ["S7PlusInput.ap20"])

    def test_zap_repacked_same_marker_different_package_resets_alias_preference(self):
        archive = self.project.with_suffix(".zap21")
        with patch.object(s7_cache, "_process", side_effect=self.probe):
            for i in range(2):
                with zipfile.ZipFile(archive, "w") as package:
                    package.writestr("Line/Unit.ap21", b"metadata")
                    package.writestr("Line/System/PEData.plf", b"same")
                    package.comment = bytes([i])
                self.calls.clear()
                s7_cache._generate(archive, s7_cache._fingerprints(archive), "mcgs_pro", self.work / f"{i}.aglink")
                self.assertEqual(self.calls, ["S7PlusInput.ap21", "S7PlusInput.ap20"])

    def test_traceback_from_aglink_is_translated_before_display(self):
        from engine.core.errors import user_message
        trace = ('Traceback (most recent call last):\n  File "private/s7plus_aglink.py", line 147\n'
                 'RuntimeError: AGLink helper timed out; the runtime can wait on an Activation dialog.')
        result = user_message(RuntimeError(trace))
        self.assertIn("超时", result)
        self.assertIn("AGLink", result)
        self.assertNotRegex(result, r"[\r\n]|private|\.py|Traceback|RuntimeError")

    def test_preserve_explicit_detached_evidence(self):
        config = BindingConfig(hmi_device="设备0", hmi_mode="offline_mcs", hmi_options={
            "tia_tags_manifest": "provided.json", "cache_receipt": "receipt.json"})
        self.assertIs(s7_cache.prepare_s7(config, None, None), config)
        with self.assertRaisesRegex(ValueError, "不完整"):
            s7_cache.prepare_s7(replace(config, hmi_options={"aglink_cache": "unbound.aglink"}), None, None)



class NativeCpuKeyTests(unittest.TestCase):
    """Exercise serialized G2 tree TLVs and the actual manifest-to-path join."""
    def setUp(self):
        scripts = _ROOT / "bridges/mcgs-engineering/scripts"
        self.enterContext(patch.object(sys, "path", [str(scripts), str(scripts / "native"), *sys.path]))
        import test_offline_s7plus_sync as fixture
        self.f = fixture
        self.codec = fixture.codec

    def payload(self, *owners):
        f = self.f
        tree = f.make_tree()
        root = tree.by_name()[tree.root]
        root.members = tuple(f.member(alias, cpu) for cpu, alias in owners)
        tree.types = (root, *(f.structure(cpu, f.member("Tags", "tag-group")) for cpu, _ in owners),
                      *tree.types[2:])
        return f.tlv([(88, b"preserved"), (3, tree.encode())]).encode()

    def mapping(self, payload, **plc):
        tag = dict(self.f.tag("plc_tag_table", ["急停"], table="表一"), plc_tag="急停")
        manifest = dict(schema="mcgs-plc-tags/v1", driver_family="siemens-s7plus", plc=plc, tags=[tag])
        return json.loads(s7_cache._decode_mapping(s7_cache._encoded(manifest), payload, None))

    def test_real_tree_bidirectional_short_and_qualified_keys_and_station_selector(self):
        for real, selector in (("Line-A/CPU_1", "cpu_1"), ("CPU_1", "Line-A/CPU_1")):
            with self.subTest(real=real):
                payload = self.payload((real, "PLC"))
                tree = s7_cache._decode_tree(self.codec, payload, selector)
                self.assertEqual(self.codec.select_root(tree, selector).type_name, real)
                self.assertEqual(self.mapping(payload, name=selector), {"急停": self.f.INPUT})
                selection = self.codec.S7PlusSelection(b"", tree, ())
                manifest = dict(plc=dict(name="CPU_1", device_name="Line-A", plc_name="CPU_1"))
                self.assertEqual(self.codec.selection_cpu(selection, manifest, "line-a"), real)
                with self.assertRaises(ValueError):
                    self.codec.selection_cpu(selection, manifest, "Line-B/CPU_1")

    def test_detached_native_selection_translates_station_before_decoding_and_querying_root(self):
        import s7plus_native_source as source
        f = self.f
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        vendor = root / "driver"
        vendor.mkdir()
        for name in ("S7Plus.Tag.9.ui", "AGLink40.dll"):
            (vendor / name).write_bytes(b"synthetic")
        cache = root / "input.aglink"
        cache.write_bytes(f.selection().cache)
        manifest = dict(plc=dict(name=f.DEVICE, device_name="Line-A", plc_name=f.DEVICE))
        payload = self.payload((f.DEVICE, "PLC"))

        def simulate(args, cwd, log, timeout, *, metadata=False):
            if Path(args[0]).name == "NativeTreeProbe.exe":
                Path(args[3]).write_bytes(payload)
            elif metadata:
                paths = Path(args[2][1:]).read_text("utf-8").splitlines()
                self.assertEqual(set(paths), {f.INPUT, f.SPECIAL})
                lines = [f"selected_channel_count={len(paths)}"]
                for i, tag in enumerate(paths):
                    lines.extend((f"meta\t{tag}\t00\t0\t0\tnote\t{tag}\t{tag}\t{tag}\tBool",
                                  f"record\t{i}\t{tag}\t{tag}\tX{i}\tnote\t0\t-1\t-1\t1\t2\t1"))
                log.write_text("\n".join(lines), "utf-8")

        with patch.object(source, "_execute", side_effect=simulate), patch.dict(os.environ, SystemRoot=str(root)):
            selected = source.prepare_selection(wd_raw=f.fixture()[0], work_dir=root, driver_dir=vendor,
                                                aglink_cache=cache, tia_plc="line-a", manifest=manifest)
        self.assertEqual(selected.provenance["native_plc"], f.DEVICE)
        self.assertEqual(selected.provenance["native_plc_alias"], "PLC")
        self.assertEqual({row.path for row in selected.channels}, {f.INPUT, f.SPECIAL})

    def test_subprocess_mapping_retains_station_with_duplicate_short_names(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cache = base / "cache.aglink"
        cache.write_bytes(self.f.selection().cache)
        rules = s7_cache._skill()[1]
        plc = dict(name="CPU_1", device_name="Line-B", plc_name="CPU_1")
        tag = dict(container_kind="plc_tag_table", gvl="表一", symbol_parts=["急停"],
                   source="table.xml", plc_tag="急停", iec_type="BOOL")
        manifest = rules.normalize_manifest(dict(
            schema=rules.SCHEMA, driver_family=rules.DRIVER, source="fixture", project=dict(path="demo.ap21"),
            plc=plc, tags=[tag], provenance=dict(aglink_cache_sha256=stu._sha(cache))))
        original = rules.canonical_payload(manifest)
        tree = self.payload(("Line-A/CPU_1", "PLC"), ("Line-B/CPU_1", "Peer"))

        def worker(work, request):
            rules.load_manifest(work / "source.json", tia_plc="Line-B/CPU_1")
            with patch.object(Path, "cwd", return_value=work):
                return stu._offline_worker(request)

        with patch.object(s7_cache, "interpreters", None), patch.object(stu, "_worker", side_effect=worker), \
                patch.object(s7_cache, "_vendor", return_value=base), \
                patch.object(s7_cache, "_tree_payload", return_value=(cache.read_bytes(), tree)):
            self.assertEqual(s7_cache._online_paths("mcgs_stu", manifest, cache), {"急停": "Peer.Tags.表一.急停"})
        self.assertEqual(rules.canonical_payload(manifest), original)

    def test_pre_cpu_key_mapping_cannot_be_reused_even_with_valid_digests(self):
        from hashlib import sha256
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cache = base / "cache.aglink"
        cache.write_bytes(self.f.selection().cache)
        digest = sha256(cache.read_bytes()).hexdigest()
        manifest = dict(manifest_sha256="a"*64, provenance=dict(aglink_cache_sha256=digest),
                        plc=dict(name="A"), tags=[dict(plc_tag="X")])
        old = dict(manifest_sha256=manifest["manifest_sha256"], aglink_cache_sha256=digest, hmi_platform="mcgs_stu")
        folder = base / sha256(s7_cache._encoded(old)).hexdigest()
        folder.mkdir()
        old["paths"] = {"X": "A.Tags.Table.X"}
        old["sha256"] = sha256(s7_cache._encoded(old)).hexdigest()
        (folder / "native_paths.json").write_bytes(s7_cache._encoded(old))
        with self.assertRaisesRegex(ValueError, "重新扫描"):
            s7_cache._cached_paths("mcgs_stu", manifest, cache, reuse_only=True)

    def test_real_tree_rejects_alias_as_cpu_and_never_guesses_between_stations(self):
        single = self.payload(("B", "A"))
        with self.assertRaises(ValueError):
            self.mapping(single, name="A")
        with self.assertRaises(ValueError):
            s7_cache._decode_tree(self.codec, single, "A")
        self.assertEqual(self.mapping(single, name="B"), {"急停": "A.Tags.表一.急停"})
        multi = self.payload(("Line-A/CPU_1", "PLC"), ("Line-B/CPU_1", "Peer"))
        for request in ("CPU_1", "Peer", "Line-C/CPU_1"):
            with self.subTest(request=request), self.assertRaises(ValueError):
                self.mapping(multi, name=request)
        self.assertEqual(self.mapping(multi, name="CPU_1", device_name="Line-B", plc_name="CPU_1"),
                         {"急停": "Peer.Tags.表一.急停"})
        with self.assertRaises(ValueError):
            self.mapping(self.payload(("CPU_1", "PLC"), ("Line-B/CPU_1", "Peer")), name="CPU_1")


class AgLinkReceiptTests(unittest.TestCase):
    """Exercise the producer, detached reader and manifest gate without running a vendor binary."""
    cache = s7_cache._AGLINK + b"12345678"
    ok = ("load=0x00000000 root_nonnull=True name=OK\r\nchild_count=0x00000000 count=2\r\n"
          "save=0x00000000 output_exists=True output_bytes=16\r\nfree=0x00000000\r\n")
    unsupported = "load=0xFFFA0075 root_nonnull=False name=UNSUPPORTED_EXTENSION"

    def setUp(self):
        scripts = _ROOT / "bridges/mcgs-engineering/scripts"
        self.enterContext(patch.object(sys, "path", [str(scripts), str(scripts / "native"), *sys.path]))
        self.enterContext(patch.object(sys, "dont_write_bytecode", True))
        import native_tool
        import s7plus_aglink
        import s7plus_native_source
        self.native, self.ag, self.read = native_tool, s7plus_aglink, s7plus_native_source._read_receipt
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.work / "input" / "Unit.ap24"
        (self.project.parent / "System").mkdir(parents=True)
        self.project.write_bytes(b"metadata")
        (self.project.parent / "System/PEData.idx").write_bytes(b"idx")
        self.vendor = self.work / "driver"
        self.vendor.mkdir()
        (self.vendor / "AGLink40.dll").write_bytes(b"inert")
        self.enterContext(patch.dict(os.environ, WINDIR=str(self.work)))

    def generate(self, project=None, *, alias=False, code=0, log=None, data=cache, stderr=""):
        self.calls = []
        self.run_dir = Path(tempfile.mkdtemp(dir=self.work))

        def simulate(args, cwd, timeout):
            if args[1] != "project":
                return subprocess.CompletedProcess(args, 0, "", "")
            marker, target = map(Path, args[3:5])
            self.assertTrue(marker.is_relative_to(self.run_dir))
            self.calls.append(marker.suffix)
            header = f"mode=project input={marker} options=0\r\n"
            if alias and len(self.calls) == 1:
                return subprocess.CompletedProcess(args, 3, header + self.unsupported, "")
            if data is not None:
                target.write_bytes(data)
            return subprocess.CompletedProcess(args, code, header + (self.ok if log is None else log), stderr)

        with patch.object(self.ag, "run_command", side_effect=simulate):
            result = self.ag.create_cache(project or self.project, self.vendor, self.run_dir, 10)
        receipt = Path(result["workspace"]) / "receipt.json"
        self.assertEqual(json.loads(receipt.read_bytes()), result)
        return receipt, result

    def test_success_and_reuse_validate_the_selected_branch_and_direct_rejection(self):
        for alias in (False, True):
            path, good = self.generate(alias=alias)
            mode = "alias_ap20" if alias else "direct_ap24"
            self.assertEqual(self.calls, [".ap24", ".ap20"] if alias else [".ap24"])
            cache, evidence = self.read(path, self.project, None)
            self.assertEqual(cache.read_bytes(), self.cache)
            self.assertEqual(evidence["cache_mode"], mode)
            self.assertTrue(evidence["cache_snapshot_matched"])
            self.assertFalse(self.read(path, None, cache)[1]["cache_snapshot_matched"])
            faults = [("returncode", 4), ("returncode", 124), ("returncode", False),
                      ("output_exists", False), ("stdout", ""), ("stderr", "exception")]
            for before, after in (
                ("load=0x00000000", "load=0x00000001"), ("root_nonnull=True", "root_nonnull=False"),
                ("count=2", "count=0"), ("child_count=0x00000000", "child_count=0x00000001"),
                ("save=0x00000000", "save=0x00000001"), ("output_exists=True", "output_exists=False"),
                ("output_bytes=16", "output_bytes=17"), ("free=0x00000000", "free=0x00000001"),
                ("free=0x00000000", ""), ("S7PlusInput", "Unrelated"), ("count=2", "count=4294967296"),
            ):
                faults.append(("stdout", good[mode]["stdout"].replace(before, after)))
            for key, value in faults:
                with self.subTest(mode=mode, key=key, value=value):
                    broken = {**good, mode: {**good[mode], key: value}}
                    path.write_text(json.dumps(broken))
                    for source in (self.project, None):
                        with self.assertRaises(ValueError):
                            self.read(path, source, None)
            changes = [dict(success=False), dict(success=1), dict(error="failed"),
                       dict(cache=dict(good["cache"], mode="unknown")),
                       dict(cache=dict(good["cache"], exists=False)), {mode: None}]
            if alias:
                for change in (dict(returncode=124), dict(stdout=self.unsupported.replace("False", "True")),
                               dict(output_exists=True), dict(stdout=self.unsupported + "\n" + self.unsupported)):
                    changes.append(dict(direct_ap24=dict(good["direct_ap24"], **change)))
            for change in changes:
                path.write_text(json.dumps(dict(good, **change)))
                with self.subTest(change=change), self.assertRaises(ValueError):
                    self.read(path, self.project, None)
            path.write_text(json.dumps(good))
            cache.write_bytes(self.cache[:-1] + b"x")
            with self.assertRaisesRegex(ValueError, "cache bytes differ"):
                self.read(path, self.project, None)

    def test_receipt_pins_exact_storage_set_and_explicit_cache(self):
        proof, receipt = self.generate(alias=True)
        manifest = dict(provenance=dict(tia_snapshot_files_sha256=s7_cache._fingerprints(self.project),
                                        aglink_cache_sha256=receipt["cache"]["sha256"]))
        self.assertEqual(self.native.check_s7plus_manifest_source(manifest, proof, None, None),
                         "manifest_snapshot_and_receipt")
        wrong = self.work / "other.aglink"
        wrong.write_bytes(self.cache[:-1] + b"x")
        with self.assertRaisesRegex(ValueError, "explicit AGLINK"):
            self.read(proof, self.project, wrong)
        extra = self.project.parent / "System/PEData-2.plf"
        extra.write_bytes(b"added")
        with self.assertRaisesRegex(ValueError, "different TIA component"):
            self.read(proof, self.project, None)
        extra.unlink()
        (self.project.parent / "System/PEData.idx").unlink()
        with self.assertRaisesRegex(ValueError, "different TIA component"):
            self.read(proof, self.project, None)
        proof.write_text('{"success":false,' + json.dumps(receipt)[1:])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.read(proof, None, None)

    def test_post_save_failures_and_invalid_output_are_diagnostic_only(self):
        for alias in (False, True):
            for failure in (dict(code=4), dict(code=124), dict(log=self.ok.replace("True", "False", 1)),
                            dict(log=self.ok.replace("count=2", "count=0")),
                            dict(log=self.ok.replace("free=0x00000000", "free=0x00000001")),
                            dict(log=self.ok + "free=0x00000000"), dict(log=self.ok.split("save=")[0]),
                            dict(data=None), dict(data=b"0"*16), dict(data=s7_cache._AGLINK)):
                with self.subTest(alias=alias, failure=failure):
                    with self.assertRaises(RuntimeError):
                        self.generate(alias=alias, **failure)
                    self.assertFalse(list(self.run_dir.rglob("receipt.json")))
                    self.assertFalse(list(self.run_dir.rglob("*.aglink")))
                    diagnostic, = self.run_dir.rglob("failure.json")
                    self.assertIs(json.loads(diagnostic.read_bytes())["success"], False)
                    renamed = diagnostic.rename(diagnostic.with_name("receipt.json"))
                    with self.assertRaises(ValueError):
                        self.read(renamed, self.project, None)
                    with self.assertRaises(ValueError):
                        self.native.check_s7plus_manifest_source({}, renamed, None, None)

    def test_only_exact_unsupported_exit_null_root_no_output_may_retry(self):
        for code, log, data, stderr in (
            (124, self.unsupported, None, ""), (4, self.unsupported, None, ""),
            (3, self.unsupported.replace("False", "True"), None, ""),
            (3, self.unsupported, self.cache, ""), (3, "load=0xFFFA0075", None, ""),
            (3, "input=C:/0xFFFA0075/a.ap24", None, ""), (3, "", None, self.unsupported),
            (3, self.unsupported + "\n" + self.ok, None, ""),
        ):
            with self.subTest(code=code, log=log, output=bool(data)):
                with self.assertRaises(RuntimeError):
                    self.generate(code=code, log=log, data=data, stderr=stderr)
                self.assertEqual(self.calls, [".ap24"])
        for ext in (".ap20", ".als15_1", ".ams19"):
            source = self.project.with_suffix(ext)
            source.write_bytes(b"old")
            with self.assertRaises(RuntimeError):
                self.generate(source, code=3, log=self.unsupported, data=None)
            self.assertEqual(self.calls, [ext])
        for ext in (".ap21", ".als21_1", ".ams24"):
            source = self.project.with_suffix(ext)
            source.write_bytes(b"new")
            proof, _ = self.generate(source, alias=True)
            self.assertEqual(self.calls, [ext, ".ap20"])
            self.assertTrue(self.read(proof, source, None)[1]["cache_snapshot_matched"])

    def test_ap_manifest_accepts_verified_zap_only_with_exact_inner_project_and_storage(self):
        check = self.native.check_s7plus_manifest_source
        matches = self.native.s7plus_snapshot_matches
        for alias in (False, True):
            archive = self.work / "backup.zap24"
            content = {"Unit.ap24": b"metadata"}
            if alias:
                content.update({"System/PEData.plf": b"db", "System/PEData.idx": b"idx"})
            with zipfile.ZipFile(archive, "w") as package:
                for key, body in content.items():
                    package.writestr("Project/" + key, body)
            inner = {key: s7_cache.sha256(body).hexdigest() for key, body in content.items()}
            manifest = dict(provenance=dict(snapshot_files_sha256=inner))
            proof, receipt = self.generate(archive, alias=alias)
            staged = receipt["staged_project_pre_post_sha256"]
            self.assertTrue(matches(manifest, self.ag.expected_staging(inner, alias)))
            self.assertTrue(matches(manifest, staged))
            self.assertEqual(check(manifest, proof, archive, None), "manifest_snapshot_and_receipt")
            self.assertEqual(check(manifest, proof, None, None), "manifest_snapshot_and_receipt")
            self.assertEqual(check(manifest, None, archive, None), "manifest_snapshot_and_project")
            self.assertFalse(matches(manifest, staged, source_sha256="0"*64))
            for extra in ("second.zap24", "../other.zap24", "bad.zap", "System/PEData-2.idx", "other.ap24"):
                with self.subTest(alias=alias, extra=extra):
                    self.assertFalse(matches(manifest, {**staged, extra: "0"*64}))
            for key in staged:
                with self.subTest(alias=alias, changed=key):
                    wrong = {**staged, key: "0"*64}
                    self.assertFalse(matches(manifest, wrong, source_sha256=stu._sha(archive)))
                    proof.write_text(json.dumps(dict(receipt, staged_project_pre_post_sha256=wrong)))
                    with self.assertRaises(ValueError):
                        check(manifest, proof, None, None)
            proof.write_text(json.dumps(receipt))
            if alias:
                for key in ("System/PEData.plf", "System/PEData.idx"):
                    self.assertFalse(matches(manifest, {k: v for k, v in staged.items() if k != key}))
            with zipfile.ZipFile(archive, "a") as package:
                package.comment = b"different outer bytes"
            with self.assertRaisesRegex(ValueError, "archive SHA"):
                check(manifest, proof, archive, None)

    def test_zap_original_and_extracted_content_are_independent_requirements(self):
        rules = s7_cache._skill()[1]
        for storage in (False, True):
            archive = self.project.with_suffix(".zap24")
            with zipfile.ZipFile(archive, "w") as package:
                package.writestr("Root/Unit.AP24", b"metadata")
                if storage:
                    package.writestr("Root/System/PEData-2.plf", b"storage")
                    package.writestr("Root/System/PEData.idx", b"idx")
                package.writestr("Other/System/PEData.idx", b"unrelated")
            proof, receipt = self.generate(archive, alias=storage)
            cache, evidence = self.read(proof, archive, None)
            current = rules.normalize_manifest(dict(schema=rules.SCHEMA, driver_family=rules.DRIVER,
                source="synthetic", project=dict(path=str(archive)), plc=dict(name="CPU"), tags=[]))
            manifest = s7_cache._attest(current, s7_cache._fingerprints(archive), cache, evidence["cache_mode"],
                                        {"AGLink40.dll": "0"*64})
            manifest_path = self.work / f"manifest-{storage}.json"
            rules.write_manifest(manifest_path, manifest)
            manifest = rules.load_manifest(manifest_path, tia_plc="CPU")
            self.assertEqual(manifest["provenance"]["zap_project_files_sha256"], receipt["project_files_sha256"])
            check = self.native.check_s7plus_manifest_source
            self.assertEqual(check(manifest, proof, None, None), "manifest_snapshot_and_receipt")
            self.assertEqual(check(manifest, proof, archive, cache), "manifest_snapshot_and_receipt")
            staged = evidence["staged_project_pre_post_sha256"]
            self.assertTrue(self.native.s7plus_snapshot_matches(manifest, staged))
            for key in staged:
                with self.subTest(storage=storage, component=key):
                    altered = {**staged, key: "0"*64}
                    self.assertFalse(self.native.s7plus_snapshot_matches(manifest, altered))
                    proof.write_text(json.dumps(dict(receipt, staged_project_pre_post_sha256=altered)))
                    with self.assertRaises(ValueError):
                        self.read(proof, archive, None)
            # Even internally consistent replacement hashes must fail against the independent layer.
            changed = json.loads(json.dumps(receipt))
            key = "System/PEData.idx" if storage else "System/PEData-3.plf"
            for group in ("staged_project_pre_post_sha256", "project_files_sha256"):
                changed[group][key] = "0"*64
            proof.write_text(json.dumps(changed))
            with self.assertRaises(ValueError):
                self.read(proof, archive, None)
            with self.assertRaises(ValueError):
                check(manifest, proof, None, None)
            proof.write_text(json.dumps(receipt))
            wrong = dict(manifest, provenance=dict(manifest["provenance"], aglink_cache_sha256="0"*64))
            with self.assertRaises(ValueError):
                check(wrong, proof, None, None)
            with zipfile.ZipFile(archive, "a") as package:
                package.comment = b"repacked"
            self.assertEqual(self.ag.project_files(archive), receipt["project_files_sha256"])
            with self.assertRaisesRegex(ValueError, "archive SHA"):
                self.read(proof, archive, None)
            changed = dict(receipt, source_sha256=stu._sha(archive),
                           staged_project_pre_post_sha256={**staged, archive.name: stu._sha(archive)})
            proof.write_text(json.dumps(changed))
            with self.assertRaises(ValueError):
                check(manifest, proof, None, None)


_LIVE_PROJECTS = (sample("TIA_SMALL_PROJECT"), _PROJECT)


@unittest.skipUnless(native_enabled() and os.name == "nt" and all(p.is_file() for p in _LIVE_PROJECTS),
                     "需要 G2 原厂驱动和两份博图测试快照")
class G2NativeAcceptance(unittest.TestCase):
    def test_both_saved_snapshots_generate_real_symbols_without_an_editor(self):
        # Keep the skill's codec imports in a private interpreter, just like the IPC worker.
        decode = """
import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
sys.path.insert(0,sys.argv[2])
import native_tool
from engine.adapters.hmi import s7_cache as s
cache, root = Path(sys.argv[3]), Path(sys.argv[4])
_,tree = s.native_tree(cache, s._sha(cache), s._vendor('mcgs_stu'), cache.parent/'tree', None, probe_root=root)
paths = ['.'.join(parts) for parts,leaf,_ in tree.iter_members() if leaf is not None]
print(json.dumps(dict(count=len(paths), sample=paths[:2])))
"""
        with tempfile.TemporaryDirectory(prefix="g2-readonly-") as tmp:
            root = Path(tmp)
            probes = root / "probes"
            compiled = None
            for index, original in enumerate(_LIVE_PROJECTS):
                with self.subTest(project=original.name):
                    before = s7_cache._fingerprints(original)
                    self.addCleanup(lambda p=original, b=before: self.assertEqual(s7_cache._fingerprints(p), b))
                    work = root / str(index)
                    project = work / "PLC" / original.name
                    (project.parent / "System").mkdir(parents=True)
                    for key in before:
                        shutil.copyfile(original.parent / key, project.parent / key)
                    output = work / "symbols.aglink"
                    start = time.perf_counter()
                    mode = s7_cache._generate(project, before, "mcgs_stu", output, probe_root=probes)
                    duration = time.perf_counter() - start
                    self.assertIn(mode, ("direct_" + original.suffix[1:].casefold(), "alias_ap20"))
                    self.assertEqual(output.read_bytes()[:8], b"AGLINK\0\0")
                    self.assertFalse(project.with_suffix(".ap20").exists())
                    self.assertEqual(s7_cache._fingerprints(project), before)
                    result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", decode,
                                             str(_ROOT), str(stu._skill_root() / "scripts"), str(output), str(probes)],
                                            cwd=work, timeout=35, encoding="utf-8", capture_output=True,
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    tree = json.loads(result.stdout)
                    self.assertGreater(tree["count"], 0)
                    self.assertTrue(tree["sample"] and all(name.strip() for name in tree["sample"]))
                    evidence = {p.name: (p.stat().st_mtime_ns, stu._sha(p)) for p in probes.glob("*/*.exe")}
                    self.assertEqual(set(evidence), {"G2SymbolProbe.exe", "NativeTreeProbe.exe"})
                    if compiled:
                        self.assertEqual(evidence, compiled)
                    compiled = evidence
                    print(f"G2 sample-{index} {mode} {duration:.3f}s {output.stat().st_size} bytes "
                          f"{tree['count']} leaves", flush=True)


class CrossScanRenameTests(unittest.TestCase):
    def setUp(self):
        # The new symbol exists only in the second snapshot. The retained
        # channel must still bind to exactly the same leaf in that snapshot.
        self.old = "PLC.Blocks.DB.Old"
        self.new = "PLC.Blocks.DB.New"
        self.other = "PLC.Blocks.DB.Other"
        self.types = {self.other: "BOOL", self.new: "BOOL"}
        self.facts = [(SimpleNamespace(path=path, kind=1, is_array_element=False), "Blocks", 2)
                      for path in self.types]
        native = SimpleNamespace(selection_cpu=lambda selection, manifest: "CPU-A",
                                 select_root=lambda tree, cpu: SimpleNamespace(name="PLC", type_name=cpu),
                                 selected_catalog=lambda selection, *_: (selection, (self.types, set())),
                                 _select_channels=lambda *args: (self.facts,))
        channel = SimpleNamespace(obj_kind=1, rw_dir=2, is_array_elem=0)
        self.pre = SimpleNamespace(s7=native, prefix=b"\x01\x00", device=SimpleNamespace(encode=lambda: b""),
                                   selected_root="PLC", root_owners={"PLC": "CPU-A"}, foreign_paths=set(),
                                   verify_other_roots=lambda tree: None,
                                   by_path={self.old: channel, self.other: channel},
                                   leaves={path: ((), "BOOL") for path in (self.old, self.other)})
        tree = SimpleNamespace(iter_members=lambda: ((path.split("."), t, "") for path, t in self.types.items()))
        selected = SimpleNamespace(tree=tree, cache=b"native")
        self.enterContext(patch.object(batch, "_selection",
                                       return_value=(b"", selected, {"DB.New": self.new}, "same_snapshot")))

    def resolve(self):
        operations = [dict(channel=SimpleNamespace(hmi_channel_path=self.old),
                           target=SimpleNamespace(symbolic_path="DB.New"))]
        return batch.rename_symbols(self.pre, dict(options={"aglink_cache": "cached"}, manifest={}, policy="tia"),
                                    operations, None)

    def test_rename_uses_verified_new_tree_preserving_another_channel(self):
        self.assertNotIn(self.new, self.pre.leaves)
        self.assertEqual(self.resolve()["destinations"], {self.old: self.new})
        self.assertNotIn(self.new, self.pre.leaves)

    def test_mixed_rename_rejects_same_alias_different_cpu(self):
        self.pre.root_owners["PLC"] = "CPU-B"
        with self.assertRaisesRegex(ValueError, "CPU"):
            self.resolve()

    def test_rename_rejects_unselected_type_permission_or_array_drift(self):
        self.types[self.other] = "DINT"
        with self.assertRaisesRegex(ValueError, "类型"):
            self.resolve()
        self.types[self.other] = "BOOL"
        fact, group, rw = self.facts[0]
        self.facts[0] = fact, group, 0
        with self.assertRaisesRegex(ValueError, "权限"):
            self.resolve()
        self.facts[0] = fact, group, rw
        fact.is_array_element = True
        with self.assertRaisesRegex(ValueError, "数组"):
            self.resolve()

    def test_missing_retained_channel_is_not_silently_discarded(self):
        del self.types[self.other]
        with self.assertRaisesRegex(ValueError, "已有通道"):
            self.resolve()


@unittest.skipUnless(_AVAILABLE, "Requires the saved V21 export and blank local G2 acceptance project")
class EmptyStuAcceptance(unittest.TestCase):
    def test_reject_cache_tamper_and_different_export(self):
        with tempfile.TemporaryDirectory(prefix="s7-lab-") as folder, \
                patch.object(s7_cache, "_generate", wraps=s7_cache._generate) as generate:
            work = Path(folder)
            binding, raw = isolated_sample(work)
            with self.assertRaisesRegex(ValueError, "重新扫描"):
                s7_cache.prepare_s7(binding, raw, work / "cache", reuse_only=True)
            generate.assert_not_called()
            config = s7_cache.prepare_s7(binding, raw, work / "cache")
            cache = Path(config.hmi_options["aglink_cache"])
            cache.write_bytes(s7_cache._AGLINK + b"different snapshot")
            with self.assertRaisesRegex(ValueError, "指纹"):
                s7_cache.prepare_s7(binding, raw, work / "cache")
            other = Path(binding.plc_project_path).with_name("别的工程.ap21")
            shutil.copyfile(binding.plc_project_path, other)
            with self.assertRaisesRegex(ValueError, "绑定工程"):
                s7_cache.prepare_s7(replace(binding, plc_project_path=str(other)), raw, work / "cache")
            generate.assert_called_once()

    def test_first_import_and_rollback(self):
        before = _hashes()
        self.addCleanup(lambda: self.assertEqual(_hashes(), before))
        with tempfile.TemporaryDirectory(prefix="s7-lab-") as folder:
            work = Path(folder)
            binding, raw = isolated_sample(work)
            project = Path(binding.hmi_project_path)
            parent = work / "state/cache"
            with patch.object(s7_cache, "_generate", wraps=s7_cache._generate) as generate:
                prepared = s7_cache.prepare_s7(binding, raw, parent)
                self.assertEqual(s7_cache.prepare_s7(binding, raw, parent, reuse_only=True), prepared)
                generate.assert_called_once()
            self.assertEqual(binding.hmi_options, {})
            self.assertTrue(Path(prepared.hmi_options["tia_tags_manifest"]).is_relative_to(parent))
            engine = McgsStuCleanupBridge(work_root=work / "private")
            capture = json.loads((raw / "collector_receipt.json").read_bytes())
            tags, *_ = SimaticML().read(raw, capture, {})
            inventory = engine.read_offline(prepared, plc_tags=tags)
            self.assertEqual((inventory.channels, len(inventory.variables)), ([], 4))
            self.assertTrue(all(v.is_system for v in inventory.variables))
            self.assertTrue(inventory.receipt["empty_symbol_store"])
            plan = build_plan([], tags, inventory.channels, binding_id=binding.binding_id, binding=prepared,
                              s7plus_direction_policy=prepared.s7plus_direction_policy)
            selected = [item for item in plan.items if item.symbolic_path in {"Clock_Byte", "I8_7", "Q13_7", "DiagStatusUpdate"}]
            self.assertEqual(len(selected), 4)
            prefix = "设备0_PLC_Tags_默认变量表_"
            self.assertTrue(all(i.hmi_var_name == prefix + i.symbolic_path for i in selected))
            args = dict(raw_root=raw, expected_sha256=before[str(_SAMPLE)], run_id=plan.run_id)
            dry = stu.execute_real(prepared, selected, dry_run=True, **args)
            self.assertFalse(dry.receipt["committed"])
            self.assertEqual(dry.accepted_ids, {i.item_id for i in selected})
            self.assertEqual(stu._sha(project), before[str(_SAMPLE)])
            backup = create_backup(project, work / "backups")
            commit = stu.execute_real(prepared, selected, dry_run=False, backup=backup, **args)
            info = commit.receipt
            self.assertEqual(commit.accepted_ids, dry.accepted_ids)
            self.assertFalse(info["simulated"] or info["native_compile_verified"])
            self.assertTrue(all(info[k] is True for k in ("initialized_symbol_store", "independent_readback",
                                                         "committed", "zero_dangling_channels")))
            self.assertEqual((info["table_count"], info["channel_count"], info["variable_count"],
                              info["dangling_channel_count"]), (12, 4, 8, 0))
            self.assertEqual(info["project_sha256"], stu._sha(project))
            reread = engine.read_offline(prepared, plc_tags=tags, reference_names=[i.hmi_var_name for i in selected])
            self.assertEqual(len(reread.channels), 4)
            self.assertEqual({c.hmi_var_name for c in reread.channels}, {i.hmi_var_name for i in selected})
            self.assertEqual(len((prefix + "DiagStatusUpdate").encode("utf-16le")), 70)
            self.assertTrue(all(c.hmi_channel_path.startswith("PLC.") for c in reread.channels))
            self.assertEqual({c.hmi_var_id for c in reread.channels}, {4, 5, 6, 7})
            self.assertEqual({c.symbolic_path for c in reread.channels}, {i.symbolic_path for i in selected})
            self.assertEqual({c.symbolic_path: c.comment for c in reread.channels},
                             {i.symbolic_path: i.new_tag.comment for i in selected})
            self.assertEqual(build_plan(commit.upserts, [i.new_tag for i in selected], reread.channels,
                                        s7plus_direction_policy="tia").items, [])
            self.assertTrue(all(r["scan_complete"] and not r["external_references"]
                                for r in reread.reference_map.values()))
            variables = {v.var_name: v for v in reread.variables}
            old = {t.symbolic_path: t for t in commit.upserts}
            target = next(t for t in tags if t.symbolic_path == "Q13_6")
            rename = DiffItem(action=DiffAction.RENAME_CANDIDATE, canonical_key=target.canonical_key,
                              symbolic_path=target.symbolic_path, old_tag=old["Q13_7"], new_tag=target,
                              hmi_var_name=prefix + "Q13_7", requires_reference_check=True)
            delete = DiffItem(action=DiffAction.DELETE, canonical_key=old["I8_7"].canonical_key,
                              symbolic_path="I8_7", old_tag=old["I8_7"], hmi_var_name=prefix + "I8_7",
                              requires_reference_check=True, cleanup_mode=DELETE)
            before_edit = create_backup(project, work / "backups")
            edited = engine.execute_mixed(prepared, [rename, delete], inventory=reread, raw_root=raw,
                                          reference_map=reread.reference_map, expected_sha256=info["project_sha256"],
                                          dry_run=False, backup=before_edit).receipt
            self.assertEqual(edited["removed_var_ids"], [variables[prefix + "I8_7"].var_id])
            self.assertEqual(edited["renamed_variables"][0]["var_id"], variables[prefix + "Q13_7"].var_id)
            self.assertEqual(edited["renamed_variables"][0]["new_name"], prefix + "Q13_6")
            self.assertTrue(edited["zero_dangling_channels"] and edited["independent_readback"]
                            and edited["rename_symbol_tree_verified"])
            self.assertEqual((edited["table_count"], edited["channel_count"], edited["variable_count"]), (12, 3, 7))
            engine.rollback(prepared, before_edit, expected_sha256=edited["project_sha256"])
            self.assertEqual(stu._sha(project), info["project_sha256"])
            restored = engine.rollback(prepared, backup, expected_sha256=info["project_sha256"])
            self.assertEqual(restored["sha256"], before[str(_SAMPLE)])
            self.assertEqual(stu._sha(project), before[str(_SAMPLE)])
            self.assertEqual(stu._sha(Path(str(project) + ".bak")), backup["bak_sha256"])
            self.assertEqual(stu.read_offline(prepared)[0], [])
