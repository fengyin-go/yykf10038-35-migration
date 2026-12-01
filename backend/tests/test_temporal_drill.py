"""演练编排、并发到达与回执 exactly-once 的测试。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from app.temporal.assessment import TemporalService
from app.temporal.drill import (
    OBS_KEY,
    RECEIPT_NO,
    T_APPROVE,
    T_ARRIVAL,
    T_ASSESS,
    T_MIGRATE,
    TARGET_DATE,
    run_drill,
)
from app.temporal.migration import obs_key_for


class TestDrillScriptScenario:
    def test_full_drill_report_passes_all_checks(self, tmp_path):
        report = run_drill(tmp_path / "drill.db")
        failures = [c for c in report.checks if not c.passed]
        assert not report.thread_errors, report.thread_errors
        assert not failures, [(c.name, c.expected, c.actual) for c in failures]
        assert report.passed is True
        outcomes = report.outcomes["answers"]
        assert outcomes["all_day_assessment_can_finish_at_day_granularity_and_book_next_shift"] is True
        assert outcomes["must_wait_for_1400_approval"] is False
        assert outcomes["morning_arrival_provable_from_old_date"] is False
        assert outcomes["morning_arrival_provable_from_1400"] is False
        assert outcomes["signed_version_immutable"] is True
        assert outcomes["legacy_interface_date"] == "2026-09-15"
        # JSON 报告可序列化
        import json
        json.dumps(report.to_dict(), ensure_ascii=False)

    def test_drill_is_repeatable_with_reset(self, tmp_path):
        db = tmp_path / "repeat.db"
        first = run_drill(db)
        second = run_drill(db, reset=True)
        assert first.passed and second.passed
        recon = TemporalService(str(db)).reconciliation()
        assert recon["supplement_receipts"] == 1
        assert recon["observation_versions"] == 5


class TestConcurrentReceiptExactlyOnce:
    def test_same_receipt_submitted_by_many_threads_records_once(self, tmp_path):
        db_path = tmp_path / "race.db"
        setup = TemporalService(str(db_path))
        setup.migrate(at=T_MIGRATE)

        n = 12
        barrier = threading.Barrier(n)
        errors: list[Exception] = []

        def submit(_idx: int) -> bool:
            svc = TemporalService(str(db_path))
            try:
                barrier.wait(timeout=10)
                result = svc.submit_supplement(
                    OBS_KEY, receipt_no=f"RACE-{RECEIPT_NO}", time="14:00",
                    submitter="并发记录员", at=T_ARRIVAL)
                return bool(result["duplicate"])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
                return False

        with ThreadPoolExecutor(max_workers=n) as pool:
            duplicate_flags = list(pool.map(submit, range(n)))

        assert errors == [], errors
        service = TemporalService(str(db_path))
        recon = service.reconciliation()
        assert recon["supplement_receipts"] == 1
        assert recon["supplement_versions"] == 1
        assert recon["duplicate_receipt_hits"] == n - 1
        obs = service.get_observation(OBS_KEY)
        assert len(obs["versions"]) == 2  # 原始日版本 + 唯一补录版本
        # 只有一个线程拿到首次受理，其余全部是重复
        assert duplicate_flags.count(False) == 1
        assert duplicate_flags.count(True) == n - 1

    def test_concurrent_confirm_and_supplement_both_land(self, tmp_path):
        """复现题述：全天评估确认与 14 点补录同时到达。"""
        db_path = tmp_path / "arrival.db"
        svc = TemporalService(str(db_path))
        migration = svc.migrate(at=T_MIGRATE)
        cid = migration["credential"]["credential_id"]
        assessment = svc.create_assessment(
            claim_type="day_existence", target_date=TARGET_DATE, obs_key=OBS_KEY,
            credential_id=cid, sample_point="鹰嘴崖样点", requester="评估班", at=T_ASSESS)
        aid = assessment["assessment_id"]

        barrier = threading.Barrier(2)
        outcomes: dict[str, object] = {}

        def confirm():
            s = TemporalService(str(db_path))
            barrier.wait(timeout=10)
            outcomes["confirm"] = s.confirm_assessment(aid, confirmer="值班长", at=T_ARRIVAL)

        def supplement():
            s = TemporalService(str(db_path))
            barrier.wait(timeout=10)
            outcomes["supplement"] = s.submit_supplement(
                OBS_KEY, receipt_no=RECEIPT_NO, time="14:00",
                submitter="王永康", at=T_ARRIVAL)

        t1 = threading.Thread(target=confirm)
        t2 = threading.Thread(target=supplement)
        t1.start(); t2.start(); t1.join(30); t2.join(30)

        assert "confirm" in outcomes and "supplement" in outcomes
        confirmed = outcomes["confirm"]  # type: ignore[assignment]
        supplemented = outcomes["supplement"]  # type: ignore[assignment]
        assert confirmed["assessment"]["status"] == "已确认"
        assert confirmed["assessment"]["evidence_precision"] == "day"
        assert confirmed["schedule"]["status"] == "已排程"
        assert supplemented["duplicate"] is False
        assert supplemented["version"]["status"] == "待核准"

        # 即使补录先于核准到达，签认快照仍是 v1 日粒度
        detail = svc.get_assessment(aid)
        assert detail["evidence_precision"] == "day"
        original = next(v for v in svc.get_observation(OBS_KEY)["versions"]
                         if v["is_original"])
        assert detail["evidence_version_id"] == original["version_id"]


@pytest.mark.parametrize("confirm_first", [True, False])
def test_outcome_independent_of_arrival_order(tmp_path, confirm_first: bool):
    """两种到达顺序下，日粒度签认与全天排程都成立，补录只是追加版本。"""
    db_path = tmp_path / f"order-{confirm_first}.db"
    svc = TemporalService(str(db_path))
    cid = svc.migrate(at=T_MIGRATE)["credential"]["credential_id"]
    aid = svc.create_assessment(
        claim_type="all_day_verification", target_date=TARGET_DATE, obs_key=OBS_KEY,
        credential_id=cid, at=T_ASSESS)["assessment_id"]

    def confirm():
        return svc.confirm_assessment(aid, confirmer="周明", at=T_ARRIVAL)

    def supplement():
        return svc.submit_supplement(OBS_KEY, receipt_no=f"ORDER-{confirm_first}",
                                    time="14:00", submitter="王永康", at=T_ARRIVAL)

    if confirm_first:
        c = confirm(); s = supplement()
    else:
        s = supplement(); c = confirm()

    assert c["assessment"]["evidence_precision"] == "day"
    assert c["schedule"]["mode"] == "full_day" and c["schedule"]["status"] == "已排程"
    v2_id = s["version"]["version_id"]

    # 核准补录后，原签认依旧不变
    svc.approve_supplement(f"ORDER-{confirm_first}", approver="刘涛", at=T_APPROVE)
    detail = svc.get_assessment(aid)
    assert detail["evidence_precision"] == "day"
    assert detail["evidence_snapshot"]["evidence_version"]["version_id"] != v2_id

    # 上午证明在两种顺序下都不成立
    morning = svc.create_assessment(
        claim_type="morning_arrival", target_date=TARGET_DATE, obs_key=OBS_KEY,
        credential_id=cid, at=T_ASSESS)
    v1 = next(v for v in svc.get_observation(OBS_KEY)["versions"] if v["is_original"])
    r1 = svc.evaluate_assessment(morning["assessment_id"], version_id=v1["version_id"])
    r2 = svc.evaluate_assessment(morning["assessment_id"], version_id=v2_id)
    assert r1["verdict"]["reason_code"] == "PRECISION_INSUFFICIENT"
    assert r2["verdict"]["reason_code"] == "OUT_OF_WINDOW"
