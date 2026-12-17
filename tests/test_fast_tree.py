"""S7Plus hot path, with no editor, online connection or live project."""
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from engine.adapters.hmi import mcgs_stu_bridge as stu, s7_cache as sc
from engine.ir.models import BindingConfig


def _manifest():
    return dict(schema="mcgs-plc-tags/v1", driver_family="siemens-s7plus", tags=[
        dict(container_kind="global_db", plc_tag="line.A", symbol_parts=["line", "A"]),
        dict(container_kind="plc_tag_table", plc_tag="X", symbol_parts=["X"], gvl="表"),
        dict(container_kind="instance_db", plc_tag="line.工.轴[1,2].X", folder_path=["目录"],
             symbol_parts=["line.工", "轴", [1, 2], "X"]),
    ])


@unittest.skipUnless(sc.interpreters, "requires Python 3.14 subinterpreters")
class CodecTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(sc.close_codec)
        self.binding = BindingConfig()

    def test_concurrent_calls_and_clean_shutdown_from_another_thread(self):
        def resolve(i):
            data = _manifest()
            data["tags"][0]["plc_tag"] = str(i)
            return sc.match_catalog(self.binding, ["PLC.Blocks.line.A"], data)

        with ThreadPoolExecutor(4) as pool:
            rows = list(pool.map(resolve, range(20)))
        self.assertEqual(rows, [{"PLC.Blocks.line.A": str(i)} for i in range(20)])
        sc.close_codec()
        sc.close_codec()
        self.assertIsNone(sc._codec_interpreter)
        self.assertEqual(resolve(100), {"PLC.Blocks.line.A": "100"})

    def test_process_exit_after_worker_request_closes_interpreter_even_on_error(self):
        code = """
import sys, atexit
sys.path.insert(0, sys.argv[1])
def check_closed():
    print(sc._codec_interpreter is None)
atexit.register(check_closed)
from engine.adapters.hmi import s7_cache as sc
from engine.ir.models import BindingConfig
from concurrent.futures import ThreadPoolExecutor
with ThreadPoolExecutor(1) as pool:
    pool.submit(sc.match_catalog, BindingConfig(), [], %r).result()
raise SystemExit(17)
""" % _manifest()
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code,
                                 str(Path(__file__).resolve().parents[1])], capture_output=True,
                                timeout=15, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(result.stdout.strip(), "True", result.stderr)

    def test_shape_and_ambiguity_same_as_worker_without_process_or_shared_modules(self):
        paths = ["PLC.Blocks.line.A", "控制站-1.Tags.表.X", '首机.Blocks.目录."line.工".轴[1][2].X',
                 "PLC.Blocks.line.Removed", "通讯状态",
                 '首机.Blocks.OtherDB."line.工".轴[1][2].X',
                 '首机.Blocks.目录."line.工".轴[2][1].X',
                 '首机.Blocks.目录.嵌套."line.工".轴[1][2].X']
        expected = dict(zip(paths, ["line.A", "X", "line.工.轴[1,2].X"]))
        data = _manifest()
        unproven = _manifest()
        del unproven["tags"][2]["folder_path"]
        flat_only = {p: expected[p] for p in paths[:2]}
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            (work / "source.json").write_bytes(sc._encoded(unproven))
            self.assertEqual(stu._worker(work, dict(catalog_paths=paths)), flat_only)
            (work / "source.json").write_bytes(sc._encoded(data))
            self.assertEqual(stu._worker(work, dict(catalog_paths=paths)), expected)
        before = sys.path[:], sys.modules.get("mcs_device_s7plus")
        with patch.object(subprocess, "run", side_effect=AssertionError("no subprocess")):
            self.assertEqual(sc.match_catalog(self.binding, paths, unproven), flat_only)
            self.assertEqual(sc.match_catalog(self.binding, paths, data), expected)
            codec = sc._codec_interpreter
            data["tags"].append(dict(data["tags"][0], plc_tag="other"))
            with self.assertRaisesRegex(ValueError, "在线通道映射不唯一"):
                sc.match_catalog(self.binding, paths, data)
            self.assertEqual(sc.match_catalog(self.binding, paths, _manifest()), expected)
            self.assertIs(sc._codec_interpreter, codec)
        self.assertEqual(before, (sys.path, sys.modules.get("mcs_device_s7plus")))


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for component in ("S7Plus.ui", "AGLink40.dll", "dependency.dll"):
            (self.work / component).write_bytes(component.encode())

    def test_multi_cpu_roundtrip_selects_one_branch_without_losing_siblings(self):
        code = """
import sys
from pathlib import Path
sys.path[:0] = [sys.argv[1], str(Path(sys.argv[1]) / 'bridges/mcgs-engineering/scripts/native')]
import mcs_device_s7plus as s7
from mcs_device_freetag import TlvContainer, TlvEntry
from engine.adapters.hmi import s7_cache as sc
def branch(name, members=()):
    return s7.SymbolType(2, 20, name, "", 0, 0, members=members)
members = (s7.TypeMember("控制器-A", "CPU-A", "", 0), s7.TypeMember("Cell2", "CPU-乙", "", 0))
source = s7.SymbolTree(s7.ROOT_NAME, (branch(s7.ROOT_NAME, members), branch("CPU-A"), branch("CPU-乙")))
payload = TlvContainer(40000, 0, [TlvEntry(88, b"future"), TlvEntry(3, source.encode())]).encode()
for cpu in ("cpu-乙", "Station 2/CPU-乙"):
    tree = sc._decode_tree(s7, payload, cpu)
    assert tree.encode() == source.encode()
    assert s7.select_root(tree, cpu).type_name == "CPU-乙"
for cpu in ("CPU-X", "cell2", None):
    try:
        sc._decode_tree(s7, payload, cpu)
    except ValueError:
        pass
    else:
        raise AssertionError("ambiguous or missing target accepted")
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code,
                                 str(Path(__file__).resolve().parents[1])], cwd=self.work, capture_output=True,
                                timeout=60, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_legacy_cpython_keeps_worker_fallback(self):
        cache = self.work / "cache" / "symbols.aglink"
        with patch.object(sc, "interpreters", None), patch.object(stu, "_worker", return_value={}) as worker, \
                patch.object(sc, "_skill"):
            self.assertIsNone(sc.match_catalog(BindingConfig(), [], _manifest()))
            self.assertEqual(sc._online_paths("mcgs_stu", _manifest(), cache), {})
        self.assertEqual(worker.call_args.args[1], dict(cache_paths=str(cache), platform="mcgs_stu",
                                                       probe_root=str(self.work / "probes")))

    def test_only_verified_ap21_alias_reused_and_pedata_always_rechecked(self):
        project = self.work / "PLC" / "项目.ap21"
        (project.parent / "System").mkdir(parents=True)
        project.write_bytes(b"v1")
        for name in sc._COMPONENTS:
            (project.parent / name).write_bytes(name.encode())
        calls = []

        def convert(exe, digest, vendor, staged, cache, work):
            self.assertNotEqual(project.parent, staged.parent)
            calls.append(staged.suffix)
            if staged.suffix == ".ap21":
                return dict(load="0xFFFA0075", root_nonnull=False)
            cache.write_bytes(sc._AGLINK + (staged.parent / sc._COMPONENTS[0]).read_bytes())
            return dict(load="0x00000000", root_nonnull=True, children=1, save=0, free=0)

        def build(i, hashes):
            out = self.work / f"{i}.aglink"
            self.assertEqual(sc._generate(project, hashes, "mcgs_stu", out), "alias_ap20")
            return out.read_bytes()

        with patch.object(sc, "_vendor", return_value=self.work), patch.object(
                sc, "_probe", return_value=("x86.exe", "pin")) as probe, patch.object(sc, "_invoke", convert):
            before = sc._fingerprints(project)
            v1 = build(1, before)
            self.assertEqual(v1, build(0, before))
            self.assertEqual(calls, [".ap21", ".ap20", ".ap20"])
            (project.parent / sc._COMPONENTS[0]).write_bytes(b"new")
            with self.assertRaisesRegex(ValueError, "博图工程已变化"):
                build(2, before)
            self.assertNotEqual(v1, build(3, sc._fingerprints(project)))
            self.assertEqual(calls[-2:], [".ap21", ".ap20"])
            project.write_bytes(b"v2")
            build(4, sc._fingerprints(project))
            probe.return_value = ("x86.exe", "other-pin")
            build(5, sc._fingerprints(project))
        self.assertEqual(calls, [".ap21", ".ap20", ".ap20"] + [".ap21", ".ap20"] * 3)

    def test_cache_mutation_during_tree_probe_rejected(self):
        cache = self.work / "symbols.aglink"
        cache.write_bytes(sc._AGLINK + b"original")
        probe = self.work / "probe"
        probe.write_bytes(b"example")

        def tamper(command, work):
            cache.write_bytes(sc._AGLINK + b"tampered")
            return ""

        with patch.object(sc, "_probe", return_value=(probe, stu._sha(probe))), patch.object(sc, "_process", tamper):
            with self.assertRaisesRegex(ValueError, "解析期间 AGLink"):
                sc._tree_payload(cache, stu._sha(cache), self.work, self.work / "tree", None)
