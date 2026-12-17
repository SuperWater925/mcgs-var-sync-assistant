"""Exercise snapshot and publication guards with disposable local files only."""
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from engine.adapters.hmi import mcgs_pro_bridge as pro, mcgs_stu_bridge as stu
from engine.core.rollback import create_backup, restore_backup


BRIDGES = ((".MCS", stu), (".MCP", pro))
BEFORE = b"project at scan"
OLDER = b"editor backup from a prior save"
AFTER = b"published candidate"


class SidecarRotationTests(unittest.TestCase):
    def snapshot(self, suffix, present):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        project = root / "中文 工程" / ("示例工程" + suffix)
        project.parent.mkdir()
        project.write_bytes(BEFORE)
        sidecar = Path(str(project) + ".bak")
        if present:
            # Windows editors can create a differently cased extension.
            name = project.stem + suffix.lower() + ".BAK" if os.name == "nt" else sidecar.name
            project.with_name(name).write_bytes(OLDER)
        project.with_suffix(".bak").write_bytes(b"unrelated")
        Path(str(project) + ".user.bak").write_bytes(b"preferences")
        record = create_backup(project, root / "独立 快照")
        self.assertEqual(record["source_sha256"], sha256(BEFORE).hexdigest())
        from engine.core.rollback import read_manifest
        self.assertEqual(read_manifest(record["manifest_path"]), record)
        self.assertEqual(json.loads(Path(record["manifest_path"]).read_bytes())["manifest_path"], "manifest.json")
        self.assertEqual(Path(record["backup_path"]).name, "original" + suffix)
        if present:
            payload = Path(record["bak_path"])
            self.assertEqual(payload, Path(record["backup_path"] + ".bak"))
            self.assertFalse(payload.samefile(sidecar))
            self.assertEqual(payload.read_bytes(), OLDER)
            self.assertEqual(record["bak_sha256"], sha256(OLDER).hexdigest())
        else:
            self.assertIsNone(record["bak_path"])
            self.assertIsNone(record["bak_sha256"])
        return project, sidecar, record

    def publish(self, bridge, project, record):
        candidate = project.parent / ("候选" + project.suffix)
        candidate.write_bytes(AFTER)
        bridge._publish(project, candidate, record["source_sha256"], sha256(AFTER).hexdigest(), record)

    def test_offline_publish_and_restore_preserve_optional_and_unrelated_sidecars(self):
        for suffix, bridge in BRIDGES:
            for present in (True, False):
                with self.subTest(suffix=suffix, present=present):
                    project, sidecar, record = self.snapshot(suffix, present)
                    bridge._check_backup(project, record["source_sha256"], record)
                    self.publish(bridge, project, record)
                    self.assertEqual(project.read_bytes(), AFTER)
                    self.assertEqual(sidecar.read_bytes() if sidecar.exists() else None,
                                     OLDER if present else None)
                    restored = restore_backup(record["manifest_path"], expected_source=project)
                    self.assertEqual(restored["sha256"], record["source_sha256"])
                    self.assertEqual(project.read_bytes(), BEFORE)
                    self.assertEqual(sidecar.read_bytes() if sidecar.exists() else None,
                                     OLDER if present else None)
                    self.assertEqual(project.with_suffix(".bak").read_bytes(), b"unrelated")
                    self.assertEqual(Path(str(project) + ".user.bak").read_bytes(), b"preferences")

    def test_editor_rotation_to_pinned_project_only_permitted_online(self):
        for suffix, bridge in BRIDGES:
            for present in (True, False):
                with self.subTest(suffix=suffix, present=present):
                    project, sidecar, record = self.snapshot(suffix, present)
                    sidecar.write_bytes(BEFORE)
                    bridge._check_backup(project, record["source_sha256"], record, online=True)
                    with self.assertRaises(ValueError):
                        bridge._check_backup(project, record["source_sha256"], record)
                    with self.assertRaises(ValueError):
                        self.publish(bridge, project, record)
                    self.assertEqual(project.read_bytes(), BEFORE)
                    self.assertEqual(sidecar.read_bytes(), BEFORE)
                    # A later editor save must not redefine the independent snapshot.
                    project.write_bytes(AFTER)
                    restore_backup(record["manifest_path"], expected_source=project)
                    self.assertEqual(project.read_bytes(), BEFORE)
                    self.assertEqual(sidecar.read_bytes(), OLDER if present else BEFORE)

    def test_unknown_rotation_or_matching_but_changed_project_always_blocked(self):
        for suffix, bridge in BRIDGES:
            for present in (True, False):
                with self.subTest(suffix=suffix, present=present):
                    project, sidecar, record = self.snapshot(suffix, present)
                    sidecar.write_bytes(b"third-party update")
                    for online in (True, False):
                        with self.assertRaises(ValueError):
                            bridge._check_backup(project, record["source_sha256"], record, online=online)
                    project.write_bytes(sidecar.read_bytes())
                    with self.assertRaises(ValueError):
                        bridge._check_backup(project, record["source_sha256"], record, online=True)
                    self.assertEqual(sidecar.read_bytes(), b"third-party update")

    def test_stu_close_handoff_pins_observed_rotation_and_rechecks_lock(self):
        project, sidecar, record = self.snapshot(".MCS", True)
        candidate = project.with_name("发布.MCS")
        candidate.write_bytes(AFTER)
        sidecar.write_bytes(BEFORE)
        rotated = stu._check_backup(project, record["source_sha256"], record, online=True)
        self.assertTrue(rotated)
        args = (project, candidate, record["source_sha256"], sha256(AFTER).hexdigest(), record)
        # Even a known older image is not the image verified at handoff.
        sidecar.write_bytes(OLDER)
        with self.assertRaises(ValueError):
            stu._publish(*args, rotated_at_close=rotated)
        sidecar.write_bytes(BEFORE)
        lock = project.with_suffix(".ldb")
        lock.touch()
        with self.assertRaises(ValueError):
            stu._publish(*args, rotated_at_close=rotated)
        self.assertEqual(project.read_bytes(), BEFORE)
        lock.unlink()
        stu._publish(*args, rotated_at_close=rotated)
        self.assertEqual(project.read_bytes(), AFTER)
        self.assertEqual(sidecar.read_bytes(), BEFORE)
        restore_backup(record["manifest_path"], expected_source=project, expected_record=record,
                       expected_project_sha256=args[3], expected_bak_sha256=record["source_sha256"])
        self.assertEqual(project.read_bytes(), BEFORE)
        self.assertEqual(sidecar.read_bytes(), OLDER)

    def test_valid_editor_rotation_never_excuses_damaged_snapshot(self):
        for suffix, bridge in BRIDGES:
            for field in ("backup_path", "bak_path"):
                with self.subTest(suffix=suffix, field=field):
                    project, sidecar, record = self.snapshot(suffix, True)
                    sidecar.write_bytes(BEFORE)
                    Path(record[field]).write_bytes(b"corrupt")
                    with self.assertRaises(ValueError):
                        bridge._check_backup(project, record["source_sha256"], record, online=True)
                    with self.assertRaises(ValueError):
                        restore_backup(record["manifest_path"], expected_source=project)
                    self.assertEqual(project.read_bytes(), BEFORE)
                    self.assertEqual(sidecar.read_bytes(), BEFORE)

    def test_unlisted_backup_sidecar_blocks_even_a_known_live_rotation(self):
        for suffix, bridge in BRIDGES:
            with self.subTest(suffix=suffix):
                project, sidecar, record = self.snapshot(suffix, False)
                sidecar.write_bytes(BEFORE)
                Path(record["backup_path"] + ".bak").write_bytes(BEFORE)
                with self.assertRaises(ValueError):
                    bridge._check_backup(project, record["source_sha256"], record, online=True)
                with self.assertRaises(ValueError):
                    restore_backup(record["manifest_path"], expected_source=project)

    def test_ledger_extra_columns_allowed_but_both_live_hashes_are_pinned_on_restore(self):
        for suffix, bridge in BRIDGES:
            for present in (True, False):
                with self.subTest(suffix=suffix, present=present):
                    project, sidecar, record = self.snapshot(suffix, present)
                    self.publish(bridge, project, record)
                    row = dict(record, published_sha256=sha256(AFTER).hexdigest(), restored_at=None,
                               binding_id="test", baseline_json="[]")
                    options = dict(expected_source=project, expected_record=row,
                                   expected_project_sha256=row["published_sha256"],
                                   expected_bak_sha256=row["bak_sha256"])
                    sidecar.write_bytes(b"other save")
                    with self.assertRaises(ValueError):
                        restore_backup(row["manifest_path"], **options)
                    self.assertEqual(sidecar.read_bytes(), b"other save")
                    self.assertEqual(project.read_bytes(), AFTER)
                    if present:
                        sidecar.write_bytes(OLDER)
                    else:
                        sidecar.unlink()
                    project.write_bytes(b"unrelated publication")
                    with self.assertRaises(ValueError):
                        restore_backup(row["manifest_path"], **options)
                    self.assertEqual(project.read_bytes(), b"unrelated publication")
                    project.write_bytes(AFTER)
                    restore_backup(row["manifest_path"], **options)
                    self.assertEqual(project.read_bytes(), BEFORE)

    def test_snapshot_hardlinked_to_live_file_is_not_an_independent_copy(self):
        for suffix, bridge in BRIDGES:
            for field in ("backup_path", "bak_path"):
                with self.subTest(suffix=suffix, field=field):
                    project, sidecar, record = self.snapshot(suffix, True)
                    payload = Path(record[field])
                    payload.unlink()
                    payload.hardlink_to(project if field == "backup_path" else sidecar)
                    for online in (True, False):
                        with self.assertRaises(ValueError):
                            bridge._check_backup(project, record["source_sha256"], record, online=online)
                    self.assertEqual(project.read_bytes(), BEFORE)
                    self.assertEqual(sidecar.read_bytes(), OLDER)
