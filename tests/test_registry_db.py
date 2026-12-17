"""Exercise the SQLite ledger on disk, with independent reads and worker threads."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from engine.core.registry_db import RegistryDB
from engine.core.rollback import create_backup
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem, SyncPlan


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "台账" / "registry.sqlite3"
        self.db = RegistryDB(self.path)
        self.addCleanup(lambda: self.db.close())
        self.binding = self.db.save_binding(BindingConfig(
            binding_id="b1", name="工艺 '一区'", plc_project_path="测试.ap21",
            plc_cpu="PLC_1", plc_filter={"db": ["DB_工艺", "负载"]}, hmi_project_path="测试.MCS",
        ))
        self.tag = CanonicalTagIR(
            canonical_key="tia::DB_工艺.Temp", symbolic_path="DB_工艺.Temp",
            symbol_parts=["DB_工艺", "Temp"], canonical_type="Float32",
            db_bit_offset=16, member_order=2, hmi_channel_path="DB_工艺.Temp",
            hmi_var_id=18, hmi_var_name="温度", mcgs_kind=2,
            comment="设定 <1000", comments_by_locale={"zh-CN": "设定 <1000"},
        )
        self.block = dict(collection="db", block_name="工艺", modified_utc="2026-01-01T00:00:00Z",
                          xml_rel_path="db/工艺.xml", xml_sha256="f" * 64)

    def _planned(self, status="pending_confirmation"):
        plan = SyncPlan(binding_id="b1", items=[
            DiffItem(item_id="d1", execution_tier="auto_apply", new_tag=self.tag),
            DiffItem(item_id="d2", action=DiffAction.DELETE, old_tag=self.tag,
                     requires_reference_check=True),
        ])
        self.db.begin_run(self.binding, plan.run_id, "manual")
        self.assertEqual(self.db.get_run("b1", plan.run_id)["status"], "scanning")
        self.db.save_plan(plan, status, "a" * 64)
        return plan

    def _backup(self):
        source = self.root / "模拟.json"
        source.write_text("[]", encoding="utf-8")
        info = create_backup(source, self.root / "backups")
        self.db.add_backup("b1", info, [self.tag])
        return info

    def test_schema_and_binding_round_trip(self):
        with closing(sqlite3.connect(self.path)) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"schema_version", "project_bindings", "tag_mappings", "sync_runs",
                             "block_cache", "backups", "ui_events"} <= tables)
            self.assertEqual(conn.execute("SELECT version FROM schema_version").fetchall(), [(1,)])
        self.assertEqual(self.db.list_bindings(), [self.binding])
        changed = self.db.save_binding(replace(self.binding, sync_policy="option_b",
                                              s7plus_direction_policy="tia", name="新的名称"))
        self.assertEqual(changed.created_at, self.binding.created_at)
        self.db.set_watch("b1", True)
        self.db.close()
        self.db = RegistryDB(self.path)
        [saved] = self.db.list_bindings()
        self.assertIs(saved.auto_watch_enabled, True)
        self.assertEqual(saved.sync_policy, "option_b")
        self.assertEqual(saved.s7plus_direction_policy, "tia")
        self.assertEqual(saved.name, "新的名称")
        self.assertEqual(saved.plc_filter, self.binding.plc_filter)

    def test_unsupported_schema_is_rejected(self):
        another = self.root / "unknown.db"
        with closing(sqlite3.connect(another)) as conn:
            conn.executescript("CREATE TABLE schema_version(version INTEGER PRIMARY KEY);"
                               "INSERT INTO schema_version VALUES(100);")
        before = another.read_bytes()
        with self.assertRaises(ValueError):
            RegistryDB(another)
        self.assertEqual(another.read_bytes(), before)

    def test_nested_savepoints_and_outer_rollback(self):
        with self.db.transaction():
            self.db.set_watch("b1", True)
            with self.assertRaises(sqlite3.IntegrityError), self.db.transaction():
                self.db.save_mappings("b1", [self.tag])
                self.db.add_event("missing", None, "watch_error", "错误", "外键测试")
            self.assertEqual(self.db.list_mappings("b1"), [])
            self.db.replace_blocks("b1", [self.block])
        self.assertTrue(self.db.get_binding("b1").auto_watch_enabled)
        with self.assertRaises(RuntimeError), self.db.transaction():
            self.db.replace_blocks("b1", [])
            self.db.set_watch("b1", False)
            raise RuntimeError("abort outer")
        self.assertTrue(self.db.get_binding("b1").auto_watch_enabled)
        self.assertEqual(len(self.db.list_blocks("b1")), 1)

    def test_mapping_casefolded_crud_and_alias_locks(self):
        second = replace(self.tag, canonical_key="tia::DB_工艺.Power", hmi_var_name="Power", hmi_var_id=19)
        self.db.save_mappings("b1", [self.tag, second])
        renamed = replace(self.tag, canonical_key=self.tag.canonical_key.upper())
        self.db.save_mappings("b1", [renamed])
        self.assertEqual(len(self.db.list_mappings("b1")), 2)
        plan = self._planned()
        for invalid in ("", " "):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.db.set_alias("b1", self.tag.canonical_key, invalid)
        self.db.assert_current("b1", plan.run_id)
        self.db.set_alias("b1", self.tag.canonical_key, "pOwEr")
        self.assertIn("pOwEr", {t.hmi_var_name for t in self.db.list_mappings("b1")})
        self.db.set_alias("b1", self.tag.canonical_key, "自定义温度" * 10)
        with self.assertRaises(ValueError):
            self.db.assert_current("b1", plan.run_id)
        self.db.delete_mapping("b1", second.canonical_key.upper())
        [locked] = self.db.list_mappings("b1")
        self.assertEqual(locked, replace(renamed, hmi_var_name="自定义温度" * 10, alias_locked=True))
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute("SELECT alias_locked,hmi_var_name,hmi_var_id,content_hash,status "
                               "FROM tag_mappings WHERE binding_id='b1'").fetchone()
        self.assertEqual(row, (1, "自定义温度" * 10, 18, self.tag.content_hash, "synced"))
        self.db.set_alias("b1", self.tag.canonical_key, "工程温度", locked=False)
        self.assertFalse(self.db.list_mappings("b1")[0].alias_locked)
        self.db.save_mappings("b1", [second], replace_all=True)
        self.assertEqual(self.db.list_mappings("b1"), [second])

    def test_block_replacement_is_atomic(self):
        udt = dict(self.block, collection="types", xml_rel_path="types/工艺.xml")
        self.db.replace_blocks("b1", [udt, self.block])
        before = self.db.list_blocks("b1")
        self.assertEqual([row["collection"] for row in before], ["db", "types"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.replace_blocks("b1", [udt, udt])
        self.assertEqual(self.db.list_blocks("b1"), before)
        self.db.replace_blocks("b1", [dict(self.block, xml_sha256="0" * 64)])
        [after] = self.db.list_blocks("b1")
        self.assertEqual(after["xml_sha256"], "0" * 64)
        self.assertTrue(after["updated_at"])

    def test_run_progress_private_and_public_plan(self):
        plan = self._planned()
        backup = self._backup()
        run = self.db.get_run("b1", plan.run_id)
        self.assertEqual(run["plan"], plan)
        self.assertEqual(run["status"], "pending_confirmation")
        self.assertEqual(run["applied_ids"], set())
        self.db.record_apply(plan.run_id, "partial", {"d1"}, backup["backup_id"], "b" * 64)
        partial = self.db.get_run("b1", plan.run_id)
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["applied_ids"], {"d1"})
        self.db.record_apply(plan.run_id, "applied", {"d2", "d1"}, None, "c" * 64)
        [public] = self.db.list_runs("b1")
        self.assertEqual(public["plan"], plan.public_dict())
        self.assertEqual(public["summary"], plan.summary)
        self.assertNotIn("snapshot_sha256", public)
        self.assertEqual(public["status"], "applied")
        self.assertEqual(public["backup_id"], backup["backup_id"])
        self.assertEqual(public["applied_ids"], ["d1", "d2"])
        self.assertTrue(public["finished_at"])
        self.assertEqual(self.db.get_run("b1", plan.run_id)["snapshot_sha256"], "c" * 64)

    def test_new_scan_supersedes_pending_run_and_records_failure(self):
        old = self._planned("planned")
        self.db.begin_run(self.binding, "next", "watch")
        with self.assertRaises(ValueError):
            self.db.save_plan(old, "pending_confirmation", "d" * 64)
        with self.assertRaises(ValueError):
            self.db.record_apply(old.run_id, "applied", {"d1"}, None, "e" * 64)
        self.db.fail_run("b1", "next", RuntimeError("未连接"))
        failed, previous = self.db.list_runs("b1")
        self.assertEqual(previous["status"], "superseded")
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_message"], "未连接")
        self.assertIsNone(failed["plan"])
        self.assertTrue(failed["finished_at"])
        with self.assertRaises(KeyError):
            self.db.get_run("other", "next")

    def test_backup_keeps_full_baseline_and_restore_invalidates_plan(self):
        info = self._backup()
        key = info["backup_id"]
        plan = self._planned()
        with self.assertRaises(KeyError):
            self.db.get_backup("other", key)
        record = self.db.get_backup("b1", key)
        self.assertEqual(json.loads(record["baseline_json"]), [self.tag.to_dict()])
        self.assertEqual(record["manifest_path"], info["manifest_path"])
        self.assertIsNone(record["restored_at"])
        with self.assertRaises(KeyError):
            self.db.mark_restored("b1", "unknown")
        self.db.assert_current("b1", plan.run_id)
        self.db.mark_restored("b1", key)
        [public] = self.db.list_backups("b1")
        self.assertTrue(public["restored_at"])
        self.assertNotIn("baseline_json", public)
        with self.assertRaises(ValueError):
            self.db.assert_current("b1", plan.run_id)

    def test_concurrent_event_writers_and_cursor(self):
        def add(i):
            return self.db.add_event("b1", None, "watch_error", "监听异常", f"message-{i}")

        with ThreadPoolExecutor(max_workers=6) as pool:
            inserted = list(pool.map(add, range(36)))
        events = self.db.list_events()
        self.assertEqual(len(set(inserted)), 36)
        self.assertEqual([e["id"] for e in events], sorted(inserted))
        self.assertEqual({e["message"] for e in events}, {f"message-{i}" for i in range(36)})
        self.assertEqual(self.db.list_events(since_id=events[15]["id"]), events[16:])
        self.assertEqual(self.db.list_events(events[-1]["id"]), [])

    def test_event_reader_never_sees_aborted_update(self):
        started = Event()

        def read():
            started.set()
            return self.db.list_events()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaises(RuntimeError), self.db.transaction():
                self.db.add_event("b1", None, "auto_synced", "同步", "尚未提交")
                with closing(sqlite3.connect(self.path)) as independent:
                    self.assertEqual(independent.execute("SELECT * FROM ui_events").fetchall(), [])
                result = pool.submit(read)
                self.assertTrue(started.wait(3))
                raise RuntimeError("abort apply")
            self.assertEqual(result.result(timeout=3), [])

    def test_delete_cascades_within_binding_and_preserves_cursor(self):
        plan = self._planned()
        self._backup()
        self.db.save_mappings("b1", [self.tag])
        self.db.replace_blocks("b1", [self.block])
        cursor = self.db.add_event("b1", plan.run_id, "confirm_required", "计划", "待确认")
        self.db.save_binding(replace(self.binding, binding_id="b2"))
        self.db.save_mappings("b2", [self.tag])
        self.db.delete_binding("b1")
        for read in (self.db.list_mappings, self.db.list_runs, self.db.list_blocks, self.db.list_backups):
            self.assertEqual(read("b1"), [])
        self.assertEqual(self.db.list_events(), [])
        self.assertEqual(self.db.list_mappings("b2"), [self.tag])
        next_id = self.db.add_event("b2", None, "watch_error", "错误", "测试")
        self.assertGreater(next_id, cursor)
        with self.assertRaises(KeyError):
            self.db.delete_binding("b1")
        with self.assertRaises(KeyError):
            self.db.get_binding("b1")


if __name__ == "__main__":
    unittest.main()
