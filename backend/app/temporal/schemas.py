"""时间迁移并行接口的请求契约（pydantic v2）。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class MigrateRequest(BaseModel):
    station_code: str = "YDSS"
    note: str = "保护站旧观测时间批量迁移（本地开发环境）"


class SupplementRequest(BaseModel):
    receipt_no: str = Field(..., description="补录回执编号，幂等键；重复提交同一编号只记一次")
    time: str | dict[str, Any] = Field(
        ..., description="具体时刻/时段：'14:00'、'2026-09-15 14:00' 或结构化对象")
    submitter: str = "记录员"


class ApprovalRequest(BaseModel):
    approver: str = "保护站站长"


class AssessmentRequest(BaseModel):
    claim_type: str = Field(..., description="day_existence | all_day_verification | morning_arrival")
    target_date: str
    obs_key: str
    credential_id: str
    area: str = ""
    sample_point: str = ""
    requester: str = "评估班"
    basis_version_id: str | None = None


class ConfirmRequest(BaseModel):
    confirmer: str = "评估班值班长"


class ReevaluateRequest(BaseModel):
    version_id: str | None = None


class PeriodRecheckRequest(BaseModel):
    version_id: str | None = None
    plan_date: str | None = None
