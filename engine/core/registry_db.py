"""SQLite ledger. One connection per engine, serialized short transactions and nested savepoints."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import threading

from engine.ir.models import BindingConfig, CanonicalTagIR, SyncPlan, encode, utc_now
from .errors import TiaCollectorError, user_message
from .execution import evidence, public_evidence

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY);
INSERT OR IGNORE INTO schema_version VALUES(1);
CREATE TABLE IF NOT EXISTS project_bindings(
 binding_id TEXT PRIMARY KEY, name TEXT NOT NULL, plc_platform TEXT, plc_project_path TEXT,
 plc_cpu TEXT, plc_filter_json TEXT, hmi_platform TEXT, hmi_project_path TEXT, hmi_device TEXT,
 sync_policy TEXT DEFAULT 'option_a', s7plus_direction_policy TEXT DEFAULT 'native',
 auto_watch_enabled INTEGER, created_at TEXT, updated_at TEXT, current_run_id TEXT
);
CREATE TABLE IF NOT EXISTS tag_mappings(
 binding_id TEXT REFERENCES project_bindings ON DELETE CASCADE, canonical_key TEXT, normalized_key TEXT,
 symbolic_path TEXT, hmi_channel_path TEXT, hmi_var_id INTEGER, hmi_var_name TEXT, alias_locked INTEGER,
 canonical_type TEXT, mcgs_kind INTEGER, access TEXT, comment TEXT, db_bit_offset INTEGER,
 member_order INTEGER, content_hash TEXT, last_synced_at TEXT, status TEXT, tag_json TEXT NOT NULL,
 PRIMARY KEY(binding_id, normalized_key)
);
CREATE TABLE IF NOT EXISTS pending_aliases(
 binding_id TEXT REFERENCES project_bindings ON DELETE CASCADE, normalized_key TEXT NOT NULL,
 canonical_key TEXT NOT NULL, symbolic_path TEXT NOT NULL, hmi_var_name TEXT NOT NULL,
 alias_locked INTEGER NOT NULL, PRIMARY KEY(binding_id, normalized_key)
);
CREATE TABLE IF NOT EXISTS block_cache(
 binding_id TEXT REFERENCES project_bindings ON DELETE CASCADE, collection TEXT, block_name TEXT,
 modified_utc TEXT, xml_rel_path TEXT, xml_sha256 TEXT, updated_at TEXT,
 PRIMARY KEY(binding_id, collection, block_name)
);
CREATE TABLE IF NOT EXISTS sync_runs(
 run_id TEXT PRIMARY KEY, binding_id TEXT REFERENCES project_bindings ON DELETE CASCADE,
 trigger TEXT, policy TEXT, status TEXT, summary_json TEXT, plan_json TEXT, backup_id TEXT,
 started_at TEXT, finished_at TEXT, error_message TEXT, applied_json TEXT DEFAULT '[]',
 snapshot_sha256 TEXT
);
CREATE INDEX IF NOT EXISTS run_binding ON sync_runs(binding_id,started_at);
CREATE TABLE IF NOT EXISTS backups(
 backup_id TEXT PRIMARY KEY, binding_id TEXT REFERENCES project_bindings ON DELETE CASCADE,
 source_path TEXT, backup_path TEXT, source_sha256 TEXT, bak_path TEXT, created_at TEXT,
 restored_at TEXT, manifest_path TEXT NOT NULL, baseline_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS backup_binding ON backups(binding_id,created_at);
CREATE TABLE IF NOT EXISTS ui_events(
 id INTEGER PRIMARY KEY AUTOINCREMENT, binding_id TEXT REFERENCES project_bindings ON DELETE CASCADE,
 run_id TEXT, kind TEXT, title TEXT, message TEXT, created_at TEXT
);
"""


class MappingSnapshot(list):
    """Iterate only synced identities. Pending names cannot stand in for an HMI baseline."""

    def __init__(self, mappings, pending=None):
        super().__init__(mappings)
        self.pending_aliases = pending or {}


class RegistryDB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, timeout=15, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        if (self._all("SELECT 1 FROM sqlite_master WHERE name='schema_version'")
                and self._all("SELECT * FROM schema_version") != [{"version": 1}]):
            self.close()
            raise ValueError("不支持的台账版本")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        # Backward-compatible v1 additions. BEGIN IMMEDIATE also serializes two
        # CLI processes opening the same old ledger for the first time.
        with self.transaction() as conn:
            for table, additions in {
                "project_bindings": {"hmi_mode": "TEXT NOT NULL DEFAULT 'auto'",
                                     "hmi_options_json": "TEXT NOT NULL DEFAULT '{}'",
                                     "hmi_driver": "TEXT NOT NULL DEFAULT 'auto'"},
                "sync_runs": {"error_code": "TEXT", "raw_root": "TEXT", "scan_context_json": "TEXT",
                              "resolved_cpu": "TEXT NOT NULL DEFAULT ''", "evidence_json": "TEXT"},
                "backups": {"bak_sha256": "TEXT", "published_sha256": "TEXT", "execution_mode": "TEXT",
                            "connection_sha256": "TEXT", "investigation_only": "INTEGER NOT NULL DEFAULT 0"},
                "ui_events": {"evidence_json": "TEXT"},
            }.items():
                columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                if table == "project_bindings":
                    legacy = ("hmi_mode='simulation'" if "hmi_mode" in columns else "1")
                for name, definition in additions.items():
                    if name not in columns:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            # Legacy failed publications were only marked archived. A missing
            # publication digest cannot establish a committed rollback source.
            conn.execute("""UPDATE backups SET investigation_only=1 WHERE execution_mode='archived'
                            AND (COALESCE(published_sha256,'')='' OR EXISTS (
                                SELECT 1 FROM sync_runs r WHERE r.backup_id=backups.backup_id
                                AND r.binding_id=backups.binding_id AND r.status='failed'))""")
            # An old watch never authorized a production write. Archive the
            # previous identities in place, retaining the audit history.
            for row in conn.execute(f"SELECT binding_id, name, auto_watch_enabled FROM project_bindings WHERE {legacy}").fetchall():
                bid = row["binding_id"]
                self.invalidate(bid)
                conn.execute("UPDATE tag_mappings SET status='archived' WHERE binding_id=?", (bid,))
                conn.execute("UPDATE backups SET execution_mode='archived' WHERE binding_id=?", (bid,))
                conn.execute("UPDATE project_bindings SET hmi_mode='auto',auto_watch_enabled=0 WHERE binding_id=?", (bid,))
                if row["auto_watch_enabled"]:
                    self.add_event(bid, "", "watch_stopped", row["name"],
                                   "已切换为真实工程同步，旧监听已暂停。请核对工程和驱动后重新开启监听。")

    def close(self):
        with self._lock:
            self._conn.close()

    @contextmanager
    def transaction(self):
        with self._lock:
            nested = self._conn.in_transaction
            self._conn.execute("SAVEPOINT ledger" if nested else "BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("RELEASE ledger" if nested else "COMMIT")
            except BaseException:
                if nested:
                    self._conn.execute("ROLLBACK TO ledger")
                    self._conn.execute("RELEASE ledger")
                elif self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def _all(self, sql, args=()):
        with self._lock:
            return [dict(row) for row in self._conn.execute(sql, args)]

    def _one(self, sql, args):
        rows = self._all(sql, args)
        if not rows:
            raise KeyError(f"找不到记录 {args[-1]}")
        return rows[0]

    def pending_aliases(self, binding_id):
        rows = self._all("SELECT normalized_key,canonical_key,symbolic_path,hmi_var_name,alias_locked "
                         "FROM pending_aliases WHERE binding_id=? ORDER BY rowid", (binding_id,))
        return {row["normalized_key"]: {**row, "alias_locked": bool(row["alias_locked"])} for row in rows}

    def _binding(self, row):
        row.pop("current_run_id")
        row["plc_filter"] = json.loads(row.pop("plc_filter_json"))
        row["hmi_options"] = json.loads(row.pop("hmi_options_json"))
        row["hmi_options"].pop("pending_aliases", None)
        pending = self.pending_aliases(row["binding_id"])
        if pending:
            row["hmi_options"]["pending_aliases"] = pending
        row["auto_watch_enabled"] = bool(row["auto_watch_enabled"])
        if row["hmi_mode"] == "simulation":
            row["hmi_mode"] = "auto"
        if row["hmi_platform"] == "mcgs_pro":
            from engine.adapters.hmi.mcgs_pro import ProBindingConfig
            return ProBindingConfig.from_dict(row)
        return BindingConfig.from_dict(row)

    def get_binding(self, binding_id: str) -> BindingConfig:
        return self._binding(self._one("SELECT * FROM project_bindings WHERE binding_id=?", (binding_id,)))

    def list_bindings(self) -> list[BindingConfig]:
        return [self._binding(row) for row in self._all("SELECT * FROM project_bindings ORDER BY rowid")]

    def save_binding(self, binding: BindingConfig) -> BindingConfig:
        row = binding.to_dict()
        row["plc_filter_json"] = encode(row.pop("plc_filter"))
        # Imported names have their own lifecycle; an older form must not replay them.
        row["hmi_options"].pop("pending_aliases", None)
        row["hmi_options_json"] = encode(row.pop("hmi_options"))
        row["updated_at"] = utc_now()
        with self.transaction() as conn:
            conn.execute("""
                INSERT INTO project_bindings(
                 binding_id,name,plc_platform,plc_project_path,plc_cpu,plc_filter_json,
                 hmi_platform,hmi_project_path,hmi_device,sync_policy,s7plus_direction_policy,
                 auto_watch_enabled,created_at,updated_at,current_run_id,hmi_mode,hmi_options_json,hmi_driver)
                VALUES(
                 :binding_id,:name,:plc_platform,:plc_project_path,:plc_cpu,:plc_filter_json,
                 :hmi_platform,:hmi_project_path,:hmi_device,:sync_policy,:s7plus_direction_policy,
                 :auto_watch_enabled,:created_at,:updated_at,NULL,:hmi_mode,:hmi_options_json,:hmi_driver)
                ON CONFLICT(binding_id) DO UPDATE SET name=:name,plc_platform=:plc_platform,
                 plc_project_path=:plc_project_path,plc_cpu=:plc_cpu,plc_filter_json=:plc_filter_json,
                 hmi_platform=:hmi_platform,hmi_project_path=:hmi_project_path,hmi_device=:hmi_device,
                 hmi_mode=:hmi_mode,hmi_options_json=:hmi_options_json,hmi_driver=:hmi_driver,
                 sync_policy=:sync_policy,s7plus_direction_policy=:s7plus_direction_policy,
                 auto_watch_enabled=:auto_watch_enabled,updated_at=:updated_at
            """, row)
            self.invalidate(binding.binding_id)
            return self.get_binding(binding.binding_id)

    def set_watch(self, binding_id, enabled):
        with self.transaction() as conn:
            conn.execute("UPDATE project_bindings SET auto_watch_enabled=?,updated_at=? WHERE binding_id=?",
                         (enabled, utc_now(), binding_id))

    def delete_binding(self, binding_id):
        with self.transaction() as conn:
            if not conn.execute("DELETE FROM project_bindings WHERE binding_id=?", (binding_id,)).rowcount:
                raise KeyError(binding_id)

    def list_mappings(self, binding_id) -> list[CanonicalTagIR]:
        with self._lock:
            rows = self._all("SELECT tag_json FROM tag_mappings WHERE binding_id=? "
                             "AND status IS NOT 'archived' ORDER BY rowid", (binding_id,))
            return MappingSnapshot((CanonicalTagIR.from_json(row["tag_json"]) for row in rows),
                                   self.pending_aliases(binding_id))

    def save_mappings(self, binding_id, tags, *, replace_all=False):
        now = utc_now()
        tags = list(tags)
        with self.transaction() as conn:
            if replace_all:
                conn.execute("DELETE FROM tag_mappings WHERE binding_id=?", (binding_id,))
            # An adopted channel can already have the imported spelling. Use
            # its real ID and path and retain the lock even after a raw reread.
            pending = self.pending_aliases(binding_id)
            consumed = set()
            if pending:
                for i, tag in enumerate(tags):
                    alias = pending.get(tag.normalized_key)
                    if alias and alias["hmi_var_name"].casefold() == tag.hmi_var_name.casefold():
                        tags[i] = replace(tag, alias_locked=alias["alias_locked"])
                        consumed.add(tag.normalized_key)
            conn.executemany("""
                INSERT OR REPLACE INTO tag_mappings VALUES(:binding_id,:canonical_key,:normalized_key,
                 :symbolic_path,:hmi_channel_path,:hmi_var_id,:hmi_var_name,:alias_locked,:canonical_type,
                 :mcgs_kind,:access,:comment,:db_bit_offset,:member_order,:content_hash,:now,'synced',:tag_json)
            """, (dict(vars(t), binding_id=binding_id, now=now, tag_json=t.to_json()) for t in tags))

            # A refresh or restored backup may report a different actual
            # spelling. Keep the requested alias pending until it is observed.
            if consumed:
                conn.executemany("DELETE FROM pending_aliases WHERE binding_id=? AND normalized_key=?",
                                 ((binding_id, key) for key in consumed))

    def migrate_program_keys(self, binding_id, moves):
        """Atomically re-key only the exact mappings observed before the scan."""
        with self.transaction() as conn:
            snapshot = self.list_mappings(binding_id)
            actual = {t.normalized_key: t for t in snapshot}
            for old, new in moves:
                if (actual.get(old.normalized_key) != old or new.normalized_key in actual
                        or new.normalized_key in snapshot.pending_aliases):
                    raise ValueError("程序实例迁移与现有映射冲突，请重新扫描")
                self.delete_mapping(binding_id, old.canonical_key)
                self.save_mappings(binding_id, [new])

    def delete_mapping(self, binding_id, key):
        with self.transaction() as conn:
            conn.execute("DELETE FROM tag_mappings WHERE binding_id=? AND normalized_key=?",
                         (binding_id, key.casefold()))

    def archive_retired_mappings(self, binding_id, rows):
        """Only retire an unchanged baseline key, never its reused numeric ID."""
        with self.transaction() as conn:
            for tag in rows:
                if tag.alias_locked or conn.execute("""
                    UPDATE tag_mappings SET status='archived' WHERE binding_id=? AND normalized_key=?
                        AND hmi_var_name IS ? AND hmi_channel_path IS ? AND hmi_var_id IS ?
                        AND alias_locked=0 AND status='synced' AND tag_json=?""",
                    (binding_id, tag.normalized_key, tag.hmi_var_name, tag.hmi_channel_path,
                     tag.hmi_var_id, tag.to_json())).rowcount != 1:
                    raise ValueError("旧变量的绑定记录已变化，请重新点击“仅对比查看”。")

    def set_alias(self, binding_id, key, name, locked=True):
        """Use the same atomic path for synced mappings and future additions."""
        from .mapping_rules import AliasLockTableIO
        with self.transaction():
            plan = AliasLockTableIO.preview(
                [{"canonical_key": key, "hmi_var_name": name, "alias_locked": locked}],
                self.list_mappings(binding_id), binding_id=binding_id)
            AliasLockTableIO.apply(self, binding_id, plan)

    def list_blocks(self, binding_id):
        return self._all("SELECT * FROM block_cache WHERE binding_id=? ORDER BY xml_rel_path", (binding_id,))

    def replace_blocks(self, binding_id, rows):
        with self.transaction() as conn:
            conn.execute("DELETE FROM block_cache WHERE binding_id=?", (binding_id,))
            conn.executemany("""
                INSERT INTO block_cache VALUES(:binding_id,:collection,:block_name,
                 :modified_utc,:xml_rel_path,:xml_sha256,:updated_at)
            """, (dict(row, binding_id=binding_id, updated_at=utc_now()) for row in rows))

    def invalidate(self, binding_id, current=None):
        with self.transaction() as conn:
            conn.execute("""UPDATE sync_runs SET scan_context_json=NULL
                            WHERE run_id=(SELECT current_run_id FROM project_bindings WHERE binding_id=?)""",
                         (binding_id,))
            conn.execute("UPDATE project_bindings SET current_run_id=? WHERE binding_id=?", (current, binding_id))
            conn.execute("""UPDATE sync_runs SET status='superseded' WHERE binding_id=?
                            AND status IN ('pending_confirmation','planned','partial','scanning')""",
                         (binding_id,))

    def begin_run(self, binding, run_id, trigger):
        with self.transaction() as conn:
            self.invalidate(binding.binding_id, run_id)
            conn.execute("""INSERT INTO sync_runs(run_id,binding_id,trigger,policy,status,started_at,evidence_json)
                            VALUES(?,?,?,?,'scanning',?,?)""",
                         (run_id, binding.binding_id, trigger, binding.sync_policy, utc_now(), encode(evidence(binding))))

    def set_evidence(self, run_id, info):
        with self.transaction() as conn:
            conn.execute("UPDATE sync_runs SET evidence_json=? WHERE run_id=?", (encode(public_evidence(info)), run_id))

    def record_diagnostics(self, run_id, diagnostics):
        with self.transaction() as conn:
            row = conn.execute("SELECT evidence_json FROM sync_runs WHERE run_id=?", (run_id,)).fetchone()
            if row:
                info = json.loads(row[0] or "{}")
                info.setdefault("receipt", {}).update(diagnostics)
                self.set_evidence(run_id, info)

    def current_run_id(self, binding_id):
        row = self._one("SELECT current_run_id FROM project_bindings WHERE binding_id=?", (binding_id,))
        return row["current_run_id"]

    def assert_current(self, binding_id, run_id):
        if self.current_run_id(binding_id) != run_id:
            raise ValueError("计划已失效，请重新扫描")

    def assert_progress(self, binding_id, run_id, applied_ids):
        """Recheck the plan inside BEGIN IMMEDIATE, including writes by another CLI process."""
        self.assert_current(binding_id, run_id)
        row = self._one("SELECT applied_json FROM sync_runs WHERE run_id=?", (run_id,))
        if set(json.loads(row["applied_json"])) != applied_ids:
            raise ValueError("已有其他客户端提交，需刷新计划")

    # Advance only when a previous plan lacks proof required by the current
    # executor. Never backfill this marker while upgrading an existing ledger.
    # v1 could authorize cross-station, renamed-table or replay-only deletions.
    PLAN_SAFETY_VERSION = 2

    @classmethod
    def require_safe_plan(cls, row):
        context = row["context"]
        version = context.get("plan_safety_version")
        plan = row["plan"]
        if (type(version) is not int or version != cls.PLAN_SAFETY_VERSION
                or context.get("partial_export") is not False or context.get("preview_only") is not False
                or not plan or plan.run_id != row["run_id"] or plan.binding_id != row["binding_id"]):
            raise ValueError("扫描计划缺少当前版本的完整性与通道归属证据，请重新扫描")

    def save_plan(self, plan: SyncPlan, status, snapshot_sha256, *, raw_root=None, context=None, resolved_cpu=""):
        with self.transaction() as conn:
            self.assert_current(plan.binding_id, plan.run_id)
            conn.execute("""UPDATE sync_runs SET status=?,summary_json=?,plan_json=?,finished_at=?,
                         snapshot_sha256=?,raw_root=?,scan_context_json=?,resolved_cpu=? WHERE run_id=?""",
                         (status, encode(plan.summary), plan.to_json(), utc_now(), snapshot_sha256, raw_root,
                          encode(context or {}), resolved_cpu, plan.run_id))
            self.set_evidence(plan.run_id, vars(plan))

    def fail_run(self, binding_id, run_id, error):
        with self.transaction() as conn:
            conn.execute("""UPDATE sync_runs SET status='failed',finished_at=?,error_message=?,error_code=?
                            WHERE binding_id=? AND run_id=?""",
                         (utc_now(), user_message(error),
                          error.error_code if isinstance(error, TiaCollectorError) else None, binding_id, run_id))

    def record_preflight(self, binding_id, run_id, applied_ids, error=None, *, uncertain=False):
        """Keep a reviewed plan for read-only failures, invalidate ambiguous requests."""
        message = user_message(error) if error else None
        with self.transaction() as conn:
            self.assert_progress(binding_id, run_id, applied_ids)
            current = self._one("SELECT status,error_message FROM sync_runs WHERE run_id=?", (run_id,))
            if current["status"] in ("failed", "superseded"):
                return
            if uncertain:
                self.fail_run(binding_id, run_id, error)
            elif message != current["error_message"]:
                conn.execute("UPDATE sync_runs SET error_message=?,error_code=NULL WHERE run_id=?", (message, run_id))
            if message and (uncertain or message != current["error_message"]):
                self.add_event(binding_id, run_id, "preflight_failed", "Stu 写入预检未通过", message)

    def record_apply(self, run_id, status, applied_ids, backup_id, snapshot_sha256):
        with self.transaction() as conn:
            binding_id = self._one("SELECT binding_id FROM sync_runs WHERE run_id=?", (run_id,))["binding_id"]
            self.assert_current(binding_id, run_id)
            conn.execute("""UPDATE sync_runs SET status=?,applied_json=?,backup_id=COALESCE(?,backup_id),error_message=NULL,error_code=NULL,
                            snapshot_sha256=?,finished_at=? WHERE run_id=?""",
                         (status, encode(sorted(applied_ids)), backup_id, snapshot_sha256, utc_now(), run_id))

    def get_run(self, binding_id, run_id):
        row = self._one("SELECT * FROM sync_runs WHERE binding_id=? AND run_id=?", (binding_id, run_id))
        row.update(json.loads(row.pop("evidence_json") or "{}"))
        if row.get("error_message") and not row.get("error_code"):
            row["error_message"] = user_message(row["error_message"])
        row["summary"] = json.loads(row.pop("summary_json") or "null")
        payload = row.pop("plan_json")
        row["plan"] = SyncPlan.from_json(payload) if payload else None
        row["applied_ids"] = set(json.loads(row.pop("applied_json")))
        row["context"] = json.loads(row.pop("scan_context_json") or "{}")
        return row

    def list_runs(self, binding_id):
        rows = self._all("SELECT * FROM sync_runs WHERE binding_id=? ORDER BY rowid DESC", (binding_id,))
        for row in rows:
            info = json.loads(row.pop("evidence_json") or "{}")
            if not info:
                info = public_evidence(vars(SyncPlan()))
            row.update(info)
            if row.get("error_message") and not row.get("error_code"):
                row["error_message"] = user_message(row["error_message"])
            row.pop("snapshot_sha256")
            row.pop("raw_root")
            row.pop("scan_context_json")
            row["applied_ids"] = json.loads(row.pop("applied_json"))
            row["summary"] = json.loads(row.pop("summary_json") or "null")
            plan = json.loads(row.pop("plan_json") or "null")
            if plan:
                plan.update(info)
                for item in plan["items"]:
                    item.pop("old_tag", None)
                    item.pop("new_tag", None)
            row["plan"] = plan
        return rows

    def add_backup(self, binding_id, info, baseline, *, execution_mode=None, connection_sha256=None):
        row = dict(info, binding_id=binding_id, baseline_json=encode([vars(t) for t in baseline]))
        with self.transaction() as conn:
            conn.execute("""INSERT INTO backups(backup_id,binding_id,source_path,backup_path,
                            source_sha256,bak_path,created_at,restored_at,manifest_path,baseline_json,bak_sha256)
                            VALUES(:backup_id,:binding_id,:source_path,:backup_path,
                            :source_sha256,:bak_path,:created_at,NULL,:manifest_path,:baseline_json,:bak_sha256)""", row)
            conn.execute("UPDATE backups SET execution_mode=?,connection_sha256=? WHERE backup_id=?",
                         (execution_mode, connection_sha256, info["backup_id"]))

    def archive_unconfirmed(self, binding_id, run_id, backup, baseline, connection_digest):
        with self.transaction() as conn:
            self.add_backup(binding_id, backup, baseline, execution_mode="archived",
                            connection_sha256=connection_digest)
            conn.execute("UPDATE backups SET investigation_only=1 WHERE backup_id=?", (backup["backup_id"],))
            conn.execute("""UPDATE sync_runs SET backup_id=COALESCE(backup_id,?)
                            WHERE binding_id=? AND run_id=? AND status='failed'""",
                         (backup["backup_id"], binding_id, run_id))

    def list_backups(self, binding_id):
        return self._all("""SELECT backup_id,binding_id,source_path,backup_path,source_sha256,bak_path,
                            created_at,restored_at FROM backups WHERE binding_id=? AND investigation_only=0 AND execution_mode IS NOT 'archived'
                            ORDER BY rowid DESC""",
                         (binding_id,))

    def get_backup(self, binding_id, backup_id):
        return self._one("SELECT * FROM backups WHERE binding_id=? AND backup_id=?", (binding_id, backup_id))



    def record_publication(self, binding_id, backup_id, digest):
        with self.transaction() as conn:
            updated = conn.execute("UPDATE backups SET published_sha256=? WHERE binding_id=? AND backup_id=?",
                                   (digest, binding_id, backup_id))
            if updated.rowcount != 1:
                raise KeyError(backup_id)

    def mark_restored(self, binding_id, backup_id):
        with self.transaction() as conn:
            changed = conn.execute("UPDATE backups SET restored_at=? WHERE binding_id=? AND backup_id=?",
                                   (utc_now(), binding_id, backup_id))
            if not changed.rowcount:
                raise KeyError(backup_id)
            self.invalidate(binding_id)

    def add_event(self, binding_id, run_id, kind, title, message):
        with self.transaction() as conn:
            row = conn.execute("SELECT evidence_json FROM sync_runs WHERE binding_id=? AND run_id=?",
                               (binding_id, run_id)).fetchone()
            if row:
                data = row[0]
            else:
                try:
                    data = encode(evidence(self.get_binding(binding_id)))
                except KeyError:
                    data = None  # Preserve SQLite foreign-key enforcement on insert.
            return conn.execute("""INSERT INTO ui_events(binding_id,run_id,kind,title,message,created_at,evidence_json)
                                   VALUES(?,?,?,?,?,?,?)""",
                                (binding_id, run_id, kind, title, user_message(message) if message else message,
                                 utc_now(), data)).lastrowid

    def list_events(self, since_id=0):
        rows = self._all("SELECT * FROM ui_events WHERE id>? ORDER BY id", (since_id,))
        for row in rows:
            row.update(json.loads(row.pop("evidence_json") or "{}") or public_evidence(vars(SyncPlan())))
            if row.get("message"):
                row["message"] = user_message(row["message"])
        return rows
