"""时间迁移并行 HTTP 接口测试：新接口完整流程 + 旧接口日期兼容。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.temporal import runtime


@pytest.fixture
def client(tmp_path):
    runtime.configure_temporal(tmp_path / "temporal_api.db")
    with TestClient(app) as c:
        yield c
    runtime.reset_service()


def _migrate(client: TestClient) -> str:
    resp = client.post("/api/temporal/migrate", json={"station_code": "YDSS"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["day_only_count"] == 4
    return body["credential"]["credential_id"]


class TestLegacyParallelCompatibility:
    def test_old_resource_api_still_returns_plain_date(self, client: TestClient):
        _migrate(client)
        resp = client.get("/api/observation/1")
        assert resp.status_code == 200
        row = resp.json()
        assert row["观测时间"] == "2026-09-15"
        assert isinstance(row["观测时间"], str)

    def test_temporal_legacy_projection_returns_same_date(self, client: TestClient):
        _migrate(client)
        resp = client.get("/api/temporal/observations/legacy:observation:1/legacy")
        assert resp.status_code == 200
        assert resp.json()["legacy"]["观测时间"] == "2026-09-15"

    def test_observation_aggregate_shows_two_versions_after_supplement(self, client):
        cid = _migrate(client)
        r = client.post("/api/temporal/assessments", json={
            "claim_type": "day_existence", "target_date": "2026-09-15",
            "obs_key": "legacy:observation:1", "credential_id": cid})
        assert r.status_code == 200
        aid = r.json()["assessment"]["assessment_id"]
        r = client.post(f"/api/temporal/assessments/{aid}/confirm",
                        json={"confirmer": "周明"})
        assert r.status_code == 200
        assert r.json()["assessment"]["evidence_precision"] == "day"

        r = client.post("/api/temporal/observations/legacy:observation:1/supplements", json={
            "receipt_no": "API-RCPT-1", "time": "2026-09-15T14:00",
            "submitter": "王永康"})
        assert r.status_code == 200
        assert r.json()["duplicate"] is False

        agg = client.get("/api/temporal/observations/legacy:observation:1").json()["observation"]
        assert len(agg["versions"]) == 2
        assert agg["versions"][0]["is_original"] is True
        assert agg["versions"][0]["time"]["precision"] == "day"
        assert agg["versions"][1]["time"]["clock"] == "14:00"


class TestCredentialAndAssessmentAPI:
    def test_credential_verify_endpoint(self, client: TestClient):
        cid = _migrate(client)
        resp = client.get(f"/api/temporal/credentials/{cid}")
        assert resp.status_code == 200
        assert resp.json()["verified"] is True

    def test_assessment_with_unknown_credential_rejected(self, client: TestClient):
        _migrate(client)
        resp = client.post("/api/temporal/assessments", json={
            "claim_type": "morning_arrival", "target_date": "2026-09-15",
            "obs_key": "legacy:observation:1", "credential_id": "MIGCRED-NOPE"})
        assert resp.status_code == 404

    def test_full_api_scenario_morning_not_provable_and_schedule(self, client: TestClient):
        cid = _migrate(client)

        # 全天（日粒度）评估 → 确认 → 全天复查
        day = client.post("/api/temporal/assessments", json={
            "claim_type": "day_existence", "target_date": "2026-09-15",
            "obs_key": "legacy:observation:1", "credential_id": cid,
            "sample_point": "鹰嘴崖样点"}).json()["assessment"]
        assert day["verdict"]["reason_code"] == "MATCH"
        confirmed = client.post(f"/api/temporal/assessments/{day['assessment_id']}/confirm",
                                json={"confirmer": "周明"}).json()
        assert confirmed["assessment"]["status"] == "已确认"
        assert confirmed["schedule"]["mode"] == "full_day"
        assert confirmed["schedule"]["plan_date"] == "2026-09-16"

        # 14:00 补录 + 重复回执
        sup = client.post("/api/temporal/observations/legacy:observation:1/supplements", json={
            "receipt_no": "API-DUP-1", "time": "14:00", "submitter": "王永康"}).json()
        assert sup["duplicate"] is False
        dup = client.post("/api/temporal/observations/legacy:observation:1/supplements", json={
            "receipt_no": "API-DUP-1", "time": "14:00", "submitter": "王永康"}).json()
        assert dup["duplicate"] is True
        assert dup["version"]["version_id"] == sup["version"]["version_id"]

        # 核准
        appr = client.post("/api/temporal/supplements/API-DUP-1/approve",
                           json={"approver": "刘涛"}).json()
        assert appr["version"]["status"] == "已核准"
        v2_id = sup["version"]["version_id"]

        # 上午评估：先看日粒度，再看 14:00
        morning = client.post("/api/temporal/assessments", json={
            "claim_type": "morning_arrival", "target_date": "2026-09-15",
            "obs_key": "legacy:observation:1", "credential_id": cid}).json()["assessment"]
        m1 = client.post(f"/api/temporal/assessments/{morning['assessment_id']}/reevaluate",
                         json={}).json()["verdict"]
        assert m1["reason_code"] == "PRECISION_INSUFFICIENT"
        m2 = client.post(f"/api/temporal/assessments/{morning['assessment_id']}/reevaluate",
                         json={"version_id": v2_id}).json()["verdict"]
        assert m2["reason_code"] == "OUT_OF_WINDOW"
        assert m2["supported"] is False

        # 时段备选排期
        plan = client.post("/api/temporal/observations/legacy:observation:1/period-recheck",
                           json={"version_id": v2_id}).json()
        assert plan["schedule"]["mode"] == "period"
        assert plan["schedule"]["status"] == "备选建议"
        assert plan["schedule"]["window_start"] == 720

        # 已签评估快照未被补录改变
        detail = client.get(f"/api/temporal/assessments/{day['assessment_id']}").json()["assessment"]
        assert detail["evidence_precision"] == "day"
        assert detail["evidence_version_id"] == day["basis_version_id"]
        assert detail["evidence_snapshot"]["evidence_version"]["time"]["clock"] is None

        # 对账
        recon = client.get("/api/temporal/reconciliation").json()["counts"]
        assert recon["supplement_receipts"] == 1
        assert recon["duplicate_receipt_hits"] == 1
        assert recon["observation_entities"] == 4
        assert recon["observation_versions"] == 5
        assert recon["full_day_schedules"] == 1

        # 排程列表
        schedules = client.get("/api/temporal/rechecks?plan_date=2026-09-16").json()["items"]
        assert len(schedules) == 2
        assert any(s["mode"] == "full_day" and s["status"] == "已排程" for s in schedules)

    def test_period_recheck_before_approval_rejected(self, client: TestClient):
        cid = _migrate(client)
        sup = client.post("/api/temporal/observations/legacy:observation:1/supplements", json={
            "receipt_no": "PENDING-1", "time": "15:30"}).json()
        resp = client.post("/api/temporal/observations/legacy:observation:1/period-recheck",
                           json={"version_id": sup["version"]["version_id"]})
        assert resp.status_code == 409

    def test_unknown_observation_404(self, client: TestClient):
        _migrate(client)
        resp = client.get("/api/temporal/observations/legacy:observation:999")
        assert resp.status_code == 404

    def test_audit_trail_records_actions(self, client: TestClient):
        _migrate(client)
        resp = client.get("/api/temporal/audit?limit=50")
        assert resp.status_code == 200
        actions = {e["action"] for e in resp.json()["items"]}
        assert "migration.issue_credential" in actions

    def test_drill_run_endpoint_returns_full_report(self, client: TestClient, tmp_path):
        db = tmp_path / "api_drill.db"
        resp = client.post(f"/api/temporal/drill/run?db_path={db}&reset=true")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["passed"] is True
        assert body["check_total"] == body["check_passed"]
        assert len(body["report"]["checks"]) >= 28
        answers = body["report"]["outcomes"]["answers"]
        assert answers["morning_arrival_provable_from_old_date"] is False
        assert answers["morning_arrival_provable_from_1400"] is False
        assert answers["legacy_interface_date"] == "2026-09-15"
        assert "演练总体结果：✅ 全部通过" in body["text"]
