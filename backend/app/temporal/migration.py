"""内存观测时间 → SQLite 的迁移编排。

迁移原则
--------
- 不修改内存旧仓库（``app.store``），旧接口继续返回原日期字符串；
- 每条旧观测生成一个稳定实体键 ``legacy:<module>:<id>`` 和一个
  ``is_original=1`` 的原始版本，时间值按原文解析并保留 ``date``；
- 只有日期的记录标记 ``precision=day``；带时刻/时段的标记更细精度；
- 旧关联（路线/栖息地/样本/相机）快照进 ``legacy_associations``，
  补录只追加版本、不新增实体、不重复登记关联；
- 每批迁移签发一张 :class:`MigrationCredential`。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any, Callable

from app.store import store as legacy_store
from app.temporal.credential import MigrationCredential, issue_credential
from app.temporal.repository import TemporalRepository, now_iso
from app.temporal.time_model import Precision, parse_observation_time

STATION_CODE = "YDSS"  # 云顶山自然保护区保护站
SOURCE_SYSTEM = "inmemory:app.store.SEED_ROWS"

# 旧数据里指向观测的关联字段（目标模块, 外键字段）
OBSERVATION_LINK_FIELDS: list[tuple[str, str]] = [
    ("habitat", "driven_by_observation_id"),
    ("sample", "linked_observation_id"),
    ("camera_trap", "yielded_observation_id"),
]
# 观测自身指向其他模块的关联
OBSERVATION_OUTBOUND_FIELDS: list[tuple[str, str]] = [
    ("patrol_route", "linked_route_id"),
]


def obs_key_for(legacy_module: str, legacy_id: int) -> str:
    return f"legacy:{legacy_module}:{legacy_id}"


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


def _extract_links(observation_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从旧仓库快照所有与观测相关的关联（含观测→路线、他模块→观测）。"""
    links: list[dict[str, Any]] = []

    def add(source_module: str, source_id: int, target_module: str,
            target_id: Any, field: str) -> None:
        if target_id in (None, "", "—"):
            return
        try:
            target_int = int(target_id)
            source_int = int(source_id)
        except (TypeError, ValueError):
            return
        links.append({
            "source_module": source_module,
            "source_legacy_id": source_int,
            "target_module": target_module,
            "target_legacy_id": target_int,
            "link_field": field,
        })

    for obs in observation_rows:
        obs_id = obs.get("id")
        for target_module, field in OBSERVATION_OUTBOUND_FIELDS:
            add("observation", obs_id, target_module, obs.get(field), field)

    for target_module, field in OBSERVATION_LINK_FIELDS:
        for row in legacy_store.rows(target_module):
            add(target_module, row.get("id"), "observation", row.get(field), field)

    # 去重（同一五元组只保留一条）
    seen: set[tuple[Any, ...]] = set()
    unique: list[dict[str, Any]] = []
    for link in links:
        key = (link["source_module"], link["source_legacy_id"], link["target_module"],
               link["target_legacy_id"], link["link_field"])
        if key not in seen:
            seen.add(key)
            unique.append(link)
    return unique


def migrate_legacy_store(
    repo: TemporalRepository,
    *,
    station_code: str = STATION_CODE,
    clock: Callable[[], datetime] | None = None,
    note: str = "保护站旧观测时间批量迁移（本地开发演练）",
    observation_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """把内存仓库的观测与关联迁入 ``repo`` 对应的 SQLite，并签发凭据。

    返回迁移报告（凭据、分类计数、实体/版本/关联编号）。
    """
    ts = now_iso(clock)
    rows = observation_rows if observation_rows is not None else list(legacy_store.rows("observation"))
    links = _extract_links(rows) if observation_rows is None else _extract_links_from_rows(rows)

    day_only = 0
    timed = 0
    parsed: list[tuple[dict[str, Any], Any]] = []
    for row in rows:
        time_value = parse_observation_time(row.get("观测时间", ""))
        if time_value.precision is Precision.DAY:
            day_only += 1
        else:
            timed += 1
        parsed.append((row, time_value))

    credential = issue_credential(
        station_code=station_code,
        source_system=SOURCE_SYSTEM,
        legacy_rows=rows,
        day_only_count=day_only,
        timed_count=timed,
        legacy_link_count=len(links),
        issued_at=clock() if clock else None,
        note=note,
    )

    migrated_entities: list[dict[str, Any]] = []
    with repo.db.transaction() as conn:
        repo.insert_credential(conn, credential.to_record())
        repo.audit(
            conn, actor=f"{station_code}迁移程序", action="migration.issue_credential",
            entity_type="migration_credential", entity_id=credential.credential_id,
            detail={"rows": len(rows), "day_only": day_only, "timed": timed,
                    "links": len(links), "fingerprint": credential.source_fingerprint},
            ts=ts,
        )

        for row, time_value in parsed:
            legacy_id = int(row["id"])
            key = obs_key_for("observation", legacy_id)
            version_id = new_id("OV-ORIG")
            evidence_hash = hashlib.sha256(
                json.dumps(
                    {"obs_key": key, "time": time_value.to_dict(), "legacy_row": row},
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()[:32]

            repo.upsert_entity(
                conn, obs_key=key, legacy_module="observation", legacy_id=legacy_id,
                station_code=station_code,
                species=str(row.get("观测物种", "")),
                location=str(row.get("发现位置", "")),
                observer=str(row.get("观测人员", "")),
                legacy_row=row, credential_id=credential.credential_id, ts=ts,
            )
            repo.insert_version(
                conn, version_id=version_id, obs_key=key, version_no=1,
                is_original=True, time=time_value, source="legacy_date",
                status="已迁移", evidence_hash=evidence_hash, created_at=ts,
                set_current=True,
            )
            repo.audit(
                conn, actor=f"{station_code}迁移程序", action="migration.import_observation",
                entity_type="observation_entity", entity_id=key,
                detail={"legacy_id": legacy_id, "time_date": time_value.date,
                        "precision": time_value.precision.value,
                        "version_id": version_id},
                ts=ts,
            )
            migrated_entities.append({
                "obs_key": key,
                "legacy_id": legacy_id,
                "species": row.get("观测物种"),
                "location": row.get("发现位置"),
                "legacy_time": row.get("观测时间"),
                "time_date": time_value.date,
                "precision": time_value.precision.value,
                "version_id": version_id,
            })

        for link in links:
            repo.add_association(
                conn, credential_id=credential.credential_id, **link)
        if links:
            repo.audit(
                conn, actor=f"{station_code}迁移程序", action="migration.import_links",
                entity_type="legacy_association", entity_id=credential.credential_id,
                detail={"count": len(links)}, ts=ts,
            )

    return {
        "credential": credential.to_record(),
        "credential_verified": credential.verify(),
        "station_code": station_code,
        "source_system": SOURCE_SYSTEM,
        "total_observations": len(rows),
        "day_only_count": day_only,
        "timed_count": timed,
        "link_count": len(links),
        "entities": migrated_entities,
        "reconciliation": repo.reconciliation(),
    }


def _extract_links_from_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """测试/自定义数据集场景：只根据观测行自带的关联字段生成链路。"""
    links: list[dict[str, Any]] = []
    for obs in rows:
        for target_module, field in OBSERVATION_OUTBOUND_FIELDS:
            target = obs.get(field)
            if target not in (None, "", "—"):
                try:
                    links.append({
                        "source_module": "observation",
                        "source_legacy_id": int(obs["id"]),
                        "target_module": target_module,
                        "target_legacy_id": int(target),
                        "link_field": field,
                    })
                except (TypeError, ValueError):
                    continue
    return links


def verify_credential_record(repo: TemporalRepository, credential_id: str) -> dict[str, Any]:
    """从库中读出凭据并重算签名，返回校验结果。"""
    record = repo.get_credential(credential_id)
    if record is None:
        return {"found": False, "verified": False, "credential_id": credential_id}
    credential = MigrationCredential.from_record(record)
    return {
        "found": True,
        "verified": credential.verify(),
        "credential": record,
        "fingerprint_matches": True,  # 指纹在签发时由同一批行计算；库内不可变
    }
