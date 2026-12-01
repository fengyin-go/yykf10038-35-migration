"""观测时间精度迁移的并行 HTTP 接口，前缀 ``/api/temporal``。

与既有通用资源接口（``/api/observation`` 等内存仓库接口）并行过渡：

- 旧接口 ``GET /api/observation/1`` 仍返回 ``观测时间: "2026-09-15"``；
- 本路由提供 SQLite 落地后的双版本、迁移凭据、评估证据快照与复查排程能力；
- ``/observations/{obs_key}/legacy`` 显式提供旧日期投影，供仍按日期取值的
  老调用方过渡使用。
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

from app.temporal.assessment import TemporalError
from app.temporal.drill import run_drill
from app.temporal.runtime import get_service
from app.temporal.schemas import (
    ApprovalRequest,
    AssessmentRequest,
    ConfirmRequest,
    MigrateRequest,
    PeriodRecheckRequest,
    ReevaluateRequest,
    SupplementRequest,
)

router = APIRouter(prefix="/api/temporal", tags=["观测时间迁移"])


def _service():
    return get_service()


def _raise(error: TemporalError) -> None:
    raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@router.post("/migrate")
def migrate_legacy_observations(payload: MigrateRequest) -> dict:
    """把内存旧观测时间迁入 SQLite，区分日期-only/带时段，并签发迁移凭据。"""
    try:
        result = _service().migrate(station_code=payload.station_code, note=payload.note)
        return {"ok": True, "message": "旧观测时间已迁入数据库并签发迁移凭据", **result}
    except TemporalError as exc:
        _raise(exc)


@router.get("/credentials/{credential_id}")
def get_credential(credential_id: str) -> dict:
    try:
        return {"ok": True, **_service().verify_credential(credential_id)}
    except TemporalError as exc:
        _raise(exc)


@router.get("/observations")
def list_observations(date: str | None = Query(default=None)) -> dict:
    items = _service().list_observations(date=date)
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/observations/{obs_key}")
def get_observation(obs_key: str) -> dict:
    try:
        return {"ok": True, "observation": _service().get_observation(obs_key)}
    except TemporalError as exc:
        _raise(exc)


@router.get("/observations/{obs_key}/legacy")
def get_legacy_observation(obs_key: str) -> dict:
    """旧接口兼容投影：``观测时间`` 仍为原日期字符串。"""
    try:
        row = _service().legacy_observation_view(obs_key)
        return {"ok": True, "legacy": row,
                "message": "兼容投影：观测时间保持原日期粒度 YYYY-MM-DD"}
    except TemporalError as exc:
        _raise(exc)


@router.post("/observations/{obs_key}/supplements")
def submit_supplement(obs_key: str, payload: SupplementRequest) -> dict:
    try:
        result = _service().submit_supplement(
            obs_key, receipt_no=payload.receipt_no, time=payload.time,
            submitter=payload.submitter)
        return result
    except TemporalError as exc:
        _raise(exc)


@router.post("/supplements/{receipt_no}/approve")
def approve_supplement(receipt_no: str, payload: ApprovalRequest) -> dict:
    try:
        return _service().approve_supplement(
            receipt_no, approver=payload.approver, decision="已核准")
    except TemporalError as exc:
        _raise(exc)


@router.post("/supplements/{receipt_no}/reject")
def reject_supplement(receipt_no: str, payload: ApprovalRequest) -> dict:
    try:
        return _service().approve_supplement(
            receipt_no, approver=payload.approver, decision="已驳回")
    except TemporalError as exc:
        _raise(exc)


@router.post("/assessments")
def create_assessment(payload: AssessmentRequest) -> dict:
    try:
        assessment = _service().create_assessment(
            claim_type=payload.claim_type, target_date=payload.target_date,
            obs_key=payload.obs_key, credential_id=payload.credential_id,
            area=payload.area, sample_point=payload.sample_point,
            requester=payload.requester, basis_version_id=payload.basis_version_id)
        return {"ok": True, "message": "评估核验已建立（待确认）", "assessment": assessment}
    except TemporalError as exc:
        _raise(exc)


@router.get("/assessments/{assessment_id}")
def get_assessment(assessment_id: str) -> dict:
    assessment = _service().get_assessment(assessment_id)
    if assessment is None:
        raise HTTPException(status_code=404, detail=f"评估不存在：{assessment_id}")
    return {"ok": True, "assessment": assessment}


@router.post("/assessments/{assessment_id}/confirm")
def confirm_assessment(assessment_id: str, payload: ConfirmRequest) -> dict:
    try:
        return _service().confirm_assessment(assessment_id, confirmer=payload.confirmer)
    except TemporalError as exc:
        _raise(exc)


@router.post("/assessments/{assessment_id}/reevaluate")
def reevaluate_assessment(assessment_id: str, payload: ReevaluateRequest) -> dict:
    try:
        return {"ok": True,
                **_service().evaluate_assessment(
                    assessment_id, version_id=payload.version_id)}
    except TemporalError as exc:
        _raise(exc)


@router.post("/observations/{obs_key}/period-recheck")
def plan_period_recheck(obs_key: str, payload: PeriodRecheckRequest) -> dict:
    try:
        return _service().plan_period_recheck(
            obs_key, version_id=payload.version_id, plan_date=payload.plan_date)
    except TemporalError as exc:
        _raise(exc)


@router.get("/rechecks")
def list_rechecks(plan_date: str | None = Query(default=None)) -> dict:
    items = _service().list_rechecks(plan_date=plan_date)
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/reconciliation")
def reconciliation() -> dict:
    return {"ok": True, "counts": _service().reconciliation()}


@router.post("/drill/run")
def run_migration_drill(
    db_path: str | None = Query(default=None),
    reset: bool = Query(default=True),
) -> dict:
    """在本地开发环境执行完整迁移演练（与 scripts/drill_migration.py 同一编排）。

    默认使用 ``backend/var/drill_migration.db``，每次重置以保证可重复；
    返回结构化报告（步骤、28 项断言、场景结论）与中文文本报告。
    """
    target = db_path or os.environ.get(
        "TEMPORAL_DRILL_DB",
        str(Path(__file__).resolve().parents[2] / "var" / "drill_migration.db"),
    )
    report = run_drill(target, reset=reset)
    return {"ok": report.passed, "passed": report.passed,
            "check_total": len(report.checks),
            "check_passed": sum(1 for c in report.checks if c.passed),
            "report": report.to_dict(), "text": report.render_text()}


@router.get("/audit")
def audit_trail(limit: int = Query(default=100, ge=1, le=500)) -> dict:
    return {"ok": True, "items": _service().audit_trail(limit=limit)}
