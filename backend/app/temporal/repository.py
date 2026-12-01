"""时间迁移子系统的数据访问层。

所有写操作都在显式 SQLite 事务内完成；写事务使用 ``BEGIN IMMEDIATE``
串行化，配合 ``receipt_no`` / ``idempotency_key`` 唯一约束，保证并发
重复提交只落一次。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Callable

from app.temporal.db import Database
from app.temporal.time_model import ObservationTime, period_code_for_minute, to_minutes


def now_iso(clock: Callable[[], datetime] | None = None) -> str:
    when = clock() if clock else datetime.now()
    return when.isoformat(timespec="seconds")


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def time_to_columns(t: ObservationTime) -> dict[str, Any]:
    period_code = t.period_code
    if period_code is None and t.clock:
        period_code = period_code_for_minute(to_minutes(t.clock))
    return {
        "time_date": t.date,
        "time_precision": t.precision.value,
        "time_raw": t.raw or t.precision.label,
        "clock": t.clock,
        "period_code": period_code,
        "window_start": t.window_start,
        "window_end": t.window_end,
    }


class TemporalRepository:
    def __init__(self, db: Database | str | None = None) -> None:
        if db is None or isinstance(db, str):
            self.db = Database(db)
        else:
            self.db = db

    # ---------------- 审计 ----------------
    def audit(
        self,
        conn: sqlite3.Connection,
        *,
        actor: str,
        action: str,
        entity_type: str = "",
        entity_id: str = "",
        detail: dict[str, Any] | None = None,
        ts: str | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO audit_events(ts, actor, action, entity_type, entity_id, detail_json) "
            "VALUES (?,?,?,?,?,?)",
            (ts or now_iso(), actor, action, entity_type, entity_id,
             json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)),
        )

    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    # ---------------- 凭据 ----------------
    def insert_credential(self, conn: sqlite3.Connection, cred: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO migration_credentials("
            "credential_id, station_code, issued_at, source_system, "
            "legacy_observation_count, day_only_count, timed_count, legacy_link_count, "
            "source_fingerprint, credential_hash, status, note"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                cred["credential_id"], cred["station_code"], cred["issued_at"],
                cred["source_system"], cred["legacy_observation_count"],
                cred["day_only_count"], cred["timed_count"], cred["legacy_link_count"],
                cred["source_fingerprint"], cred["credential_hash"],
                cred.get("status", "有效"), cred.get("note", ""),
            ),
        )

    def get_credential(self, credential_id: str) -> dict[str, Any] | None:
        return row_to_dict(self.db.query_one(
            "SELECT * FROM migration_credentials WHERE credential_id=?", (credential_id,)))

    def list_credentials(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.query_all(
            "SELECT * FROM migration_credentials ORDER BY issued_at DESC")]

    # ---------------- 观测实体 / 版本 ----------------
    def upsert_entity(
        self,
        conn: sqlite3.Connection,
        *,
        obs_key: str,
        legacy_module: str,
        legacy_id: int,
        station_code: str,
        species: str,
        location: str,
        observer: str,
        legacy_row: dict[str, Any],
        credential_id: str,
        ts: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO observation_entities(
                obs_key, legacy_module, legacy_id, station_code, species, location, observer,
                legacy_row_json, migration_credential_id, current_version_id, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(obs_key) DO UPDATE SET
                legacy_row_json=excluded.legacy_row_json,
                migration_credential_id=excluded.migration_credential_id,
                updated_at=excluded.updated_at
            """,
            (
                obs_key, legacy_module, legacy_id, station_code, species, location, observer,
                json.dumps(legacy_row, ensure_ascii=False, sort_keys=True),
                credential_id, "", ts, ts,
            ),
        )

    def insert_version(
        self,
        conn: sqlite3.Connection,
        *,
        version_id: str,
        obs_key: str,
        version_no: int,
        is_original: bool,
        time: ObservationTime,
        source: str,
        status: str,
        evidence_hash: str,
        created_at: str,
        receipt_no: str | None = None,
        submitted_by: str = "",
        submitted_at: str = "",
        approved_by: str = "",
        approved_at: str = "",
        set_current: bool = False,
    ) -> dict[str, Any]:
        cols = time_to_columns(time)
        conn.execute(
            """
            INSERT INTO observation_versions(
                version_id, obs_key, version_no, is_original, time_date, time_precision,
                time_raw, clock, period_code, window_start, window_end, source, status,
                receipt_no, submitted_by, submitted_at, approved_by, approved_at,
                evidence_hash, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                version_id, obs_key, version_no, 1 if is_original else 0,
                cols["time_date"], cols["time_precision"], cols["time_raw"],
                cols["clock"], cols["period_code"], cols["window_start"], cols["window_end"],
                source, status, receipt_no, submitted_by, submitted_at,
                approved_by, approved_at, evidence_hash, created_at,
            ),
        )
        if set_current:
            self.set_current_version(conn, obs_key, version_id, created_at)
        return self.get_version_by_id(conn, version_id)  # type: ignore[return-value]

    def set_current_version(self, conn: sqlite3.Connection, obs_key: str,
                             version_id: str, ts: str) -> None:
        conn.execute(
            "UPDATE observation_entities SET current_version_id=?, updated_at=? WHERE obs_key=?",
            (version_id, ts, obs_key),
        )

    def get_entity(self, obs_key: str) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT * FROM observation_entities WHERE obs_key=?", (obs_key,))
        return self._entity_dict(row)

    def get_entity_by_legacy(self, legacy_module: str, legacy_id: int) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT * FROM observation_entities WHERE legacy_module=? AND legacy_id=?",
            (legacy_module, legacy_id))
        return self._entity_dict(row)

    @staticmethod
    def _entity_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["legacy_row"] = json.loads(data.pop("legacy_row_json"))
        return data

    def get_version_by_id(self, conn: sqlite3.Connection | None, version_id: str) -> dict[str, Any] | None:
        if conn is not None:
            row = conn.execute(
                "SELECT * FROM observation_versions WHERE version_id=?", (version_id,)).fetchone()
        else:
            row = self.db.query_one(
                "SELECT * FROM observation_versions WHERE version_id=?", (version_id,))
        return dict(row) if row is not None else None

    def list_versions(self, obs_key: str, *, conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM observation_versions WHERE obs_key=? ORDER BY version_no"
        if conn is not None:
            rows = conn.execute(sql, (obs_key,)).fetchall()
        else:
            rows = self.db.query_all(sql, (obs_key,))
        return [dict(r) for r in rows]

    def next_version_no(self, conn: sqlite3.Connection, obs_key: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(version_no),0)+1 AS n FROM observation_versions WHERE obs_key=?",
            (obs_key,)).fetchone()
        return int(row["n"])

    def update_version_approval(
        self, conn: sqlite3.Connection, *, version_id: str, status: str,
        approver: str, approved_at: str,
    ) -> None:
        conn.execute(
            "UPDATE observation_versions SET status=?, approved_by=?, approved_at=? "
            "WHERE version_id=?",
            (status, approver, approved_at, version_id),
        )

    # ---------------- 回执（幂等） ----------------
    def get_receipt(self, receipt_no: str) -> dict[str, Any] | None:
        return row_to_dict(self.db.query_one(
            "SELECT * FROM supplement_receipts WHERE receipt_no=?", (receipt_no,)))

    def insert_receipt(
        self, conn: sqlite3.Connection, *, receipt_no: str, obs_key: str, version_id: str,
        payload_hash: str, submitter: str, submitted_at: str, status: str,
    ) -> None:
        conn.execute(
            "INSERT INTO supplement_receipts(receipt_no, obs_key, version_id, payload_hash, "
            "submitter, submitted_at, status, duplicate_hits) VALUES (?,?,?,?,?,?,?,0)",
            (receipt_no, obs_key, version_id, payload_hash, submitter, submitted_at, status),
        )

    def bump_receipt_duplicate(self, conn: sqlite3.Connection, receipt_no: str) -> int:
        conn.execute(
            "UPDATE supplement_receipts SET duplicate_hits=duplicate_hits+1 WHERE receipt_no=?",
            (receipt_no,))
        row = conn.execute(
            "SELECT duplicate_hits FROM supplement_receipts WHERE receipt_no=?",
            (receipt_no,)).fetchone()
        return int(row["duplicate_hits"])

    def update_receipt_status(self, conn: sqlite3.Connection, receipt_no: str, status: str) -> None:
        conn.execute(
            "UPDATE supplement_receipts SET status=? WHERE receipt_no=?", (status, receipt_no))

    # ---------------- 旧关联 ----------------
    def add_association(
        self, conn: sqlite3.Connection, *, source_module: str, source_legacy_id: int,
        target_module: str, target_legacy_id: int, link_field: str, credential_id: str,
    ) -> None:
        conn.execute(
            """
            INSERT OR IGNORE INTO legacy_associations(
                source_module, source_legacy_id, target_module, target_legacy_id,
                link_field, credential_id
            ) VALUES (?,?,?,?,?,?)
            """,
            (source_module, source_legacy_id, target_module, target_legacy_id,
             link_field, credential_id),
        )

    def list_associations_for_observation(self, legacy_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.query_all(
            "SELECT * FROM legacy_associations WHERE target_module='observation' "
            "AND target_legacy_id=? ORDER BY id", (legacy_id,))]

    def count_associations(self) -> int:
        row = self.db.query_one("SELECT COUNT(*) AS n FROM legacy_associations")
        return int(row["n"]) if row else 0

    # ---------------- 栖息地评估 ----------------
    def insert_assessment(self, conn: sqlite3.Connection, data: dict[str, Any]) -> None:
        conn.execute(
            """
            INSERT INTO habitat_assessments(
                assessment_id, station_code, area, sample_point, claim_type, target_date,
                window_start, window_end, status, requester, created_at, confirmer,
                confirmed_at, credential_id, basis_obs_key, basis_version_id,
                evidence_version_id, evidence_precision, evidence_snapshot_json, verdict_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                data["assessment_id"], data.get("station_code", ""), data.get("area", ""),
                data.get("sample_point", ""), data["claim_type"], data["target_date"],
                data["window_start"], data["window_end"], data.get("status", "待确认"),
                data.get("requester", ""), data["created_at"], data.get("confirmer", ""),
                data.get("confirmed_at", ""), data.get("credential_id"),
                data.get("basis_obs_key"), data.get("basis_version_id"),
                data.get("evidence_version_id"),
                data.get("evidence_precision"),
                json.dumps(data["evidence_snapshot"], ensure_ascii=False, sort_keys=True)
                if data.get("evidence_snapshot") is not None else None,
                json.dumps(data.get("verdict", {}), ensure_ascii=False, sort_keys=True),
            ),
        )

    def get_assessment(self, assessment_id: str) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT * FROM habitat_assessments WHERE assessment_id=?", (assessment_id,))
        return self._assessment_dict(row)

    @staticmethod
    def _assessment_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        for key in ("evidence_snapshot_json", "verdict_json"):
            raw = data.pop(key, None)
            data[key.removesuffix("_json")] = json.loads(raw) if raw else None
        return data

    def save_assessment_verdict(
        self, conn: sqlite3.Connection, assessment_id: str, verdict: dict[str, Any],
    ) -> None:
        conn.execute(
            "UPDATE habitat_assessments SET verdict_json=? WHERE assessment_id=?",
            (json.dumps(verdict, ensure_ascii=False, sort_keys=True), assessment_id),
        )

    def confirm_assessment(
        self, conn: sqlite3.Connection, *, assessment_id: str, confirmer: str,
        confirmed_at: str, evidence_version_id: str, evidence_precision: str,
        snapshot: dict[str, Any],
    ) -> None:
        """确认评估并冻结证据快照（触发器兜底防改写）。"""
        conn.execute(
            """
            UPDATE habitat_assessments
               SET status='已确认', confirmer=?, confirmed_at=?,
                   evidence_version_id=?, evidence_precision=?, evidence_snapshot_json=?
             WHERE assessment_id=?
            """,
            (confirmer, confirmed_at, evidence_version_id, evidence_precision,
             json.dumps(snapshot, ensure_ascii=False, sort_keys=True), assessment_id),
        )

    # ---------------- 复查排程 ----------------
    def insert_schedule(self, conn: sqlite3.Connection, data: dict[str, Any]) -> dict[str, Any]:
        conn.execute(
            """
            INSERT INTO recheck_schedules(
                schedule_id, assessment_id, obs_key, mode, plan_date, window_start,
                window_end, shift_label, staffing_note, status, planning_version_id,
                idempotency_key, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                data["schedule_id"], data.get("assessment_id"), data["obs_key"], data["mode"],
                data["plan_date"], data["window_start"], data["window_end"],
                data.get("shift_label", ""), data.get("staffing_note", ""), data["status"],
                data.get("planning_version_id", ""), data.get("idempotency_key"),
                data["created_at"],
            ),
        )
        row = conn.execute(
            "SELECT * FROM recheck_schedules WHERE schedule_id=?", (data["schedule_id"],)).fetchone()
        return dict(row)

    def get_schedule_by_idempotency(self, key: str) -> dict[str, Any] | None:
        return row_to_dict(self.db.query_one(
            "SELECT * FROM recheck_schedules WHERE idempotency_key=?", (key,)))

    def list_schedules(self, plan_date: str | None = None) -> list[dict[str, Any]]:
        if plan_date:
            rows = self.db.query_all(
                "SELECT * FROM recheck_schedules WHERE plan_date=? ORDER BY created_at",
                (plan_date,))
        else:
            rows = self.db.query_all(
                "SELECT * FROM recheck_schedules ORDER BY created_at")
        return [dict(r) for r in rows]

    # ---------------- 对账 ----------------
    def reconciliation(self) -> dict[str, Any]:
        def scalar(sql: str) -> int:
            row = self.db.query_one(sql)
            return int(row[0]) if row else 0

        return {
            "credentials": scalar("SELECT COUNT(*) FROM migration_credentials"),
            "observation_entities": scalar("SELECT COUNT(*) FROM observation_entities"),
            "observation_versions": scalar("SELECT COUNT(*) FROM observation_versions"),
            "original_versions": scalar("SELECT COUNT(*) FROM observation_versions WHERE is_original=1"),
            "supplement_versions": scalar("SELECT COUNT(*) FROM observation_versions WHERE source='supplement'"),
            "pending_supplement_versions": scalar(
                "SELECT COUNT(*) FROM observation_versions WHERE status='待核准'"),
            "approved_supplement_versions": scalar(
                "SELECT COUNT(*) FROM observation_versions WHERE status='已核准'"),
            "supplement_receipts": scalar("SELECT COUNT(*) FROM supplement_receipts"),
            "duplicate_receipt_hits": scalar(
                "SELECT COALESCE(SUM(duplicate_hits),0) FROM supplement_receipts"),
            "legacy_associations": scalar("SELECT COUNT(*) FROM legacy_associations"),
            "confirmed_assessments": scalar(
                "SELECT COUNT(*) FROM habitat_assessments WHERE status='已确认'"),
            "schedules": scalar("SELECT COUNT(*) FROM recheck_schedules"),
            "full_day_schedules": scalar(
                "SELECT COUNT(*) FROM recheck_schedules WHERE mode='full_day' AND status='已排程'"),
            "audit_events": scalar("SELECT COUNT(*) FROM audit_events"),
        }
