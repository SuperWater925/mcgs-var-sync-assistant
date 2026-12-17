import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from engine.core import watcher, rollback
from engine.core.watcher import ProjectWatcher
from engine.core.rollback import create_backup, restore_backup


class WatcherTests(unittest.TestCase):
    def test_custom_timing_and_late_ap_metadata_restart_quiet_time(self):
        times = iter([(0, 0, 10), (0.20, 1, 10), (0.40, 1, 10), (0.60, 1, 11),
                      (0.82, 1, 11), (1.10, 1, 11), (1.21, 1, 11)])
        clock, changes = Mock(), []
        dispatched = Event()
        target = ProjectWatcher("控制器.ap21", lambda: (changes.append(clock()), dispatched.set()),
                                debounce_seconds=0.6, poll_interval=0.2)
        self.assertEqual((target.debounce_seconds, target.poll_interval), (0.6, 0.2))
        target.poll_interval = 0.003

        def observe():
            now, stamp, project = next(times, (1.21, 1, 11))
            clock.return_value = now
            probe.return_value = SimpleNamespace(st_mtime_ns=project, st_size=7)
            return ((stamp, 20), (1, 1))

        probe = Mock()
        with (patch.object(watcher, "os", SimpleNamespace(stat=probe)),
              patch.object(target, "_sample", observe), patch.object(watcher, "monotonic", clock),
              patch.object(Path, "open", side_effect=AssertionError("content opened"))):
            target.start()
            try:
                self.assertTrue(dispatched.wait(2))
            finally:
                target.stop(wait=True)
        self.assertTrue(all(call.args[0] == Path("控制器.ap21") for call in probe.call_args_list))
        self.assertEqual(changes, [1.21])
        self.assertEqual(target.last_dispatch_ms, 1010)

    def test_watch_export_preflight_detects_metadata_change_and_missing_files(self):
        with TemporaryDirectory() as directory:
            project = Path(directory) / "设备.ap21"
            project.touch()
            (project.parent / "System").mkdir()
            plf = project.parent / "System/PEData.plf"
            with self.assertRaisesRegex(TimeoutError, "保存稳定"):
                watcher.wait_for_saved_project(project, timeout=0)
            plf.touch()
            checked = []

            def probe(path):
                checked.append(path)
                if len(checked) == 1:
                    plf.write_bytes(b"still saving")

            with patch.object(watcher, "_check_read_sharing", side_effect=probe):
                watcher.wait_for_saved_project(project, retry=0.001)
            self.assertEqual(checked, [project, plf] * 3)

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_watch_export_preflight_waits_for_exclusive_writer(self):
        import ctypes as ct
        from ctypes import wintypes as wt
        api = ct.WinDLL("kernel32", use_last_error=True)
        api.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
        api.CreateFileW.restype = wt.HANDLE
        api.CloseHandle.argtypes = [wt.HANDLE]
        with TemporaryDirectory() as directory:
            project = Path(directory) / "控制器.ap21"
            project.touch()
            (project.parent / "System").mkdir()
            plf = project.parent / "System/PEData.plf"
            plf.touch()
            for path in (project, plf):
                handle = api.CreateFileW(str(path), 0x40000000, 0, None, 3, 0x80, None)
                self.assertNotEqual(handle, wt.HANDLE(-1).value)
                try:
                    with self.assertRaisesRegex(TimeoutError, "写入锁"):
                        watcher.wait_for_saved_project(project, timeout=0.03, retry=0.005)
                finally:
                    api.CloseHandle(handle)
                watcher.wait_for_saved_project(project, timeout=0)

    def test_only_two_metadata_probes_and_no_io(self):
        project = Path("只读工程") / "生产线.ap21"
        paths = [project.parent / "System" / name for name in ("PEData.plf", "PEData.idx")]
        stat = Mock(side_effect=[SimpleNamespace(st_mtime_ns=1234567890123, st_size=27),
                                 FileNotFoundError()])
        forbidden = AssertionError("Watcher opened content or enumerated directories")
        with (patch.object(watcher, "os", SimpleNamespace(stat=stat)),
              patch("builtins.open", side_effect=forbidden),
              patch.object(Path, "open", side_effect=forbidden),
              patch("os.scandir", side_effect=forbidden),
              patch("os.walk", side_effect=forbidden)):
            target = ProjectWatcher(project, lambda: None)
            self.assertEqual(target._sample(), ((1234567890123, 27), None))
        self.assertEqual([call.args[0] for call in stat.call_args_list], paths)
        self.assertEqual(ProjectWatcher(project.parent, lambda: None).targets, tuple(paths))

    def test_burst_restarts_two_second_debounce(self):
        # Virtual clock advances through the save burst, independent of OS timing.
        schedule = iter([
            (0.0,  13, 4),     # baseline
            (0.1,  14, 4),     # mtime only
            (2.0,  14, 9),     # same mtime, size changed
            (2.1,  14, 9),     # first deadline has expired
            (3.99, 14, 9),
            (4.0,  14, 9),
        ])
        clock = Mock()

        def observe():
            clock.return_value, stamp, size = next(schedule, (4.0, 14, 9))
            return ((stamp, size), None)

        dispatched = Event()
        starts = []

        def sync():
            starts.append(clock())
            dispatched.set()

        target = ProjectWatcher("a.ap20", sync, debounce_seconds=2.0, poll_interval=0.005)
        self.assertEqual(target.debounce_seconds, 2)
        with patch.object(target, "_sample", observe), patch.object(watcher, "monotonic", clock):
            target.start()
            try:
                self.assertTrue(dispatched.wait(3))
            finally:
                target.stop(wait=True)
        self.assertEqual(starts, [4.0])

    def test_busy_sync_queues_exactly_one_rerun(self):
        entered, release, observed, complete = Event(), Event(), Event(), Event()
        calls = []
        samples = 0

        def observe():
            nonlocal samples
            samples += 1
            if samples == 1:
                return (None, None)
            if not entered.is_set():
                return (None, (1, 1))
            if samples >= 12:
                observed.set()
            return (None, (min(samples, 10), 1))

        def sync():
            calls.append(release.is_set())
            if len(calls) == 1:
                entered.set()
                release.wait(5)
            else:
                complete.set()

        target = ProjectWatcher("a.ap21", sync, debounce_seconds=0, poll_interval=0.005)
        with patch.object(target, "_sample", observe):
            target.start()
            try:
                self.assertTrue(observed.wait(3))
                self.assertEqual(calls, [False])
                release.set()
                self.assertTrue(complete.wait(3))
            finally:
                release.set()
                target.stop(wait=True)
        self.assertEqual(calls, [False, True])
        self.assertFalse(target.running)

    def test_stat_and_sync_errors_recover(self):
        errors, finished = [], Event()
        failed = Event()
        states = iter([None, PermissionError("locked"), PermissionError("locked"), (1, 1)])

        def observe():
            stamp = next(states, (2 if failed.is_set() else 1, 1))
            if isinstance(stamp, Exception):
                raise stamp
            return (None, stamp)

        def sync():
            if not failed.is_set():
                failed.set()
                raise RuntimeError("collector failed")
            finished.set()

        target = ProjectWatcher("a.ap21", sync, debounce_seconds=0, poll_interval=0.005,
                                on_error=errors.append)
        with patch.object(target, "_sample", observe):
            target.start()
            try:
                self.assertTrue(finished.wait(3))
            finally:
                target.stop(wait=True)
        self.assertEqual([type(error) for error in errors], [PermissionError, RuntimeError])

    def test_stop_cancels_pending_deadline_and_allows_restart(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as temp:
            folder = Path(temp) / "System"
            folder.mkdir()
            marker = folder / "PEData.idx"
            sync = Mock()
            target = ProjectWatcher(temp, sync, debounce_seconds=30, poll_interval=0.005)
            changed = Event()
            sample = target._sample

            def observe():
                result = sample()
                if result[1] is not None:
                    changed.set()
                return result

            with patch.object(target, "_sample", observe):
                target.start()
                try:
                    target.start()
                    marker.touch()
                    self.assertTrue(changed.wait(3))
                finally:
                    target.stop(wait=True)
            target.start()
            target.stop(wait=True)
            sync.assert_not_called()

    def test_bad_intervals(self):
        for option in ({"poll_interval": 0}, {"debounce_seconds": -1}, {"poll_interval": float("nan")}):
            with self.subTest(option=option), self.assertRaises(ValueError):
                ProjectWatcher("a.ap21", lambda: None, **option)


class RollbackTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "测试.MCS"
        self.bak = self.root / "测试.MCS.bak"
        self.snapshots = self.root / "snapshots"
        self.project.write_bytes(b"before")
        self.bak.write_bytes(b"before-bak")

    def test_snapshot_folder_can_move_with_sidecar(self):
        snapshot = create_backup(self.project, self.snapshots)
        moved = self.snapshots.rename(self.root / "Moved.档案")
        self.project.write_bytes(b"changed")
        self.bak.write_bytes(b"edited backup")
        restore_backup(moved / snapshot["backup_id"] / "manifest.json", expected_source=self.project)
        self.assertEqual(self.project.read_bytes(), b"before")
        self.assertEqual(self.bak.read_bytes(), b"before-bak")

    def test_copy_hashes_manifest_and_restore_project_last(self):
        backup = create_backup(self.project, self.snapshots)
        manifest = Path(backup["manifest_path"])
        from engine.core.rollback import read_manifest
        self.assertEqual(read_manifest(manifest), backup)
        self.assertFalse(Path(json.loads(manifest.read_bytes())["backup_path"]).is_absolute())
        self.assertEqual(backup["source_sha256"], hashlib.sha256(b"before").hexdigest())
        self.assertEqual(backup["bak_sha256"], hashlib.sha256(b"before-bak").hexdigest())
        self.project.write_bytes(b"after")
        self.bak.write_bytes(b"after-bak")
        self.assertEqual(Path(backup["backup_path"]).read_bytes(), b"before")
        self.assertEqual(Path(backup["bak_path"]).read_bytes(), b"before-bak")

        with patch.object(rollback.os, "replace", wraps=os.replace) as swap:
            result = restore_backup(manifest, expected_source=self.project)
        self.assertEqual([call.args[1] for call in swap.call_args_list], [self.bak, self.project])
        for call in swap.call_args_list:
            self.assertEqual(call.args[0].parent.parent, self.project.parent)
        self.assertEqual(self.project.read_bytes(), b"before")
        self.assertEqual(self.bak.read_bytes(), b"before-bak")
        self.assertEqual(result["restored_path"], str(self.project))
        self.assertEqual(result["sha256"], backup["source_sha256"])
        self.assertEqual(result["backup_id"], backup["backup_id"])

    def test_missing_project_can_be_restored_without_touching_later_bak(self):
        self.bak.unlink()
        backup = create_backup(self.project, self.snapshots)
        self.assertIsNone(backup["bak_path"])
        self.project.unlink()
        self.bak.write_bytes(b"new-independent-backup")
        restore_backup(backup["manifest_path"], expected_source=self.project)
        self.assertEqual(self.project.read_bytes(), b"before")
        self.assertEqual(self.bak.read_bytes(), b"new-independent-backup")

    def test_corrupt_payload_never_swaps_either_file(self):
        for field in ("backup_path", "bak_path"):
            with self.subTest(field=field):
                backup = create_backup(self.project, self.snapshots)
                Path(backup[field]).write_bytes(b"bad")
                with patch.object(rollback.os, "replace") as swap, self.assertRaisesRegex(ValueError, "SHA"):
                    restore_backup(backup["manifest_path"], expected_source=self.project)
                swap.assert_not_called()
        self.assertEqual(self.project.read_bytes(), b"before")
        self.assertEqual(self.bak.read_bytes(), b"before-bak")

    def test_failure_on_main_replace_undoes_bak(self):
        backup = create_backup(self.project, self.snapshots)
        self.project.write_bytes(b"after")
        replace = os.replace

        def fail_main(source, dest):
            if dest == self.project:
                raise PermissionError("project locked")
            replace(source, dest)

        for existing in (True, False):
            with self.subTest(existing=existing):
                if existing:
                    self.bak.write_bytes(b"after-bak")
                else:
                    self.bak.unlink()
                with patch.object(rollback.os, "replace", fail_main), self.assertRaises(PermissionError):
                    restore_backup(backup["manifest_path"], expected_source=self.project)
                self.assertEqual(self.project.read_bytes(), b"after")
                self.assertEqual(self.bak.exists(), existing)
                if existing:
                    self.assertEqual(self.bak.read_bytes(), b"after-bak")
        self.assertEqual(list(self.root.glob(".restore-*")), [])

    def test_target_binding_and_backup_identity(self):
        backup = create_backup(self.project, self.snapshots, backup_id="snapshot_1")
        with self.assertRaises(FileExistsError):
            create_backup(self.project, self.snapshots, backup_id="snapshot_1")
        with self.assertRaises(ValueError):
            create_backup(self.project, self.snapshots, backup_id="../escape")
        manifest = Path(backup["manifest_path"])
        with self.assertRaises(ValueError):
            restore_backup(manifest, expected_source=self.root / "another.MCS")
        backup["bak_path"] = str(self.project)
        manifest.write_text(json.dumps(backup), encoding="utf-8")
        with self.assertRaises(ValueError):
            restore_backup(manifest, expected_source=self.project)

    def test_during_backup_modified_input_does_not_publish(self):
        copy = rollback._copy_checked

        def concurrent_save(source, target, digest):
            copy(source, target, digest)
            if source == self.project:
                self.project.write_bytes(b"a much longer update")

        with patch.object(rollback, "_copy_checked", concurrent_save), self.assertRaises(RuntimeError):
            create_backup(self.project, self.snapshots)
        self.assertEqual(list(self.snapshots.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
