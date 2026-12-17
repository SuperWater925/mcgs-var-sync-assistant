"""Offline CLI cache generation. No editor, compiler or vendor binaries are run."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from engine.adapters.hmi import s7_cache


BRIDGE = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering"
SCRIPTS = BRIDGE / "scripts"
OK = dict(module_verified=True, activation=0, load="0x00000000", root_nonnull=True, children=2, save=0, free=0)
RETRY = dict(module_verified=True, activation=0, load="0xFFFA0075", root_nonnull=False)
CACHE = b"AGLINK\0\0sample"


class CliG2Cache(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]))
        self.enterContext(patch.dict(os.environ, MCGS_ENGINEERING_ROOT=str(BRIDGE)))
        import s7plus_aglink
        import s7plus_native_source
        self.ag = s7plus_aglink
        self.native = s7plus_native_source
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.driver = self.root / "driver"
        self.driver.mkdir()
        self.project = self.root / "source" / "Station.ap21"
        (self.project.parent / "System").mkdir(parents=True)
        self.project.write_bytes(b"marker")
        self.storage = self.project.parent / "System/PEData.plf"
        self.storage.write_bytes(b"storage")
        (self.project.parent / "unrelated.txt").write_bytes(b"private")
        self.files = ("Vendor.S7Plus.9.ui", "AGLink40.dll", "Dependency.dll")
        for name in self.files:
            (self.driver / name).write_bytes(name.encode())
        self.components = {name: self.ag.sha256(self.driver / name) for name in self.files}
        self.enterContext(patch.object(s7_cache, "_driver_identity", side_effect=AssertionError("driver rediscovery")))
        self.build = self.enterContext(patch.object(s7_cache, "_build_probe", side_effect=self.compile))
        self.worker = self.enterContext(patch.object(subprocess, "run", side_effect=self.generate))
        self.events = []
        self.reports = []

    def compile(self, work, sources, pins, name):
        self.assertEqual(name, "G2SymbolProbe")
        self.assertEqual(sources["G2SymbolProbe.cs"], s7_cache._PROBE_SOURCE.read_bytes())
        for component, digest in self.components.items():
            self.assertIn(component.encode(), pins)
            self.assertIn(digest.encode(), pins)
        (work / (name + ".exe")).write_bytes(b"synthetic probe")

    def generate(self, command, *, cwd, timeout, env, **options):
        exe, driver, marker, target = map(Path, command)
        self.assertEqual(exe.name, "G2SymbolProbe.exe")
        self.assertEqual(exe.read_bytes(), b"synthetic probe")
        self.assertTrue(exe.is_relative_to(cwd))
        self.assertEqual({p.name: self.ag.sha256(p) for p in driver.iterdir()}, self.components)
        self.assertTrue(driver.is_relative_to(cwd))
        self.assertTrue(marker.is_relative_to(cwd))
        self.assertEqual(marker.read_bytes(), b"marker")
        self.assertFalse((marker.parent / "unrelated.txt").exists())
        self.assertEqual((marker.parent / "System/PEData.plf").read_bytes(), b"storage")
        self.assertEqual(env["TEMP"], str(cwd))
        self.assertEqual(timeout, 7)
        self.assertFalse(target.exists())
        self.events.append(marker.suffix)
        data, body, code = self.reports.pop(0)
        if body is not None:
            target.write_bytes(body)
        return subprocess.CompletedProcess(command, code, json.dumps(data).encode(), b"")

    def cache(self, *reports, project=None):
        self.reports = list(reports)
        self.events.clear()
        folder = self.root / "runs"
        receipt = self.ag.create_cache(project or self.project, self.driver, folder, 7)
        proof = Path(receipt["workspace"]) / "receipt.json"
        self.assertEqual(receipt, json.loads(proof.read_bytes()))
        return proof, receipt

    def test_moved_workstation_discovers_installed_g2_when_saved_ui_is_absent(self):
        import test_offline_s7plus_sync as wire
        self.reports = [(OK, CACHE, 0)]
        with patch.object(s7_cache, "_vendor", return_value=self.driver) as vendor, \
                patch.object(self.native, "_execute", side_effect=RuntimeError("next probe")), \
                self.assertRaisesRegex(RuntimeError, "next probe"):
            self.native.prepare_selection(wd_raw=wire.fixture()[0], tia_project=self.project,
                                          work_dir=self.root / "session", timeout=7)
        vendor.assert_called_once_with("mcgs_stu")
        self.assertEqual(self.events, [".ap21"])

    def test_tia_project_default_selection_uses_pinned_g2_and_reads_original_receipt(self):
        import test_offline_s7plus_sync as wire
        self.reports = [(RETRY, None, 0), (OK, CACHE, 0)]
        with patch.object(self.native, "_execute", side_effect=RuntimeError("next probe")), \
                self.assertRaisesRegex(RuntimeError, "next probe"):
            self.native.prepare_selection(wd_raw=wire.fixture()[0], tia_project=self.project,
                                          work_dir=self.root / "session", driver_dir=self.driver, timeout=7)
        self.build.assert_called_once()
        self.assertEqual(self.events, [".ap21", ".ap20"])
        proof, = (self.root / "session").rglob("receipt.json")
        result, evidence = self.native._read_receipt(proof, self.project, None)
        self.assertTrue(evidence["cache_snapshot_matched"])
        self.assertEqual(evidence["cache_mode"], "alias_ap20")
        self.assertEqual(result.read_bytes(), CACHE)
        self.assertEqual(json.loads(proof.read_bytes())["driver_files_sha256"], self.components)
        self.storage.write_bytes(b"updated")
        with self.assertRaisesRegex(ValueError, "TIA component"):
            self.native._read_receipt(proof, self.project, None)

    def test_direct_archive_keeps_both_source_and_internal_snapshot(self):
        archive = self.root / "Line.zap21"
        with zipfile.ZipFile(archive, "w") as package:
            package.write(self.project, "Line/Station.ap21")
            package.write(self.storage, "Line/System/PEData.plf")
        proof, receipt = self.cache((OK, CACHE, 0), project=archive)
        self.assertEqual(self.events, [".ap21"])
        _, evidence = self.native._read_receipt(proof, archive, None)
        self.assertEqual(evidence["cache_mode"], "direct_ap21")
        self.assertEqual(evidence["cache_source_sha256"], self.ag.sha256(archive))
        self.assertEqual(receipt["project_files_sha256"], self.ag.project_files(self.project))
        with zipfile.ZipFile(archive, "a") as package:
            package.writestr("extra", b"repacked")
        with self.assertRaisesRegex(ValueError, "metadata/archive"):
            self.native._read_receipt(proof, archive, None)

    def test_receipt_replay_checks_g2_evidence_for_both_branches(self):
        proof, good = self.cache((RETRY, None, 0), (OK, CACHE, 0))
        for key, bad in (
            ("direct_ap21", dict(input="Other.ap21")),
            ("direct_ap21", dict(stdout=json.dumps(dict(RETRY, save=0)))),
            ("direct_ap21", dict(stdout=json.dumps(dict(RETRY, activation=-1)))),
            ("alias_ap20", dict(stdout=json.dumps(dict(OK, free=1)))),
            ("alias_ap20", dict(stdout=json.dumps(dict(OK, children=False)))),
            ("alias_ap20", dict(stdout=json.dumps(dict(OK, module_verified=1)))),
            ("alias_ap20", dict(stdout='{"save":1,' + json.dumps(OK)[1:])),
            ("alias_ap20", dict(output_bytes=len(CACHE)+1)),
            ("alias_ap20", dict(returncode=1)),
        ):
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                proof.write_text(json.dumps({**good, key: {**good[key], **bad}}))
                self.native._read_receipt(proof, None, None)

    def test_incomplete_or_failed_job_cannot_publish_or_retry(self):
        for data, body, code in (
            (dict(RETRY, activation=-1), None, 0), (dict(RETRY, cache_sha256="0"*64), None, 0),
            (dict(RETRY, root_nonnull=True), None, 0), (RETRY, None, 3), (RETRY, CACHE, 0),
            (dict(OK, children=0), CACHE, 0), (dict(OK, save=1), CACHE, 0),
            (dict(OK, free=1), CACHE, 0), (dict(OK, activation=False), CACHE, 0),
            (dict(OK, error="failed"), CACHE, 0), (OK, CACHE, 1), (OK, None, 0),
        ):
            with self.subTest(data=data, code=code):
                with self.assertRaises(RuntimeError):
                    self.cache((data, body, code))
                self.assertEqual(self.events, [".ap21"])
                self.assertFalse(list(self.root.rglob("receipt.json")))
                self.assertFalse(list(self.root.rglob("*.aglink")))

    def test_standalone_bridge_can_reuse_receipt_but_never_launch_bare_aglink(self):
        proof, _ = self.cache((OK, CACHE, 0))
        detached = self.root / "standalone/scripts/native/s7plus_aglink.py"
        self.worker.reset_mock()
        with patch.object(self.ag, "__file__", str(detached)):
            self.assertEqual(self.native._read_receipt(proof, self.project, None)[0].read_bytes(), CACHE)
            with self.assertRaisesRegex(RuntimeError, "--cache-receipt"):
                self.cache()
        self.worker.assert_not_called()

    def test_no_ui_never_runs_dll_directly(self):
        (self.driver / self.files[0]).unlink()
        with self.assertRaisesRegex(ValueError, "驱动组件"):
            self.cache()
        self.worker.assert_not_called()

    def test_timeout_or_side_output_cannot_trigger_a_second_probe(self):
        def side_output(command, **options):
            Path(str(command[-1]) + ".tree").write_bytes(b"unexpected")
            return self.generate(command, **options)

        for issue in (subprocess.TimeoutExpired("worker", 7), side_output):
            self.worker.reset_mock()
            self.worker.side_effect = issue
            with self.assertRaises(RuntimeError):
                self.cache((RETRY, None, 0))
            self.worker.assert_called_once()
            self.assertFalse(list(self.root.rglob("receipt.json")))
            self.assertFalse(list(self.root.rglob("*.ap20")))

    def test_cache_is_quarantined_if_either_staged_input_or_driver_changes(self):
        for component in ("System/PEData.plf", self.files[0]):
            def mutate(command, **options):
                result = self.generate(command, **options)
                folder = command[2].parent if component.startswith("System/") else command[1]
                (folder / component).write_bytes(b"changed")
                return result

            self.worker.side_effect = mutate
            with self.subTest(component=component), self.assertRaisesRegex(RuntimeError, "changed"):
                self.cache((OK, CACHE, 0))
            self.assertFalse(list(self.root.rglob("receipt.json")))
            self.assertFalse(list(self.root.rglob("*.aglink")))
