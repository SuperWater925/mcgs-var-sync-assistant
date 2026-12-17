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
            return json.dumps(dict(activation=1, module_verified=True, load="0xFFFA0075"))
        cache.write_bytes(s7_cache._AGLINK + b"sample")
        return json.dumps(dict(activation=0, module_verified=True, load="0x00000000", children=2, save=0, free=0))

    def test_companion_gets_only_three_files_and_isolated_v20_alias(self):
        with patch.object(s7_cache, "_process", side_effect=self.probe):
            mode = s7_cache._generate(self.project, self.before, "mcgs_stu", self.output)
        self.assertEqual(mode, "alias_ap20")
        self.assertEqual(self.calls, ["S7PlusInput.ap21", "S7PlusInput.ap20"])
        self.assertEqual(self.output.read_bytes(), s7_cache._AGLINK + b"sample")
        self.assertEqual(s7_cache._fingerprints(self.project), self.before)
        self.assertFalse(self.project.with_suffix(".ap20").exists())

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
                               capture=dict(saved_revision_stable=True), cpu_name="CPU", raw_root=str(raw), cache_index=index)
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

    def test_newer_project_error_retries_only_the_isolated_alias(self):
        project = self.project.with_suffix(".AP24_1")
        project.write_bytes(b"metadata")
        calls = []

        def convert(command, work):
            staged = command[2]
            calls.append(staged.suffix)
            if staged.suffix == ".ap24_1":
                return json.dumps(dict(activation=1, module_verified=True, load="0xFFFA0075"))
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
            return json.dumps(dict(activation=0, module_verified=True, load="0x00000000", children=1, save=0, free=0))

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
        report = dict(activation=1, module_verified=True, load="0xFFFA0075")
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
                       dict(load="0x00000001"), dict(load="0x00000000", children=0, save=0, free=0),
                       dict(load="0x00000000", children=1, save=0, free=2)):
            report = dict(activation=1, module_verified=True, load="0xFFFA0075")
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
        native = SimpleNamespace(_tree_paths=lambda tree: (self.types, set()),
                                 _select_channels=lambda *args: (self.facts,))
        channel = SimpleNamespace(obj_kind=1, rw_dir=2, is_array_elem=0)
        self.pre = SimpleNamespace(s7=native, prefix=b"\x01\x00", device=SimpleNamespace(encode=lambda: b""),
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
