"""观测时间迁移场景的应用服务：补录、核准、栖息地核验、签认冻结与复查排程。

业务规则（与演练脚本和 API 共用）
--------------------------------
1. 迁移批次凭 ``MigrationCredential`` 获得来源与完整性保证；评估必须引用有效凭据。
2. 同一条观测可有多个版本：原始日粒度版本（``is_original=1``，永不改写）
   与补录版本（先 ``待核准``，核准后才成为有效时段证据）。
3. 同一 ``receipt_no`` 的补录回执重复提交只生效一次（数据库唯一约束 +
   事务内查重 + 并发 IntegrityError 回读）。
4. 评估确认时把当时采用的证据版本、精度、凭据哈希冻结进快照；
   之后补录核准只追加新版本，不能改写已签认评估（服务规则 + SQLite 触发器）。
5. 日粒度证据可完成「当天有无观测 / 全天范围」评估并直接排下一班全天复查；
   「上午是否到过样点」需要日内精度：日期值精度不足，14:00 时刻落在下午，
   两者都不能证明上午到达。
6. 补录核准后可按实际时段生成半日复查备选排期，避免占用整班；
   它不替换已签评估生成的全天排程。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Callable

from app.temporal.credential import MigrationCredential
from app.temporal.db import Database
from app.temporal.migration import migrate_legacy_store, new_id
from app.temporal.repository import TemporalRepository, now_iso
from app.temporal.time_model import (
    PERIOD_LABELS,
    Precision,
    TimeWindow,
    ObservationTime,
    evaluate_coverage,
    parse_observation_time,
    period_code_for_minute,
    to_minutes,
)

# 主张类型 → 核验窗口
CLAIM_WINDOWS: dict[str, str] = {
    "day_existence": "all_day",        # 核对当天有无观测（日粒度即可）
    "all_day_verification": "all_day",  # 全天生境核验
    "morning_arrival": "morning",      # 判断上午是否到过样点
}
CLAIM_LABELS = {
    "day_existence": "当天有无观测核对",
    "all_day_verification": "全天生境核验",
    "morning_arrival": "上午到达证明",
}

# 下一班全天值班窗口（08:00–18:00）
FULL_SHIFT_START = 8 * 60
FULL_SHIFT_END = 18 * 60


class TemporalError(Exception):
    """业务规则错误；路由层映射为 4xx。"""

    def __init__(self, message: str, *, code: str = "temporal_bad_request",
                 status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def version_to_time(row: dict[str, Any]) -> ObservationTime:
    """把库内版本行重建为值对象。"""
    return ObservationTime(
        date=row["time_date"],
        precision=Precision(row["time_precision"]),
        raw=row.get("time_raw", ""),
        clock=row.get("clock"),
        period_code=row.get("period_code"),
        window_start=row.get("window_start"),
        window_end=row.get("window_end"),
    )


def compact_date(date_text: str) -> str:
    return date_text.replace("-", "")


class TemporalService:
    def __init__(self, db_path: str | None = None, *, db: Database | None = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.repo = TemporalRepository(db if db is not None else db_path)
        self._clock = clock

    def _now(self, at: datetime | None = None) -> str:
        return now_iso(lambda: at) if at is not None else now_iso(self._clock)

    # ============================ 迁移 ============================
    def migrate(self, *, station_code: str = "YDSS",
                note: str | None = None,
                at: datetime | None = None,
                observation_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"station_code": station_code,
                                  "clock": (lambda: at) if at is not None else self._clock,
                                  "observation_rows": observation_rows}
        if note is not None:
            kwargs["note"] = note
        return migrate_legacy_store(self.repo, **kwargs)

    def verify_credential(self, credential_id: str) -> dict[str, Any]:
        record = self.repo.get_credential(credential_id)
        if record is None:
            raise TemporalError(f"迁移凭据不存在：{credential_id}", code="credential_not_found",
                                status_code=404)
        credential = MigrationCredential.from_record(record)
        return {
            "credential_id": credential_id,
            "verified": credential.verify(),
            "status": credential.status,
            "source_fingerprint": credential.source_fingerprint,
            "issued_at": credential.issued_at,
            "counts": {
                "legacy_observation_count": credential.legacy_observation_count,
                "day_only_count": credential.day_only_count,
                "timed_count": credential.timed_count,
                "legacy_link_count": credential.legacy_link_count,
            },
        }

    # ============================ 查询 ============================
    def get_observation(self, obs_key: str) -> dict[str, Any]:
        entity = self.repo.get_entity(obs_key)
        if entity is None:
            raise TemporalError(f"观测实体不存在：{obs_key}", code="observation_not_found",
                                status_code=404)
        versions = self.repo.list_versions(obs_key)
        return {
            "obs_key": obs_key,
            "legacy_module": entity["legacy_module"],
            "legacy_id": entity["legacy_id"],
            "species": entity["species"],
            "location": entity["location"],
            "observer": entity["observer"],
            "station_code": entity["station_code"],
            "migration_credential_id": entity["migration_credential_id"],
            "current_version_id": entity["current_version_id"],
            "versions": [self._version_view(v) for v in versions],
            "legacy_view": entity["legacy_row"],
        }

    def legacy_observation_view(self, obs_key: str) -> dict[str, Any]:
        """旧接口兼容投影：返回迁移时快照的原始行，``观测时间`` 仍是日期字符串。"""
        entity = self.repo.get_entity(obs_key)
        if entity is None:
            raise TemporalError(f"观测实体不存在：{obs_key}", code="observation_not_found",
                                status_code=404)
        return dict(entity["legacy_row"])

    def list_observations(self, *, date: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM observation_entities ORDER BY legacy_module, legacy_id"
        entities = [self.repo._entity_dict(r) for r in self.repo.db.query_all(sql)]
        result: list[dict[str, Any]] = []
        for entity in entities:
            versions = self.repo.list_versions(entity["obs_key"])
            original = next((v for v in versions if v["is_original"]), versions[0])
            if date and original["time_date"] != date:
                continue
            result.append({
                "obs_key": entity["obs_key"],
                "legacy_id": entity["legacy_id"],
                "species": entity["species"],
                "location": entity["location"],
                "legacy_观测时间": original["time_date"],
                "original_precision": original["time_precision"],
                "version_count": len(versions),
                "current_version_id": entity["current_version_id"],
                "supplement_statuses": [
                    {"version_id": v["version_id"], "status": v["status"],
                     "time": version_to_time(v).to_dict()}
                    for v in versions if v["source"] == "supplement"
                ],
            })
        return result

    @staticmethod
    def _version_view(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "version_id": row["version_id"],
            "version_no": row["version_no"],
            "is_original": bool(row["is_original"]),
            "source": row["source"],
            "status": row["status"],
            "receipt_no": row["receipt_no"],
            "submitted_by": row["submitted_by"],
            "submitted_at": row["submitted_at"],
            "approved_by": row["approved_by"],
            "approved_at": row["approved_at"],
            "evidence_hash": row["evidence_hash"],
            "time": version_to_time(row).to_dict(),
        }

    # ============================ 补录回执 ============================
    def submit_supplement(
        self,
        obs_key: str,
        *,
        receipt_no: str,
        time: str | dict[str, Any],
        submitter: str = "",
        at: datetime | None = None,
    ) -> dict[str, Any]:
        """提交具体时段补登；同一 receipt_no 重复提交只记一次。"""
        entity = self.repo.get_entity(obs_key)
        if entity is None:
            raise TemporalError(f"观测实体不存在：{obs_key}", code="observation_not_found",
                                status_code=404)
        if not receipt_no or not receipt_no.strip():
            raise TemporalError("补录回执编号 receipt_no 必填（幂等键）")

        original = next(
            (v for v in self.repo.list_versions(obs_key) if v["is_original"]), None)
        fallback_date = original["time_date"] if original else None
        obs_time = parse_observation_time(time, fallback_date=fallback_date)
        if obs_time.precision is Precision.DAY:
            raise TemporalError(
                "补录必须包含具体时刻或明确时段（如 14:00 / 上午），不能只重复日期")

        ts = self._now(at)
        payload_hash = hashlib.sha256(
            json.dumps(
                {"receipt_no": receipt_no, "obs_key": obs_key,
                 "time": obs_time.to_dict(), "submitter": submitter},
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8"),
        ).hexdigest()

        try:
            with self.repo.db.transaction() as conn:
                existing = conn.execute(
                    "SELECT * FROM supplement_receipts WHERE receipt_no=?",
                    (receipt_no,)).fetchone()
                if existing is not None:
                    hits = self.repo.bump_receipt_duplicate(conn, receipt_no)
                    self.repo.audit(
                        conn, actor=submitter or "unknown",
                        action="supplement.duplicate_receipt",
                        entity_type="supplement_receipt", entity_id=receipt_no,
                        detail={"obs_key": obs_key, "duplicate_hits": hits,
                                "original_version_id": existing["version_id"]},
                        ts=ts,
                    )
                    receipt = dict(existing)
                    version = self.repo.get_version_by_id(conn, existing["version_id"])
                    return {
                        "ok": True,
                        "duplicate": True,
                        "message": "同一补录回执重复提交，已只记录一次",
                        "receipt": receipt,
                        "version": self._version_view(version or {}),
                        "duplicate_hits": hits,
                    }

                version_no = self.repo.next_version_no(conn, obs_key)
                version_id = new_id("OV-SUP")
                evidence_hash = hashlib.sha256(
                    json.dumps(
                        {"version_id": version_id, "obs_key": obs_key,
                         "time": obs_time.to_dict(), "receipt_no": receipt_no},
                        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                    ).encode("utf-8"),
                ).hexdigest()[:32]

                self.repo.insert_receipt(
                    conn, receipt_no=receipt_no, obs_key=obs_key, version_id=version_id,
                    payload_hash=payload_hash, submitter=submitter, submitted_at=ts,
                    status="已受理",
                )
                version_row = self.repo.insert_version(
                    conn, version_id=version_id, obs_key=obs_key, version_no=version_no,
                    is_original=False, time=obs_time, source="supplement",
                    status="待核准", evidence_hash=evidence_hash, created_at=ts,
                    receipt_no=receipt_no, submitted_by=submitter, submitted_at=ts,
                    set_current=False,
                )
                self.repo.audit(
                    conn, actor=submitter or "记录员", action="supplement.submitted",
                    entity_type="observation_version", entity_id=version_id,
                    detail={"receipt_no": receipt_no, "obs_key": obs_key,
                            "time": obs_time.to_dict(), "version_no": version_no},
                    ts=ts,
                )
                return {
                    "ok": True,
                    "duplicate": False,
                    "message": "14点（具体时段）补登已受理，等待核准；原日粒度版本保持不变",
                    "receipt": self.repo.get_receipt(receipt_no),
                    "version": self._version_view(version_row or {}),
                    "duplicate_hits": 0,
                }
        except sqlite3.IntegrityError as exc:
            # 并发下另一线程抢先写入同一 receipt_no：回读已存在回执，按重复提交处理。
            existing = self.repo.get_receipt(receipt_no)
            if existing is None:
                raise TemporalError(f"补录写入冲突：{exc}", code="supplement_conflict",
                                    status_code=409) from exc
            version = self.repo.get_version_by_id(None, existing["version_id"])
            return {
                "ok": True,
                "duplicate": True,
                "message": "并发重复回执已合并，只记录一次",
                "receipt": existing,
                "version": self._version_view(version or {}),
                "duplicate_hits": int(existing.get("duplicate_hits", 0)),
            }

    def approve_supplement(self, receipt_no: str, *, approver: str = "保护站站长",
                           at: datetime | None = None,
                           decision: str = "已核准") -> dict[str, Any]:
        receipt = self.repo.get_receipt(receipt_no)
        if receipt is None:
            raise TemporalError(f"补录回执不存在：{receipt_no}", code="receipt_not_found",
                                status_code=404)
        ts = self._now(at)
        target_status = "已核准" if decision == "已核准" else "已驳回"
        version_status = "已核准" if decision == "已核准" else "已驳回"
        with self.repo.db.transaction() as conn:
            self.repo.update_version_approval(
                conn, version_id=receipt["version_id"], status=version_status,
                approver=approver, approved_at=ts)
            self.repo.update_receipt_status(conn, receipt_no, target_status)
            if decision == "已核准":
                self.repo.set_current_version(
                    conn, receipt["obs_key"], receipt["version_id"], ts)
            self.repo.audit(
                conn, actor=approver,
                action="supplement.approved" if decision == "已核准" else "supplement.rejected",
                entity_type="supplement_receipt", entity_id=receipt_no,
                detail={"version_id": receipt["version_id"], "decision": target_status},
                ts=ts,
            )
        version = self.repo.get_version_by_id(None, receipt["version_id"])
        return {
            "ok": True,
            "message": f"补录 {receipt_no} 已{target_status}",
            "receipt": self.repo.get_receipt(receipt_no),
            "version": self._version_view(version or {}),
        }

    # ============================ 栖息地评估 ============================
    def create_assessment(
        self,
        *,
        claim_type: str,
        target_date: str,
        obs_key: str,
        credential_id: str,
        area: str = "",
        sample_point: str = "",
        requester: str = "",
        at: datetime | None = None,
        basis_version_id: str | None = None,
    ) -> dict[str, Any]:
        if claim_type not in CLAIM_WINDOWS:
            raise TemporalError(f"未知评估主张类型：{claim_type}")
        credential_record = self.repo.get_credential(credential_id)
        if credential_record is None:
            raise TemporalError(f"迁移凭据不存在：{credential_id}",
                                code="credential_not_found", status_code=404)
        if not MigrationCredential.from_record(credential_record).verify():
            raise TemporalError("迁移凭据签名校验失败，不能作为评估依据",
                                code="credential_invalid", status_code=409)
        entity = self.repo.get_entity(obs_key)
        if entity is None:
            raise TemporalError(f"观测实体不存在：{obs_key}",
                                code="observation_not_found", status_code=404)

        versions = self.repo.list_versions(obs_key)
        if basis_version_id is not None:
            basis = next((v for v in versions if v["version_id"] == basis_version_id), None)
            if basis is None:
                raise TemporalError(f"证据版本不存在：{basis_version_id}")
        else:
            basis = next((v for v in versions if v["is_original"]), versions[0])

        window_kind = CLAIM_WINDOWS[claim_type]
        window = (TimeWindow.all_day(target_date) if window_kind == "all_day"
                  else TimeWindow.morning(target_date))
        verdict = evaluate_coverage(window, version_to_time(basis))
        ts = self._now(at)
        assessment_id = (
            f"HA-{compact_date(target_date)}-{claim_type[:3].upper()}-"
            f"{hashlib.sha1((obs_key + claim_type + ts).encode()).hexdigest()[:8].upper()}"
        )
        data = {
            "assessment_id": assessment_id,
            "station_code": entity["station_code"],
            "area": area or entity["location"],
            "sample_point": sample_point,
            "claim_type": claim_type,
            "target_date": target_date,
            "window_start": window.start_minute,
            "window_end": window.end_minute,
            "status": "待确认",
            "requester": requester,
            "created_at": ts,
            "credential_id": credential_id,
            "basis_obs_key": obs_key,
            "basis_version_id": basis["version_id"],
            "verdict": verdict.to_dict(),
        }
        with self.repo.db.transaction() as conn:
            self.repo.insert_assessment(conn, data)
            self.repo.audit(
                conn, actor=requester or "评估班", action="assessment.created",
                entity_type="habitat_assessment", entity_id=assessment_id,
                detail={"claim_type": claim_type, "obs_key": obs_key,
                        "basis_version_id": basis["version_id"],
                        "verdict": verdict.to_dict()}, ts=ts,
            )
        return self.get_assessment(assessment_id)  # type: ignore[return-value]

    def evaluate_assessment(self, assessment_id: str, *,
                            version_id: str | None = None) -> dict[str, Any]:
        """对评估重新做时段核验；可指定某版本（如补录核准后的 14:00 版本）。"""
        assessment = self.get_assessment(assessment_id)
        if assessment is None:
            raise TemporalError(f"评估不存在：{assessment_id}",
                                code="assessment_not_found", status_code=404)
        if version_id is None:
            version_id = assessment["basis_version_id"]
        version = self.repo.get_version_by_id(None, version_id)
        if version is None:
            raise TemporalError(f"证据版本不存在：{version_id}")
        window = TimeWindow(assessment["target_date"],
                            assessment["window_start"], assessment["window_end"])
        verdict = evaluate_coverage(window, version_to_time(version))
        with self.repo.db.transaction() as conn:
            self.repo.save_assessment_verdict(conn, assessment_id, verdict.to_dict())
            self.repo.audit(
                conn, actor="评估班", action="assessment.reevaluate",
                entity_type="habitat_assessment", entity_id=assessment_id,
                detail={"version_id": version_id, "verdict": verdict.to_dict()},
            )
        return {"assessment_id": assessment_id, "version": self._version_view(version),
                "window": window.to_dict(), "verdict": verdict.to_dict()}

    def confirm_assessment(self, assessment_id: str, *, confirmer: str,
                           at: datetime | None = None) -> dict[str, Any]:
        """确认评估：冻结当时证据精度与快照，并按全天口径排下一班复查。"""
        assessment = self.get_assessment(assessment_id)
        if assessment is None:
            raise TemporalError(f"评估不存在：{assessment_id}",
                                code="assessment_not_found", status_code=404)
        if assessment["status"] == "已确认":
            schedule = self.repo.get_schedule_by_idempotency(
                f"recheck:{assessment_id}:full_day")
            return {"ok": True, "already_confirmed": True,
                    "message": "评估已确认，证据快照不可改写；未重复排程",
                    "assessment": assessment, "schedule": schedule}
        if assessment["status"] != "待确认":
            raise TemporalError(f"评估当前状态为 {assessment['status']}，不能确认")

        basis = self.repo.get_version_by_id(None, assessment["basis_version_id"])
        if basis is None:
            raise TemporalError("评估所依据的原始证据版本缺失")
        obs = self.repo.get_entity(assessment["basis_obs_key"])
        cred_record = self.repo.get_credential(assessment["credential_id"]) if assessment["credential_id"] else None
        window = TimeWindow(assessment["target_date"],
                            assessment["window_start"], assessment["window_end"])
        verdict = evaluate_coverage(window, version_to_time(basis))
        ts = self._now(at)
        plan_date = (datetime.fromisoformat(assessment["target_date"]).date()
                     + timedelta(days=1)).isoformat()

        snapshot = {
            "assessment_id": assessment_id,
            "claim_type": assessment["claim_type"],
            "claim_label": CLAIM_LABELS.get(assessment["claim_type"], assessment["claim_type"]),
            "target_date": assessment["target_date"],
            "window": window.to_dict(),
            "frozen_at": ts,
            "confirmer": confirmer,
            "credential": {
                "credential_id": assessment["credential_id"],
                "credential_hash": cred_record["credential_hash"] if cred_record else None,
                "source_fingerprint": cred_record["source_fingerprint"] if cred_record else None,
                "verified": (MigrationCredential.from_record(cred_record).verify()
                             if cred_record else False),
            },
            "observation": {
                "obs_key": assessment["basis_obs_key"],
                "legacy_id": obs["legacy_id"] if obs else None,
                "species": obs["species"] if obs else "",
                "location": obs["location"] if obs else "",
            },
            "evidence_version": self._version_view(basis),
            "evidence_precision": basis["time_precision"],
            "verdict_at_confirmation": verdict.to_dict(),
            "integrity_note": (
                "本快照冻结确认时采用的证据版本与精度；后续补录仅追加新版本，"
                "不得改写本签认或静默为本评估增加时间"
            ),
        }

        schedule_data = {
            "schedule_id": new_id("RC-FULL"),
            "assessment_id": assessment_id,
            "obs_key": assessment["basis_obs_key"],
            "mode": "full_day",
            "plan_date": plan_date,
            "window_start": FULL_SHIFT_START,
            "window_end": FULL_SHIFT_END,
            "shift_label": f"下一班（{plan_date}）全天班 08:00-18:00",
            "staffing_note": "按已签的日粒度全天评估预订全天现场复查，占用整个值班班次",
            "status": "已排程",
            "planning_version_id": basis["version_id"],
            "idempotency_key": f"recheck:{assessment_id}:full_day",
            "created_at": ts,
        }

        try:
            with self.repo.db.transaction() as conn:
                self.repo.confirm_assessment(
                    conn, assessment_id=assessment_id, confirmer=confirmer,
                    confirmed_at=ts, evidence_version_id=basis["version_id"],
                    evidence_precision=basis["time_precision"], snapshot=snapshot)
                self.repo.audit(
                    conn, actor=confirmer, action="assessment.confirmed",
                    entity_type="habitat_assessment", entity_id=assessment_id,
                    detail={"evidence_version_id": basis["version_id"],
                            "evidence_precision": basis["time_precision"],
                            "schedule_id": schedule_data["schedule_id"]}, ts=ts,
                )
                existing_schedule = conn.execute(
                    "SELECT * FROM recheck_schedules WHERE idempotency_key=?",
                    (schedule_data["idempotency_key"],)).fetchone()
                if existing_schedule is None:
                    schedule = self.repo.insert_schedule(conn, schedule_data)
                else:
                    schedule = dict(existing_schedule)
                self.repo.audit(
                    conn, actor=confirmer, action="recheck.scheduled_full_day",
                    entity_type="recheck_schedule", entity_id=schedule["schedule_id"],
                    detail={"assessment_id": assessment_id, "plan_date": plan_date}, ts=ts,
                )
        except sqlite3.IntegrityError as exc:
            # 并发确认/重复确认导致排程唯一键冲突：回读已有结果。
            schedule = self.repo.get_schedule_by_idempotency(schedule_data["idempotency_key"])
            if schedule is None:
                raise TemporalError(f"确认写入冲突：{exc}", code="confirm_conflict",
                                    status_code=409) from exc

        return {
            "ok": True,
            "already_confirmed": False,
            "message": f"全天评估已按{Precision(basis['time_precision']).label}签认，"
                       f"下一班全天复查已排入 {plan_date}",
            "assessment": self.get_assessment(assessment_id),
            "schedule": schedule,
        }

    def get_assessment(self, assessment_id: str) -> dict[str, Any] | None:
        return self.repo.get_assessment(assessment_id)

    # ============================ 复查排程 ============================
    def plan_period_recheck(
        self,
        obs_key: str,
        *,
        version_id: str | None = None,
        plan_date: str | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        """按已核准的具体时段版本生成半日复查备选排期（不替换全天正式排程）。"""
        entity = self.repo.get_entity(obs_key)
        if entity is None:
            raise TemporalError(f"观测实体不存在：{obs_key}",
                                code="observation_not_found", status_code=404)
        versions = self.repo.list_versions(obs_key)
        if version_id:
            version = next((v for v in versions if v["version_id"] == version_id), None)
            if version is None:
                raise TemporalError(f"证据版本不存在：{version_id}")
        else:
            approved = [v for v in versions if v["status"] == "已核准"
                        and v["source"] == "supplement"]
            if not approved:
                raise TemporalError("尚无已核准的补录时段，不能按实际时段排人",
                                    code="period_not_approved", status_code=409)
            version = approved[-1]
        if version["status"] != "已核准":
            raise TemporalError(
                f"时段版本 {version['version_id']} 状态为 {version['status']}，核准后才能据此排人",
                code="period_not_approved", status_code=409)
        time_value = version_to_time(version)
        bounds = time_value.period_window
        if bounds is None or time_value.precision is Precision.DAY:
            raise TemporalError("该版本仍是日期粒度，没有可用于排人的日内时段")
        start_min, end_min = bounds
        target_date = plan_date or (
            datetime.fromisoformat(time_value.date).date() + timedelta(days=1)).isoformat()
        ts = self._now(at)
        key = f"recheck:{obs_key}:period:{version['version_id']}"
        period_code = time_value.period_code or (
            period_code_for_minute(to_minutes(time_value.clock)) if time_value.clock else "all_day")
        period_label = PERIOD_LABELS.get(period_code, period_code)
        existing = self.repo.get_schedule_by_idempotency(key)
        if existing is not None:
            return {"ok": True, "duplicate": True, "message": "该时段备选排期已存在",
                    "schedule": existing}
        schedule_data = {
            "schedule_id": new_id("RC-PER"),
            "assessment_id": None,
            "obs_key": obs_key,
            "mode": "period",
            "plan_date": target_date,
            "window_start": start_min,
            "window_end": end_min,
            "shift_label": f"下一班（{target_date}）{period_label}",
            "staffing_note": (
                f"按补录实际时段 {time_value.to_dict().get('clock') or period_label} 排小班组到场，"
                "只占对应时段，避免占用整班；为备选优化排期，不替换已签全天评估的正式排程"
            ),
            "status": "备选建议",
            "planning_version_id": version["version_id"],
            "idempotency_key": key,
            "created_at": ts,
        }
        with self.repo.db.transaction() as conn:
            schedule = self.repo.insert_schedule(conn, schedule_data)
            self.repo.audit(
                conn, actor="排班调度", action="recheck.plan_period",
                entity_type="recheck_schedule", entity_id=schedule["schedule_id"],
                detail={"obs_key": obs_key, "version_id": version["version_id"],
                        "window": [start_min, end_min], "plan_date": target_date},
                ts=ts,
            )
        return {"ok": True, "duplicate": False,
                "message": "已按实际时段生成半日复查备选排期",
                "schedule": schedule}

    def list_rechecks(self, plan_date: str | None = None) -> list[dict[str, Any]]:
        return self.repo.list_schedules(plan_date)

    def reconciliation(self) -> dict[str, Any]:
        return self.repo.reconciliation()

    def audit_trail(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.repo.list_audit(limit)
