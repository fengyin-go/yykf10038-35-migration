"""观测时刻迁移凭据。

保护站把内存里的旧观测时间迁入数据库时，每一批迁移签发一张凭据：

- 凭据记录迁移来源、行数、日期粒度/带时段分类计数、旧关联数；
- ``source_fingerprint`` 是被迁移旧观测行的规范化 SHA-256 指纹；
- ``credential_hash`` 是对凭据规范化载荷的 HMAC-SHA256（本地演练固定开发
  pepper；生产环境应改为从 KMS/环境变量读取密钥）。

栖息地评估持有凭据编号即可回查：迁移是否忠实、批次覆盖了哪些记录，
并把凭据编号与哈希冻结进评估的证据快照。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

# 仅用于本地开发演练的固定 pepper；不是生产密钥管理方案。
LOCAL_DEV_PEPPER = "eco-patrol-local-dev:observation-time-migration:v1"

CREDENTIAL_STATUS_ACTIVE = "有效"
CREDENTIAL_STATUS_REVOKED = "已作废"


def canonical_json(payload: Any) -> str:
    """确定性 JSON：排序键、不转义中文、分隔符紧凑。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fingerprint_rows(rows: list[dict[str, Any]]) -> str:
    """对旧观测行做规范化指纹（按 id 排序，消除内存顺序影响）。"""
    ordered = sorted(rows, key=lambda r: int(r.get("id", 0)))
    return sha256_text(canonical_json(ordered))


def new_credential_id(station_code: str, issued_at: datetime) -> str:
    stamp = issued_at.strftime("%Y%m%d%H%M%S")
    suffix = uuid.uuid4().hex[:8].upper()
    return f"MIGCRED-{station_code}-{stamp}-{suffix}"


@dataclass
class MigrationCredential:
    credential_id: str
    station_code: str
    issued_at: str
    source_system: str
    legacy_observation_count: int
    day_only_count: int
    timed_count: int
    legacy_link_count: int
    source_fingerprint: str
    credential_hash: str
    status: str = CREDENTIAL_STATUS_ACTIVE
    note: str = ""
    pepper: str = field(default=LOCAL_DEV_PEPPER, repr=False)

    # --- 签名 / 校验 -------------------------------------------------
    def signing_payload(self) -> dict[str, Any]:
        """参与签名的字段（不含 credential_hash 自身与 pepper）。"""
        return {
            "credential_id": self.credential_id,
            "station_code": self.station_code,
            "issued_at": self.issued_at,
            "source_system": self.source_system,
            "legacy_observation_count": self.legacy_observation_count,
            "day_only_count": self.day_only_count,
            "timed_count": self.timed_count,
            "legacy_link_count": self.legacy_link_count,
            "source_fingerprint": self.source_fingerprint,
            "status": self.status,
            "note": self.note,
        }

    def compute_hash(self) -> str:
        body = canonical_json(self.signing_payload())
        return hmac.new(self.pepper.encode("utf-8"), body.encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def verify(self, *, pepper: str | None = None) -> bool:
        """重算 HMAC 并常量时间比较，同时检查凭据状态。"""
        expected = hmac.new(
            (pepper or self.pepper).encode("utf-8"),
            canonical_json(self.signing_payload()).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, self.credential_hash) and \
            self.status == CREDENTIAL_STATUS_ACTIVE

    def to_record(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_record(cls, record: dict[str, Any], *, pepper: str = LOCAL_DEV_PEPPER) -> "MigrationCredential":
        return cls(
            credential_id=record["credential_id"],
            station_code=record["station_code"],
            issued_at=record["issued_at"],
            source_system=record["source_system"],
            legacy_observation_count=int(record["legacy_observation_count"]),
            day_only_count=int(record["day_only_count"]),
            timed_count=int(record["timed_count"]),
            legacy_link_count=int(record["legacy_link_count"]),
            source_fingerprint=record["source_fingerprint"],
            credential_hash=record["credential_hash"],
            status=record.get("status", CREDENTIAL_STATUS_ACTIVE),
            note=record.get("note", ""),
            pepper=pepper,
        )


def issue_credential(
    *,
    station_code: str,
    source_system: str,
    legacy_rows: list[dict[str, Any]],
    day_only_count: int,
    timed_count: int,
    legacy_link_count: int,
    issued_at: datetime | None = None,
    note: str = "",
    pepper: str = LOCAL_DEV_PEPPER,
) -> MigrationCredential:
    """签发一张迁移凭据（自动计算指纹与 HMAC）。"""
    when = issued_at or datetime.now(timezone.utc).astimezone()
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    issued_iso = when.isoformat(timespec="seconds")
    credential = MigrationCredential(
        credential_id=new_credential_id(station_code, when),
        station_code=station_code,
        issued_at=issued_iso,
        source_system=source_system,
        legacy_observation_count=len(legacy_rows),
        day_only_count=day_only_count,
        timed_count=timed_count,
        legacy_link_count=legacy_link_count,
        source_fingerprint=fingerprint_rows(legacy_rows),
        credential_hash="",
        note=note,
        pepper=pepper,
    )
    credential.credential_hash = credential.compute_hash()
    return credential
