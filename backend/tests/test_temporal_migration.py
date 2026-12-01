"""内存 → SQLite 迁移与迁移凭据测试。"""
from __future__ import annotations

from datetime import datetime

import pytest

from app.temporal.assessment import TemporalService
from app.temporal.credential import MigrationCredential
from app.temporal.db import Database
from app.temporal.migration import obs_key_for


@pytest.fixture
def service(tmp_path) -> TemporalService:
    return TemporalService(str(tmp_path / "migration.db"))


class TestMigrationFromLegacyStore:
    def test_migrate_seed_observations_classifies_all_as_day_only(self, service):
        result = service.migrate(at=datetime(2026, 9, 15, 9, 0))
        assert result["total_observations"] == 4
        assert result["day_only_count"] == 4
        assert result["timed_count"] == 0
        assert result["link_count"] == 11
        assert result["credential_verified"] is True

    def test_credential_record_persisted_and_verifiable(self, service):
        result = service.migrate()
        cid = result["credential"]["credential_id"]
        checked = service.verify_credential(cid)
        assert checked["verified"] is True
        assert checked["counts"]["day_only_count"] == 4
        record = service.repo.get_credential(cid)
        credential = MigrationCredential.from_record(record)
        assert credential.verify() is True

    def test_tampered_credential_hash_fails_verification(self, service):
        result = service.migrate()
        cid = result["credential"]["credential_id"]
        with service.repo.db.transaction() as conn:
            conn.execute(
                "UPDATE migration_credentials SET credential_hash='deadbeef' WHERE credential_id=?",
                (cid,))
        checked = service.verify_credential(cid)
        assert checked["verified"] is False

    def test_target_sept15_observation_has_original_day_version(self, service):
        service.migrate()
        obs = service.get_observation(obs_key_for("observation", 1))
        assert obs["species"] == "川金丝猴"
        assert len(obs["versions"]) == 1
        original = obs["versions"][0]
        assert original["is_original"] is True
        assert original["time"]["date"] == "2026-09-15"
        assert original["time"]["precision"] == "day"
        assert original["status"] == "已迁移"
        # 旧行原样快照，旧字段名与日期值都在
        assert obs["legacy_view"]["观测时间"] == "2026-09-15"
        assert obs["legacy_view"]["观测物种"] == "川金丝猴"

    def test_legacy_store_is_not_mutated_by_migration(self, service):
        from app.store import store

        before = dict(store.find("observation", 1))
        service.migrate()
        after = store.find("observation", 1)
        assert after == before
        assert after["观测时间"] == "2026-09-15"
        assert "time_precision" not in after

    def test_associations_snapshot_are_unique_and_link_targets(self, service):
        service.migrate()
        links = service.repo.db.query_all(
            "SELECT * FROM legacy_associations WHERE target_module='observation' "
            "AND target_legacy_id=1")
        fields = {r["link_field"] for r in links}
        assert fields == {"driven_by_observation_id", "linked_observation_id"}
        # 唯一约束：重复写入同一关联被忽略
        cid = service.repo.list_credentials()[0]["credential_id"]
        with service.repo.db.transaction() as conn:
            service.repo.add_association(
                conn, source_module="habitat", source_legacy_id=1,
                target_module="observation", target_legacy_id=1,
                link_field="driven_by_observation_id", credential_id=cid)
        assert service.repo.count_associations() == 11


class TestMigrationClassificationWithTimedRows:
    def test_row_with_clock_is_classified_timed(self, service):
        rows = [{
            "id": 901, "观测物种": "测试物种", "观测数量": 1,
            "发现位置": "测试样点", "观测时间": "2026-09-15 14:00",
            "观测人员": "记录员", "linked_route_id": None,
        }]
        result = service.migrate(observation_rows=rows)
        assert result["total_observations"] == 1
        assert result["day_only_count"] == 0
        assert result["timed_count"] == 1
        obs = service.get_observation(obs_key_for("observation", 901))
        assert obs["versions"][0]["time"]["precision"] == "minute"
        assert obs["versions"][0]["time"]["clock"] == "14:00"
        # 日期粒度仍然保留在结构化值与旧投影里
        assert obs["versions"][0]["time"]["date"] == "2026-09-15"
        assert obs["legacy_view"]["观测时间"] == "2026-09-15 14:00"

    def test_migration_creates_sqlite_file_and_tables(self, tmp_path):
        db_path = tmp_path / "nested" / "deep" / "t.db"
        db = Database(db_path)
        db._init_schema()
        tables = {r[0] for r in db.query_all(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"migration_credentials", "observation_entities", "observation_versions",
                "supplement_receipts", "habitat_assessments", "recheck_schedules",
                "audit_events", "legacy_associations"} <= tables
        assert db_path.exists()
