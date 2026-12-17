"""Read-only transport substitutes. No discovery of running editors."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from engine.adapters.hmi import auto_route, driver_registry, s7_cache, stu_daemon, stu_fast_sync, stu_python
from engine.core import parallel_scan
from engine.core.sync_trace import scan_trace, current_scan
from engine.ir.models import BindingConfig


class ParallelTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = root / "隔离.ap21"
        self.project.write_bytes(b"project")
        (root / "System").mkdir()
        for name in s7_cache._COMPONENTS:
            (root / name).write_bytes(name.encode())
        self.trace = self.enterContext(scan_trace(Mock()))
        self.cfg = SimpleNamespace(plc_project_path=str(self.project), hmi_project_path=str(root / "test.MCS"))
        self.plc = Mock(last_receipt={"access_mode": "attach", "capture": {"saved_revision_stable": True,
                                     "complete": True, "save_state_known": True, "preview_only": False},
                                     "project": {"path": str(self.project), "is_modified": False}})
        self.eng = Mock(root=root)
        self.inv = self.enterContext(patch.object(parallel_scan, "_inventory",
                                                  return_value=(self.cfg, self.cfg, "sha", None, None)))
        self.prefetch = self.enterContext(patch.object(s7_cache, "prefetch_s7", return_value=None))
        self.enterContext(patch.object(parallel_scan, "wait_for_saved_project"))

    def acquire(self):
        return parallel_scan.acquire(self.eng, self.cfg, self.plc, False)

    def test_simultaneous_starts_and_shared_context(self):
        rendezvous = Barrier(3, timeout=4)

        def call(output):
            def work(*args, **kwargs):
                self.assertIs(current_scan(), self.trace)
                rendezvous.wait()
                return output
            return work
        self.inv.side_effect = call(self.inv.return_value)
        self.prefetch.side_effect = call(SimpleNamespace(fingerprints=s7_cache._fingerprints(self.project),
                                                         timings_ms={"g2_symbols_ms": 21.2}))
        self.plc.collect.side_effect = call(["tag"])
        self.assertEqual(self.acquire()[3], ["tag"])
        self.assertEqual(self.trace.times["g2_symbols_ms"], 21.2)

    def test_same_size_change_rereads_all_three_branches(self):
        def move_once(*args, **kwargs):
            if self.plc.collect.call_count == 1:
                self.project.write_bytes(b"changed")
            return self.plc.collect.call_count
        self.plc.collect.side_effect = move_once
        self.assertEqual(self.acquire()[3], 2)
        self.assertEqual((self.inv.call_count, self.prefetch.call_count), (2, 2))
        self.assertEqual(self.trace.times["revision_retries"], 1)

    def test_repeated_race_cannot_submit(self):
        self.prefetch.side_effect = lambda *_: self.project.write_bytes(bytes(self.prefetch.call_count))
        with self.assertRaisesRegex(ValueError, "持续变化"):
            self.acquire()
        self.assertEqual(self.plc.collect.call_count, 2)
        self.assertFalse(self.trace.pins)

    def test_attach_preview_discards_parallel_native_source(self):
        self.prefetch.side_effect = ValueError("must not consume cached native tree")
        for modified, known in ((None, True), (False, False), (True, True)):
            receipt = self.plc.last_receipt
            receipt.update(access_mode="attach", preview_only=False)
            receipt["project"].update(is_modified=modified)
            receipt["capture"].update(save_state_known=known)
            self.plc.collect.return_value = ["preview"]
            self.assertEqual(self.acquire()[3:], (["preview"], None))
            self.assertTrue(receipt["preview_only"])

    def test_unsaved_or_wrong_tree_cannot_submit(self):
        self.plc.last_receipt["capture"]["saved_revision_stable"] = False
        with self.assertRaisesRegex(ValueError, "保存"):
            self.acquire()
        self.plc.last_receipt["capture"]["saved_revision_stable"] = True
        self.prefetch.return_value = SimpleNamespace(fingerprints={})
        with self.assertRaisesRegex(ValueError, "指纹"):
            self.acquire()
        self.assertIsNone(self.trace.prefetched_catalogs)

    def test_sidecar_moved_before_join(self):
        self.inv.return_value = (self.cfg, self.cfg, "sha", None, ("origin", [], []))
        self.eng._hmi.return_value.fingerprint.return_value = "sha"
        Path(self.cfg.hmi_project_path + ".bak").write_bytes(b"new")
        with self.assertRaisesRegex(ValueError, "备份"):
            self.acquire()
        self.assertIsNone(self.trace.prefetched_catalogs)

    def test_no_editor_access_during_warmup(self):
        with (patch.object(stu_daemon, "warm_stu") as cli,
              patch.object(s7_cache, "warm_g2") as probe,
              patch("engine.adapters.hmi.auto_route._stu_processes", side_effect=AssertionError),
              patch("engine.adapters.plc.tia_portal.TiaPortalAdapter._invoke", side_effect=AssertionError)):
            parallel_scan.warm_clients(self.eng.root, "polling")
        cli.assert_called_once_with()
        probe.assert_called_once_with(self.eng.root / "cache")

    def test_repeat_online_verification_keeps_logical_device_row(self):
        target = Path(self.cfg.hmi_project_path)
        target.touch()
        cfg = BindingConfig(hmi_mode="online_stu", hmi_project_path=str(target), hmi_device="主站",
                            hmi_options={"device_row": "2"})
        self.trace.fast = True
        report = dict(devices=[dict(device_row="2", device_name="主站",
                                    ui_path="Siemens_S7plus_1200_1500_Tag.ui")],
                      project_sha256=sha256(b"").hexdigest())
        with patch.object(driver_registry, "_inspect", return_value=(report, {"2": "7"})) as read:
            for _ in range(3):
                cfg = driver_registry.verify_project_driver(cfg)
                self.assertEqual(cfg.hmi_options["device_row"], "2")
            self.assertEqual(read.call_count, 1)

    def test_cached_route_requires_current_lifecycle_and_exact_identity(self):
        project = Path(self.cfg.hmi_project_path)
        project.touch()
        connection = project.with_suffix(".json")
        connection.write_bytes(b"{}")
        digest = sha256(b"{}").hexdigest()
        self.trace.fast = True
        match = auto_route._Match(55, 66, frozenset({(55, 66)}), connection, digest, False)
        cfg = BindingConfig(hmi_device="设备0", hmi_project_path=str(project))
        proof = dict(process_id=55, creation_filetime=66, project_path=str(project),
                     application_project_path=str(project))
        with (patch.object(auto_route, "_identity", return_value=(55, 66)),
              patch.object(auto_route, "_stu_processes", return_value={55: 66}),
              patch.object(parallel_scan.StuBridge, "wait_until_ready", return_value=proof) as state):
            self.assertIsNone(auto_route._ready_route(cfg, project, match, {55: 67}, None))
            state.assert_not_called()
            actual = auto_route._ready_route(cfg, project, match, {55: 66}, None)
            self.assertEqual(actual.hmi_mode, "online_stu")
            self.assertEqual(self.trace.ready, (digest, proof))
            connection.write_bytes(b'{"other":1}')
            self.assertIsNone(auto_route._ready_route(cfg, project, match, {55: 66}, None))
            self.assertEqual(state.call_count, 1)


class CommandTests(unittest.TestCase):
    bootstrap_sha = "b" * 64

    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.home / "未连接.MCS"
        self.project.touch()
        self.session = [1, 2, 3, "e" * 64, "f" * 64]
        self.calls = []
        self.enterContext(patch.dict(stu_fast_sync._caps, clear=True))

    def receipt(self, op, offset=0):
        return dict(zip(stu_python.SESSION_KEYS, self.session), ok=True, op=op, offset=offset,
                    queue_automatic_retry=False, queue_request_sha256="a" * 64,
                    read_only=True, request_id=op + str(offset), project=str(self.project))

    def _verify_receipt(self, row, op, project):
        self.assertEqual((op, str(project)), (row["op"], row["project"]))
        return row

    def submit(self, op, project, **kwargs):
        self.calls.append(op)
        return self.receipt(op)

    def start(self):
        self.review = dict(connection_sha="c", session=list(self.session),
                           before=[self.receipt("device-catalog"), self.receipt("data-catalog"),
                                   self.receipt("data-catalog", 2048)])
        self.call("capabilities")

    def call(self, op, **options):
        return stu_fast_sync.dispatch(self.review, self.submit, op, self.project,
                                      options=options or None, attest_engine=True)

    def test_pages_and_caps_only_and_session_rotation(self):
        for _ in range(2):
            self.start()
            self.call("device-catalog", include_channels=True)
            self.call("data-catalog", offset=0, limit=2048)
            self.call("data-catalog", offset=2048, limit=2048)
            for op in ("device-s7plus-plan", "device-s7plus-import", "compile", "device-catalog",
                       "project-save", "device-catalog", "data-catalog"):
                self.call(op)
        self.assertEqual(self.calls.count("capabilities"), 1)
        self.assertEqual(self.calls.count("device-catalog"), 4)
        self.assertEqual(self.calls.count("data-catalog"), 2)
        self.assertEqual(len(self.review["_reused_ids"]), 4)
        self.session[2] += 1
        self.start()
        self.assertEqual(self.calls.count("capabilities"), 2)

    def test_preimage_identity_and_order_mandatory(self):
        self.start()
        self.review["before"][0]["process_id"] += 1
        with self.assertRaisesRegex(RuntimeError, "身份"):
            self.call("device-catalog", include_channels=True)
        self.start()
        with self.assertRaisesRegex(RuntimeError, "分页"):
            self.call("device-s7plus-import")
        self.assertNotIn("device-s7plus-import", self.calls)

    def test_recheck_unsaved_in_memory_edits_after_plan(self):
        before = dict(devices=[dict(name="设备0", ui_path="x.ui", channels=[{}], channel_count=1)])
        dev = dict(device_count=1, total_device_count=1, device_doc_dirty=0,
                   devices=[dict(name="设备0", ui_path="x.ui", channel_count=0)])
        page = dict(offset=27, data_count=27, data_module_dirty=0, records=[], next_offset=None)
        stu_fast_sync.confirm_clean(before, 27, dev, page)
        for key, val in (("data_module_dirty", 1), ("data_count", 28), ("offset", 26),
                         ("next_offset", 28), ("records", [{}])):
            with self.assertRaisesRegex(RuntimeError, "新修改"):
                stu_fast_sync.confirm_clean(before, 27, dev, dict(page, **{key: val}))
        for change in (dict(device_doc_dirty=1), dict(devices=[dict(name="设备0", ui_path="y.ui")])):
            with self.assertRaisesRegex(RuntimeError, "新修改"):
                stu_fast_sync.confirm_clean(before, 27, dict(dev, **change), page)

    def test_delivery_files_are_size_bounded_and_bound_to_local_transport(self):
        import runpy
        from engine.bridge_paths import _bundled_root
        asset = _bundled_root() / "assets/pro-native-bridge"
        transport = asset / "transport/bridge_client.py"
        source = self.home / "scope.json"
        source.write_bytes(b"abcdef")
        for folder in ("client", "delivery/device-entry-v2"):
            module = runpy.run_path(str(asset / folder / "native_delivery_config.py"))
            with self.assertRaises(ValueError):
                module["_regular"](source, 2)
            self.assertEqual(module["_regular"](source, 1 << 40), b"abcdef")
            digest = module["shipped_transport_sha256"]()
            self.assertEqual(digest, sha256(transport.read_bytes()).hexdigest())
            with self.assertRaises(ValueError):
                module["_verify_file"](source, 1 << 31, digest)


if __name__ == "__main__":
    unittest.main()
