"""Synthetic empty G2 saves and catalog readbacks. No editor, driver or PLC."""
import contextlib
from hashlib import sha256
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_pro_s7plus_sync as harness
from pro_s7plus_bridge import digest
from pro_s7plus_prepare import prepare_empty_g2
from test_offline_pro_s7plus_sync import UI, payload, symbol_tree
from test_pro_s7plus_persistence import save_receipt


class Fixture:
    def __init__(self, project):
        self.project = project
        self.project.write_bytes(b"isolated")
        self.expected_sha = digest(project)
        self.report = {"dry_run": False, "stages": {}}
        self.saves = []
        self.config = payload()
        self.saved_config = payload(cache=b"\x43")
        self.mutate = lambda phase, kind, row: None

    def inspect(self, phase, actions, *, clean):
        assert clean is True
        results = []
        for action in actions:
            kind = action["kind"]
            if kind == "device-catalog":
                fields = dict(name="设备0", uid=UI, records=[], driver_configuration_blob_hex=self.config.hex())
                row = dict(ok=True, write_attempted=False, module_id=1, native_device_document_dirty_int32=0,
                           devices=[dict(path=["设备0"], name="设备0", native_fields=fields)])
            elif kind in ("data-catalog", "data-flush"):
                row = dict(module_id=2, module_dirty=0, records=[dict(name="温度", native_id=1, native_type=2)],
                           native_write_attempted=False)
            elif kind == "project-check-original-root85":
                row = dict(ready_if_finally_saved=True, original_worker_ready_with_existing_window=True,
                           calls_full_project_check_in_read=False)
            else:
                assert kind == "device-s7plus-plan"
                row = dict(ok=True, status="driver_probed", operation_phase="complete", uid=UI, device="设备0",
                           read_only=True, saved=False, write_attempted=False, native_result_may_be_partial=False,
                           channel_count=0, channels=[], channels_before_count=0, variables_before_count=1,
                           storage_sha256=digest(self.project), configuration_sha256=sha256(self.config).hexdigest(),
                           host_location={"frontend_present": not self.saves})
            self.mutate(phase, kind, row)
            results.append(row)
        return results

    def execute(self, phase, actions):
        self.saves.append((phase, actions))
        receipt = save_receipt(self.project, dirty=0, output=b"saved")
        self.config = self.saved_config
        flush = receipt["direct_action_results"][0]["result"]["actions"][1]["flush"]
        flush["saved_empty_s7plus_frontend_released"] = True
        self.mutate(phase, "flush", flush)
        self.mutate(phase, "root", receipt["root_save"])
        return receipt


class PrepareTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve() / "isolated.MCP"

    def prepare(self, peer, **kwargs):
        return prepare_empty_g2(peer, **dict({"isolated_copy": self.path, "device": "设备0", "dry_run": False},
                                             **kwargs))

    def test_preparation_pins_sha_and_exact_projection_then_returns_a_fresh_catalog(self):
        for prior, saved in [(payload(), payload(cache=b"\x43")), (payload(), payload()),
                             (payload(cache=b"\0"), payload(cache=b"\0")),
                             (payload(cache=b"\x43"), payload(cache=b"\0"))]:
            with self.subTest(prior=len(prior), saved=len(saved)):
                peer = Fixture(self.path)
                peer.config, peer.saved_config = prior, saved
                before = peer.expected_sha
                result = self.prepare(peer)
                self.assertEqual(result.fields["driver_configuration_blob_hex"], saved.hex())
                self.assertEqual(peer.expected_sha, digest(self.path))
                [(phase, actions)] = peer.saves
                self.assertEqual(phase, "prepare_save")
                self.assertEqual(actions[0]["after"]["prepare_empty_s7plus"],
                                 dict(path=["设备0"], uid=UI, project_sha256=before,
                                      configuration_sha256=sha256(prior).hexdigest()))
                stage = peer.report["stages"]["prepare_empty_g2"]
                self.assertTrue(stage["verified"])
                self.assertEqual(stage["tlv5_changed"], prior != saved)
                with self.assertRaises(ValueError):
                    self.prepare(peer)
                self.assertEqual(len(peer.saves), 1)

    def test_only_the_native_store_flag_projection_is_allowed(self):
        for mode, end, valid in ((1, 0x05000006, True), (0, 6, True), (1, 0x05000007, False)):
            with self.subTest(mode=mode, end=end):
                peer = Fixture(self.path)
                def flags(phase, kind, row):
                    if kind == "device-catalog":
                        row["devices"][0]["native_fields"].update(
                            field114_byte=mode, flags_uint32=end if peer.saves else 0x04000006)
                peer.mutate = flags
                if valid:
                    self.assertEqual(self.prepare(peer).fields["flags_uint32"], end)
                else:
                    with self.assertRaises(ValueError):
                        self.prepare(peer)
                self.assertEqual(len(peer.saves), 1)

    def test_requires_explicit_absolute_copy_and_no_dry_run(self):
        peer = Fixture(self.path)
        for options in ({"isolated_copy": None}, {"isolated_copy": self.path.name},
                        {"isolated_copy": self.path.with_name("other.MCP")}, {"dry_run": True}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.prepare(peer, **options)
        peer.report["dry_run"] = True
        with self.assertRaises(ValueError):
            self.prepare(peer)
        self.assertFalse(peer.saves)
    def test_dirty_or_drifted_or_nonempty_preimage_never_saves(self):
        for kind, changes in (("data-flush", dict(module_dirty=1)),
                              ("device-catalog", dict(native_device_document_dirty_int32=1)),
                              ("device-s7plus-plan", dict(storage_sha256="0"*64)),
                              ("device-s7plus-plan", dict(configuration_sha256="0"*64)),
                              ("device-s7plus-plan", dict(host_location={"frontend_present": False})),
                              ("device-s7plus-plan", dict(channels_before_count=1))):
            peer = Fixture(self.path)
            peer.mutate = lambda phase, key, obj: obj.update(changes) if key == kind else None
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.prepare(peer)
            self.assertFalse(peer.saves)
        peer = Fixture(self.path)
        peer.config = payload(indices=(0,))
        with self.assertRaises(ValueError):
            self.prepare(peer)
        self.assertFalse(peer.saves)

    def test_unverified_or_unreleased_save_fails_without_replay(self):
        for kind, changes in (("flush", dict(saved_empty_s7plus_frontend_released=False)),
                              ("flush", dict(complete_native_save_postimage_verified=False)),
                              ("root", dict(native_save_return_verified=False)), ("root", dict(root_modified=1)),
                              ("root", dict(sha256_after="a"*64)),
                              ("device-s7plus-plan", dict(host_location={"frontend_present": True}))):
            peer = Fixture(self.path)
            peer.mutate = lambda phase, key, obj: obj.update(changes) if key == kind else None
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.prepare(peer)
            self.assertEqual(len(peer.saves), 1)
            self.assertFalse(peer.report["stages"]["prepare_empty_g2"]["verified"])

    def test_no_other_tlv_tree_variable_or_device_changes(self):
        for config in (payload(cache=b"AGLINK\0\0different"), payload(cache=b"\0", tree=symbol_tree(note="new")),
                       payload(cache=b"\0").replace(b"opaque-7", b"modified")):
            peer = Fixture(self.path)
            peer.saved_config = config
            with self.assertRaises(ValueError):
                self.prepare(peer)
            self.assertEqual(len(peer.saves), 1)
        for key in ("data", "device"):
            peer = Fixture(self.path)

            def mutate(phase, kind, row):
                if phase == "prepare_after" and kind.startswith(key):
                    if key == "device":
                        row["devices"][0]["native_fields"]["unexpected"] = 1
                    else:
                        row["records"][0]["name"] = "变化"
            peer.mutate = mutate
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.prepare(peer)
            self.assertEqual(len(peer.saves), 1)


class PrepareCliTests(unittest.TestCase):
    def setUp(self):
        case = self.case = harness.SyncTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.flag = ["--prepare-empty-g2", str(case.project)]
        case.queue.config = payload()
        self.released = False

    def test_pro_only_and_no_read_only_preparation(self):
        case = self.case
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            harness.online.main(["sync", "--project", "example.MCS", "--connection", "conn",
                                 "--out-dir", str(case.output), *self.flag])
        result = case.invoke(*self.flag, "--dry-run", success=False)
        self.assertIn("--prepare-empty-g2", result["errors"][0])
        self.assertFalse(case.queue.calls)

    def invoke(self, *, release):
        case = self.case
        queue = case.queue
        original = queue.before

        def before(action):
            row = original(action)
            if row.get("status") == "driver_probed":
                row.update(ok=True, configuration_sha256=sha256(queue.config).hexdigest(),
                           channels_before_count=0, variables_before_count=len(queue.variables()),
                           host_location={"frontend_present": not self.released})
            return row

        def save(path, *, output):
            if queue.existing:
                return save_receipt(path, output=output)
            receipt = save_receipt(path, output=b"prepared", dirty=0)
            queue.config = payload(cache=b"\0")
            self.released = release
            flush = receipt["direct_action_results"][0]["result"]["actions"][1]["flush"]
            flush["saved_empty_s7plus_frontend_released"] = release
            return receipt

        with patch.object(queue, "before", before), patch.object(harness, "save_receipt", save):
            return case.invoke(*self.flag, success=release)

    def test_cli_prepares_once_before_planning_and_import(self):
        report = self.invoke(release=True)
        self.assertTrue(report["stages"]["prepare_empty_g2"]["verified"])
        phases = [item["phase"] for item in report["requests"]]
        self.assertEqual(phases.count("prepare_save"), 1)
        self.assertLess(phases.index("prepare_save"), phases.index("plan"))
        self.assertTrue(report["stages"]["root85"]["native_check_passed"])
        self.assertEqual(report["stages"]["saved"]["bound_channels"], 1)

    def test_unverified_prepare_saved_without_import_or_replay(self):
        report = self.invoke(release=False)
        self.assertTrue(report["persistence_attempted"])
        self.assertEqual(report["last_request"]["phase"], "prepare_save")
        self.assertFalse(self.case.queue.existing)
        self.assertEqual(self.case.queue.calls.count("device-tree-flush"), 1)
