"""Detached G2 daemon tests. No editor or live TIA collector is involved."""
from dataclasses import replace
from pathlib import Path
import tempfile
import os
import unittest
from unittest.mock import patch

from engine.adapters.hmi import s7_cache as sc
from engine.adapters.hmi.g2_daemon import G2Daemon
from engine.ir.models import BindingConfig
from tests.test_s7_cache import _AVAILABLE, isolated_sample


class DaemonTests(unittest.TestCase):
    def test_rebuild_once_only_for_transport_fault(self):
        client = G2Daemon()
        with patch.object(client, "_start") as start, patch.object(
                client, "_exchange", side_effect=[ConnectionError(), {"id": "2"}]):
            with self.assertLogs(level="WARNING"):
                self.assertEqual(client.request(None, None, None), {"id": "2"})
            self.assertEqual(start.call_count, 2)
        with patch.object(client, "_start") as start, patch.object(
                client, "_exchange", side_effect=TimeoutError()):
            with self.assertLogs(level="WARNING"), self.assertRaisesRegex(RuntimeError, "重建"):
                client.request(None, None, None)
            self.assertEqual(start.call_count, 2)
        with patch.object(client, "_start") as start, patch.object(
                client, "_exchange", side_effect=ValueError("driver")):
            with self.assertRaisesRegex(ValueError, "driver"):
                client.request(None, None, None)
            start.assert_called_once()

    def test_reject_wrong_request_and_unverified_module(self):
        from unittest.mock import Mock
        client = G2Daemon()
        client._child = Mock()
        client._replies = Mock()
        with patch("engine.adapters.hmi.g2_daemon.uuid4") as token:
            token.return_value.hex = "id"
            client._replies.get.return_value = b'{"id":"wrong"}'
            with self.assertRaises(ConnectionError):
                client._exchange("ping")
            client._replies.get.return_value = b'{"id":"id","module_verified":true,"activation":-1}'
            with self.assertRaisesRegex(ValueError, "核验"):
                client._exchange("ping")

    def test_configurable_timeout_and_invalid_override(self):
        from engine.adapters.hmi.g2_daemon import g2_timeout
        with patch.dict(os.environ, {"MCGS_G2_TIMEOUT": "240.5"}):
            self.assertEqual(g2_timeout(), 240.5)
        for invalid in ("", "NaN", "-7", "infinity"):
            with patch.dict(os.environ, {"MCGS_G2_TIMEOUT": invalid}):
                self.assertGreaterEqual(g2_timeout(), 60)

    def test_pro_only_driver_discovery_and_warmup(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        vendor = root / "mcgs_pro" / "Custom" / "驱动目录" / "Line.12.0"
        vendor.mkdir(parents=True)
        for file in ("S7-Plus 2.4.ui", "AGLink40.dll", "new.dll", "unrelated.ini"):
            (vendor / file).write_bytes(file.encode())
        with patch.dict(os.environ, {"MCGS_S7PLUS_DRIVER_DIR": ""}), patch.object(
                sc, "driver_directory", side_effect=lambda platform: root / platform), patch.object(
                sc, "_install_roots", return_value=()), patch.object(sc, "_probe", return_value=("probe", "digest")) as build, \
                patch.object(sc, "_G2_WORKER") as daemon, patch.object(sc, "_skill"), patch.object(sc, "interpreters", None):
            self.assertEqual(sc._vendor("mcgs_stu"), vendor.resolve())
            sc.warm_g2(root)
            daemon.request.assert_called_once_with("probe", "digest", vendor.resolve())
            self.assertEqual(set(build.call_args.kwargs["components"]), {"AGLink40.dll", "S7-Plus 2.4.ui", "new.dll"})
        with patch.dict(os.environ, {"MCGS_S7PLUS_DRIVER_DIR": str(vendor)}), patch.object(
                sc, "_install_roots", side_effect=AssertionError("unexpected discovery")):
            self.assertEqual(sc._vendor("mcgs_pro"), vendor.resolve())

    def test_no_speculative_work_with_private_evidence_or_other_platform(self):
        for options in ({"tia_tags_manifest": "private"}, {"aglink_cache": "private"}):
            self.assertIsNone(sc.prefetch_s7(BindingConfig(hmi_options=options), None, None))
        self.assertIsNone(sc.prefetch_s7(BindingConfig(plc_platform="tabular_plc"), None, None))

    @unittest.skipUnless(_AVAILABLE, "需要 TIA 导出、符号缓存和空白 Stu 隔离样本")
    def test_detached_tree_equivalence_and_revision_guard(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(sc.close_codec)
        self.addCleanup(sc.close_g2)
        binding, raw = isolated_sample(work)
        project = Path(binding.plc_project_path)
        original = sc._fingerprints(project)
        cache = work / "cache"
        pid = sc.warm_g2(cache)
        self.assertTrue(pid)
        native = sc._skill_root() / "scripts/native"
        project_copy = Path(binding.hmi_project_path)
        snapshot = sc.decode_driver_copy(project_copy, native, inventory=True)
        self.assertEqual(snapshot["family"], "Stu")
        self.assertTrue(snapshot["objects"])
        self.assertEqual(snapshot["rows"], sc.decode_driver_copy(project_copy, native, inventory=True)["rows"])
        detached = sc.prefetch_s7(binding, cache, original)
        self.assertEqual(pid, sc._G2_WORKER.pid)
        self.assertTrue(detached.cache.startswith(sc._AGLINK))
        with patch.object(sc, "_tree_payload", side_effect=AssertionError("second process")):
            prepared = sc.prepare_s7(binding, raw, cache, prefetched=detached)
        self.assertTrue(prepared.hmi_options["native_paths"])
        image = Path(prepared.hmi_options["aglink_cache"])
        _, independent = sc._tree_payload(image, sc._sha(image), sc._vendor("mcgs_stu"),
                                          work / "tree", cache / "s7plus/probes")
        self.assertEqual(independent, detached.tree)
        with patch.object(sc, "_generate", side_effect=AssertionError("redundant conversion")):
            again = sc.prefetch_s7(binding, cache, original)
            self.assertEqual(again.tree, detached.tree)
            self.assertEqual(again.timings_ms["g2_symbols_ms"], 0)
        with self.assertRaisesRegex(ValueError, "变化"):
            sc.prepare_s7(binding, raw, cache, prefetched=replace(detached, fingerprints={}))
        self.assertEqual(sc._fingerprints(project), original)
        project.write_bytes(b"new saved revision")
        with self.assertRaisesRegex(ValueError, "变化"):
            sc.prefetch_s7(binding, cache, original)
        sc.close_g2()
        self.assertIsNone(sc._G2_WORKER.pid)
