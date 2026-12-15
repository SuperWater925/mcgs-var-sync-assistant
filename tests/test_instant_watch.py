"""Tests on disposable files, with no PLC or HMI application required."""
from collections import Counter
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from engine.core import rollback, watcher


class InstantWatchTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.project = self.root / "演示.ap21"
        self.project.touch()
        system = self.root / "System"
        system.mkdir()
        self.pe = system / "PEData.plf"
        self.pe.touch()
        self.dispatched = Event()
        self.times = []

    def monitor(self, **options):
        def record():
            self.times.append(monotonic())
            self.dispatched.set()

        target = watcher.ProjectWatcher(self.project, record, **options).start()
        self.addCleanup(target.stop, wait=True)
        return target

    def test_default_and_unrelated_files(self):
        target = self.monitor()
        self.assertEqual((target.debounce_seconds, target.poll_interval), (0.12, 0.04))
        (self.pe.parent / "PEData.tmp").write_bytes(b"noise")
        self.project.write_bytes(b"alone")
        self.assertFalse(self.dispatched.wait(0.2))
        self.pe.write_bytes(b"saved")
        self.assertTrue(self.dispatched.wait(2))
        self.assertEqual(len(self.times), 1)
        self.assertGreaterEqual(target.last_dispatch_ms, 120)

    @unittest.skipUnless(os.name == "nt", "ReadDirectoryChangesW")
    def test_kernel_wakes_independently_of_polling_and_resets_quiet_period(self):
        target = self.monitor(poll_interval=5)
        self.assertEqual(target.backend, "ReadDirectoryChangesW")
        self.pe.write_bytes(b"save")
        sleep(0.04)
        start = monotonic()
        self.project.write_bytes(b"final")
        self.assertTrue(self.dispatched.wait(0.8))
        self.assertGreaterEqual(self.times[0] - start, 0.119)
        target.stop(wait=True)
        self.assertFalse(target.running)
        self.assertEqual(target.backend, "polling")
        target.start()
        self.dispatched.clear()
        (self.pe.parent / "PEData.idx").touch()
        self.assertTrue(self.dispatched.wait(0.8))
        self.assertEqual(len(self.times), 2)

    def test_unavailable_directory_notify_falls_back(self):
        with patch.object(watcher, "_DirectoryFeed", side_effect=OSError("unsupported")):
            target = self.monitor()
            self.assertEqual(target.backend, "polling")
            self.pe.write_bytes(b"save")
            self.assertTrue(self.dispatched.wait(2))

    def test_busy_callback_coalesces_real_filesystem_notifications(self):
        started, release, finished = Event(), Event(), Event()

        def record():
            self.times.append(monotonic())
            if len(self.times) == 1:
                started.set()
                release.wait(3)
            else:
                finished.set()

        target = watcher.ProjectWatcher(self.project, record, debounce_seconds=0.06).start()
        try:
            self.pe.write_bytes(b"1")
            self.assertTrue(started.wait(2))
            for count in range(2, 7):
                self.pe.write_bytes(b"2" * count)
            self.assertFalse(finished.wait(0.2))
            release.set()
            self.assertTrue(finished.wait(2))
            sleep(0.15)
            self.assertEqual(len(self.times), 2)
        finally:
            release.set()
            target.stop(wait=True)

    @unittest.skipUnless(os.name == "nt", "ReadDirectoryChangesW")
    def test_notify_lost_mid_wait_still_observes_save(self):
        with patch.object(watcher._DirectoryFeed, "wait", side_effect=OSError("removed")):
            target = self.monitor()
            self.pe.write_bytes(b"save")
            self.assertTrue(self.dispatched.wait(2))
            self.assertEqual(target.backend, "polling")

    def test_stream_snapshot_single_source_read_and_independent_verification(self):
        mcs = self.root / "屏.MCS"
        bak = self.root / "屏.MCS.bak"
        files = {mcs: b"abc" * 400_000 + b"end", bak: b""}
        for path, contents in files.items():
            path.write_bytes(contents)
        reads = Counter()
        original_open = Path.open

        def observe(path, mode="r", *args, **kwargs):
            if mode == "rb":
                reads[path.name] += 1
            return original_open(path, mode, *args, **kwargs)

        with patch.object(Path, "open", observe):
            record = rollback.create_backup(mcs, self.root / "快照")
        for path in (mcs, bak):
            self.assertEqual(reads[path.name], 1)
            self.assertEqual(reads[path.name.replace("屏", "original")], 1)
        self.assertEqual(record["source_sha256"], sha256(files[mcs]).hexdigest())
        self.assertEqual(record["bak_sha256"], sha256(files[bak]).hexdigest())
        mcs.write_bytes(b"changed")
        bak.write_bytes(b"changed")
        rollback.restore_backup(record["manifest_path"])
        self.assertEqual({p: p.read_bytes() for p in files}, files)

    def test_corrupt_stage_never_publishes(self):
        mcp = self.root / "屏.MCP"
        mcp.write_bytes(b"preimage")
        snapshots = self.root / "快照"
        digest = rollback._sha256

        def corrupt(path):
            if path.name == "original.MCP":
                path.write_bytes(b"corrupted")
            return digest(path)

        with patch.object(rollback, "_sha256", corrupt), self.assertRaisesRegex(ValueError, "SHA-256"):
            rollback.create_backup(mcp, snapshots)
        self.assertEqual(list(snapshots.iterdir()), [])
        self.assertEqual(mcp.read_bytes(), b"preimage")
