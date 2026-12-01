"""SQLite 落地层：观测时间双版本、迁移凭据、评估证据快照、复查排程与审计。

只用 Python 标准库 sqlite3，本地开发零额外依赖。数据库文件默认在
``backend/var/temporal.db``，可用环境变量 ``TEMPORAL_DB_PATH`` 覆盖；
演练脚本默认使用独立的 ``var/drill_migration.db``。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = 1

DDL_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS migration_credentials (
        credential_id            TEXT PRIMARY KEY,
        station_code             TEXT NOT NULL,
        issued_at                TEXT NOT NULL,
        source_system            TEXT NOT NULL,
        legacy_observation_count INTEGER NOT NULL,
        day_only_count           INTEGER NOT NULL,
        timed_count              INTEGER NOT NULL,
        legacy_link_count        INTEGER NOT NULL,
        source_fingerprint       TEXT NOT NULL,
        credential_hash          TEXT NOT NULL,
        status                   TEXT NOT NULL DEFAULT '有效',
        note                     TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS observation_entities (
        obs_key                   TEXT PRIMARY KEY,
        legacy_module             TEXT NOT NULL,
        legacy_id                 INTEGER NOT NULL,
        station_code              TEXT NOT NULL DEFAULT '',
        species                   TEXT NOT NULL DEFAULT '',
        location                  TEXT NOT NULL DEFAULT '',
        observer                  TEXT NOT NULL DEFAULT '',
        legacy_row_json           TEXT NOT NULL,
        migration_credential_id   TEXT NOT NULL REFERENCES migration_credentials(credential_id),
        current_version_id        TEXT NOT NULL DEFAULT '',
        created_at                TEXT NOT NULL,
        updated_at                TEXT NOT NULL,
        UNIQUE (legacy_module, legacy_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS observation_versions (
        version_id        TEXT PRIMARY KEY,
        obs_key           TEXT NOT NULL REFERENCES observation_entities(obs_key),
        version_no        INTEGER NOT NULL,
        is_original       INTEGER NOT NULL DEFAULT 0,
        time_date         TEXT NOT NULL,
        time_precision    TEXT NOT NULL,
        time_raw          TEXT NOT NULL DEFAULT '',
        clock             TEXT,
        period_code       TEXT,
        window_start      INTEGER,
        window_end        INTEGER,
        source            TEXT NOT NULL,
        status            TEXT NOT NULL,
        receipt_no        TEXT UNIQUE,
        submitted_by      TEXT NOT NULL DEFAULT '',
        submitted_at      TEXT NOT NULL DEFAULT '',
        approved_by      TEXT NOT NULL DEFAULT '',
        approved_at      TEXT NOT NULL DEFAULT '',
        evidence_hash     TEXT NOT NULL,
        created_at        TEXT NOT NULL,
        UNIQUE (obs_key, version_no)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS supplement_receipts (
        receipt_no     TEXT PRIMARY KEY,
        obs_key        TEXT NOT NULL,
        version_id     TEXT NOT NULL,
        payload_hash   TEXT NOT NULL,
        submitter      TEXT NOT NULL DEFAULT '',
        submitted_at   TEXT NOT NULL,
        status         TEXT NOT NULL,
        duplicate_hits INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS legacy_associations (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        source_module    TEXT NOT NULL,
        source_legacy_id INTEGER NOT NULL,
        target_module    TEXT NOT NULL,
        target_legacy_id INTEGER NOT NULL,
        link_field       TEXT NOT NULL,
        credential_id    TEXT NOT NULL,
        UNIQUE (source_module, source_legacy_id, target_module, target_legacy_id, link_field)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS habitat_assessments (
        assessment_id             TEXT PRIMARY KEY,
        station_code              TEXT NOT NULL DEFAULT '',
        area                      TEXT NOT NULL DEFAULT '',
        sample_point              TEXT NOT NULL DEFAULT '',
        claim_type                TEXT NOT NULL,
        target_date               TEXT NOT NULL,
        window_start              INTEGER NOT NULL,
        window_end                INTEGER NOT NULL,
        status                    TEXT NOT NULL DEFAULT '待确认',
        requester                 TEXT NOT NULL DEFAULT '',
        created_at                TEXT NOT NULL,
        confirmer                 TEXT NOT NULL DEFAULT '',
        confirmed_at              TEXT NOT NULL DEFAULT '',
        credential_id             TEXT,
        basis_obs_key             TEXT,
        basis_version_id          TEXT,
        evidence_version_id      TEXT,
        evidence_precision        TEXT,
        evidence_snapshot_json    TEXT,
        verdict_json              TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS recheck_schedules (
        schedule_id          TEXT PRIMARY KEY,
        assessment_id        TEXT REFERENCES habitat_assessments(assessment_id),
        obs_key              TEXT NOT NULL,
        mode                 TEXT NOT NULL,
        plan_date            TEXT NOT NULL,
        window_start         INTEGER NOT NULL,
        window_end           INTEGER NOT NULL,
        shift_label          TEXT NOT NULL DEFAULT '',
        staffing_note        TEXT NOT NULL DEFAULT '',
        status               TEXT NOT NULL,
        planning_version_id  TEXT NOT NULL DEFAULT '',
        idempotency_key      TEXT UNIQUE,
        created_at           TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        ts          TEXT NOT NULL,
        actor       TEXT NOT NULL DEFAULT '',
        action      TEXT NOT NULL,
        entity_type TEXT NOT NULL DEFAULT '',
        entity_id   TEXT NOT NULL DEFAULT '',
        detail_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_versions_obs ON observation_versions(obs_key, version_no)",
    "CREATE INDEX IF NOT EXISTS idx_assessments_date ON habitat_assessments(target_date, claim_type)",
    "CREATE INDEX IF NOT EXISTS idx_schedules_date ON recheck_schedules(plan_date, status)",
    "CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_events(action, ts)",
    # --- 不可变保护触发器 -------------------------------------------------
    # 观测版本的时间字段一经写入不得改写（补录只能追加新版本）。
    """
    CREATE TRIGGER IF NOT EXISTS trg_versions_time_immutable
    BEFORE UPDATE OF time_date, time_precision, time_raw, clock, period_code,
                     window_start, window_end ON observation_versions
    BEGIN
        SELECT RAISE(ABORT, '观测版本的时间字段不可改写；补录请追加新版本');
    END
    """,
    # 已确认评估的证据快照/证据版本/精度冻结，补录不得静默改写签认。
    """
    CREATE TRIGGER IF NOT EXISTS trg_assessment_evidence_immutable
    BEFORE UPDATE OF evidence_snapshot_json, evidence_version_id, evidence_precision
      ON habitat_assessments
    WHEN OLD.status = '已确认'
    BEGIN
        SELECT RAISE(ABORT, '已确认评估的证据快照已冻结，不能被补录时段改写');
    END
    """,
    # 审计日志只追加。
    """
    CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
    BEFORE UPDATE ON audit_events
    BEGIN
        SELECT RAISE(ABORT, '审计事件只允许追加');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
    BEFORE DELETE ON audit_events
    BEGIN
        SELECT RAISE(ABORT, '审计事件不允许删除');
    END
    """,
]


def default_db_path() -> Path:
    """默认数据库路径：``backend/var/temporal.db``（可被环境变量覆盖）。"""
    env_path = os.environ.get("TEMPORAL_DB_PATH")
    if env_path:
        return Path(env_path)
    return Path(__file__).resolve().parents[2] / "var" / "temporal.db"


class Database:
    """SQLite 连接工厂；每个业务事务使用独立连接，便于多线程演练。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_db_path()
        if self.path.name != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=8000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        """显式事务上下文；``immediate`` 用于写路径以尽早串行化写锁。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA user_version")
            for statement in DDL_STATEMENTS:
                conn.execute(statement)
            # 轻量列迁移：旧演练库若缺少后加列则补齐（SQLite 不支持 ADD COLUMN IF NOT EXISTS）。
            assessment_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(habitat_assessments)")
            }
            if "basis_version_id" not in assessment_cols:
                conn.execute("ALTER TABLE habitat_assessments ADD COLUMN basis_version_id TEXT")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(sql, params).fetchone()

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(sql, params).fetchall()
