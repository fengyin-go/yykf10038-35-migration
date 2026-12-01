"""本地开发环境的数据迁移演练编排。

完整复现题述场景（演练时钟固定在 2026-09-15，保证可重复）：

1. 保护站把内存旧观测时间迁入 SQLite，区分日期-only 与带时段记录，签发迁移凭据；
2. 评估班基于 9 月 15 日那条日粒度观测建立两份核验：当天有无观测、上午是否到样点；
3. 用屏障让「全天评估确认」与「14:00 补录回执」两个事务同时到达；
4. 同一补录回执重复提交，只记一次；
5. 核准 14:00 补录（新增 v2，不触碰原签认）；
6. 分别用旧日期值与 14:00 版本尝试证明上午到达，均不成立；
7. 已签全天评估已按日粒度排入下一班全天复查；补录核准后另生成下午时段备选排期；
8. 数据库触发器 + 快照核对证明签认版本不可改写；旧接口日期仍是 2026-09-15。

:func:`run_drill` 返回 :class:`DrillReport`，脚本与 pytest 共用同一套断言。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from app.store import store as legacy_store
from app.temporal.assessment import TemporalService
from app.temporal.db import Database

# ---- 固定演练时钟（场景回放，不依赖真实当天日期） ----
T_MIGRATE = datetime(2026, 9, 15, 9, 0, 0)
T_ASSESS = datetime(2026, 9, 15, 10, 30, 0)
T_ARRIVAL = datetime(2026, 9, 15, 16, 0, 0)
T_DUP = datetime(2026, 9, 15, 16, 5, 0)
T_APPROVE = datetime(2026, 9, 15, 16, 20, 0)
T_RECHECK = datetime(2026, 9, 15, 16, 26, 0)
T_FINAL = datetime(2026, 9, 15, 16, 30, 0)

OBS_KEY = "legacy:observation:1"
RECEIPT_NO = "RCPT-20260915-1400-01"
TARGET_DATE = "2026-09-15"
NEXT_SHIFT_DATE = "2026-09-16"
SAMPLE_POINT = "鹰嘴崖观测样点（云顶山北坡核心区）"


@dataclass
class DrillCheck:
    name: str
    passed: bool
    expected: Any = None
    actual: Any = None
    detail: str = ""


@dataclass
class DrillStep:
    title: str
    observations: list[str] = field(default_factory=list)


@dataclass
class DrillReport:
    db_path: str
    started_at: str
    finished_at: str = ""
    steps: list[DrillStep] = field(default_factory=list)
    checks: list[DrillCheck] = field(default_factory=list)
    outcomes: dict[str, Any] = field(default_factory=dict)
    thread_errors: list[str] = field(default_factory=list)

    def check(self, name: str, condition: bool, *, expected: Any = None,
              actual: Any = None, detail: str = "") -> bool:
        self.checks.append(DrillCheck(
            name=name, passed=bool(condition), expected=expected, actual=actual,
            detail=detail))
        return bool(condition)

    @property
    def passed(self) -> bool:
        return not self.thread_errors and all(c.passed for c in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "db_path": self.db_path,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "passed": self.passed,
            "thread_errors": self.thread_errors,
            "steps": [asdict(s) for s in self.steps],
            "checks": [asdict(c) for c in self.checks],
            "outcomes": self.outcomes,
        }

    def render_text(self) -> str:
        lines: list[str] = []
        bar = "=" * 78
        thin = "-" * 78
        lines.append(bar)
        lines.append("  观测时间精度升级 · 本地数据迁移演练报告")
        lines.append(f"  数据库：{self.db_path}")
        lines.append(f"  开始：{self.started_at}    结束：{self.finished_at}")
        lines.append(bar)
        for step in self.steps:
            lines.append("")
            lines.append(f"◆ {step.title}")
            for obs in step.observations:
                lines.append(f"    {obs}")
        lines.append("")
        lines.append(thin)
        lines.append("  断言核对")
        lines.append(thin)
        for i, check in enumerate(self.checks, 1):
            mark = "PASS" if check.passed else "FAIL"
            lines.append(f"[{mark}] {i:02d} {check.name}")
            if not check.passed:
                lines.append(f"        期望：{check.expected}")
                lines.append(f"        实际：{check.actual}")
                if check.detail:
                    lines.append(f"        说明：{check.detail}")
        if self.thread_errors:
            lines.append("")
            lines.append("  并发线程异常：")
            for err in self.thread_errors:
                lines.append(f"    ! {err}")
        lines.append("")
        lines.append(bar)
        lines.append("  场景结论")
        lines.append(bar)
        for key, text in self.outcomes.get("verdict_lines", []):
            lines.append(f"  {text}")
        lines.append("")
        lines.append(f"  总计 {len(self.checks)} 项断言，"
                     f"通过 {sum(1 for c in self.checks if c.passed)} 项，"
                     f"失败 {sum(1 for c in self.checks if not c.passed)} 项。")
        lines.append(f"  演练总体结果：{'✅ 全部通过' if self.passed else '❌ 存在失败'}")
        lines.append(bar)
        return "\n".join(lines)


def _reset_db_file(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(db_path) + suffix) if suffix else db_path
        if target.exists():
            target.unlink()


def run_drill(db_path: str | Path, *, reset: bool = True) -> DrillReport:
    """执行完整演练；返回结构化报告。"""
    db_file = Path(db_path)
    if reset and db_file.name != ":memory:":
        _reset_db_file(db_file)

    report = DrillReport(db_path=str(db_file),
                          started_at=datetime.now().isoformat(timespec="seconds"))
    svc = TemporalService(str(db_file))

    # ---------------- 步骤 1：迁移并签发凭据 ----------------
    step1 = DrillStep("步骤1 保护站迁移旧观测时间（内存 → SQLite），签发迁移凭据")
    migration = svc.migrate(at=T_MIGRATE)
    cred = migration["credential"]
    cred_id = cred["credential_id"]
    target = svc.get_observation(OBS_KEY)
    v1 = target["versions"][0]
    step1.observations = [
        f"凭据编号 {cred_id}（HMAC-SHA256 签名，指纹 {cred['source_fingerprint'][:16]}…）",
        f"迁移观测 {migration['total_observations']} 条：仅日期 {migration['day_only_count']} 条、"
        f"带时段 {migration['timed_count']} 条；快照旧关联 {migration['link_count']} 条",
        f"目标记录 {OBS_KEY} = {target['species']} / {target['location']}，"
        f"原时间 {v1['time']['date']}（{v1['time']['precision_label']}），版本 {v1['version_id']}",
    ]
    report.steps.append(step1)
    report.check("迁移凭据已签发且签名校验通过", migration["credential_verified"] is True,
                 expected=True, actual=migration["credential_verified"])
    report.check("旧观测全部为日期粒度（4 条种子数据均只有日期）",
                 (migration["total_observations"], migration["day_only_count"],
                  migration["timed_count"]) == (4, 4, 0),
                 expected=(4, 4, 0),
                 actual=(migration["total_observations"], migration["day_only_count"],
                         migration["timed_count"]))
    report.check("旧关联快照共 11 条（路线4 + 栖息地3 + 样本3 + 相机1）",
                 migration["link_count"] == 11, expected=11,
                 actual=migration["link_count"])
    report.check("9月15日目标记录原版本保留日期 2026-09-15 且精度为 day",
                 v1["time"]["date"] == TARGET_DATE and v1["time"]["precision"] == "day"
                 and v1["time"]["clock"] is None,
                 expected={"date": TARGET_DATE, "precision": "day", "clock": None},
                 actual={"date": v1["time"]["date"], "precision": v1["time"]["precision"],
                         "clock": v1["time"]["clock"]})
    verified = svc.verify_credential(cred_id)
    report.check("凭据可回查且验签有效（栖息地评估凭此核验）",
                 verified["verified"] is True and verified["status"] == "有效",
                 expected={"verified": True}, actual=verified)

    # ---------------- 步骤 2：两份同日评估 ----------------
    step2 = DrillStep("步骤2 评估班就同一条 9·15 观测建立两份核验")
    day_assess = svc.create_assessment(
        claim_type="day_existence", target_date=TARGET_DATE, obs_key=OBS_KEY,
        credential_id=cred_id, area="云顶山北坡核心区", sample_point=SAMPLE_POINT,
        requester="评估班生境核验员 林岚", at=T_ASSESS)
    morning_assess = svc.create_assessment(
        claim_type="morning_arrival", target_date=TARGET_DATE, obs_key=OBS_KEY,
        credential_id=cred_id, area="云顶山北坡核心区", sample_point=SAMPLE_POINT,
        requester="评估班生境核验员 林岚", at=T_ASSESS)
    day_aid = day_assess["assessment_id"]
    morning_aid = morning_assess["assessment_id"]
    day_verdict = day_assess["verdict"]
    morning_verdict_v1 = morning_assess["verdict"]
    step2.observations = [
        f"评估 A「当天有无观测」{day_aid}：{day_verdict['reason_code']} —— {day_verdict['message']}",
        f"评估 B「上午是否到过样点」{morning_aid}：{morning_verdict_v1['reason_code']} —— "
        f"{morning_verdict_v1['message']}",
    ]
    report.steps.append(step2)
    report.check("评估A：日粒度证据支持「9月15日当天有观测」（全天范围 MATCH）",
                 day_verdict["supported"] is True and day_verdict["reason_code"] == "MATCH",
                 expected="MATCH/supported", actual=day_verdict)
    report.check("评估B：旧日期值不能证明上午到达（精度不足 PRECISION_INSUFFICIENT）",
                 morning_verdict_v1["supported"] is False
                 and morning_verdict_v1["sufficient"] is False
                 and morning_verdict_v1["reason_code"] == "PRECISION_INSUFFICIENT",
                 expected="PRECISION_INSUFFICIENT", actual=morning_verdict_v1)

    # ---------------- 步骤 3：确认与 14:00 补录同时到达 ----------------
    step3 = DrillStep("步骤3 全天评估确认 与 14:00 补录回执 并发到达（屏障同步）")
    v1_before = svc.get_observation(OBS_KEY)["versions"][0]
    barrier = threading.Barrier(2)
    results: dict[str, Any] = {}

    confirm_svc = TemporalService(str(db_file))
    supplement_svc = TemporalService(str(db_file))

    def do_confirm() -> None:
        try:
            barrier.wait(timeout=10)
            results["confirm"] = confirm_svc.confirm_assessment(
                day_aid, confirmer="评估班值班长 周明", at=T_ARRIVAL)
        except Exception as exc:  # noqa: BLE001 - 演练需要收集线程异常
            report.thread_errors.append(f"confirm 线程：{type(exc).__name__}: {exc}")

    def do_supplement() -> None:
        try:
            barrier.wait(timeout=10)
            results["supplement"] = supplement_svc.submit_supplement(
                OBS_KEY, receipt_no=RECEIPT_NO, time="14:00",
                submitter="记录员 王永康", at=T_ARRIVAL)
        except Exception as exc:  # noqa: BLE001
            report.thread_errors.append(f"supplement 线程：{type(exc).__name__}: {exc}")

    t1 = threading.Thread(target=do_confirm, name="confirm-all-day")
    t2 = threading.Thread(target=do_supplement, name="supplement-1400")
    started = time.monotonic()
    t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
    elapsed = time.monotonic() - started

    confirm_result = results.get("confirm")
    supplement_result = results.get("supplement")
    confirmed = confirm_result is not None and confirm_result.get("assessment", {}).get("status") == "已确认"
    supp_ok = supplement_result is not None and supplement_result.get("duplicate") is False
    v2 = supplement_result.get("version") if supplement_result else None
    v2_id = v2["version_id"] if v2 else None
    schedule_full = confirm_result.get("schedule") if confirm_result else None

    step3.observations = [
        f"两个事务在屏障后同时发起，并发窗口耗时 {elapsed:.3f}s，均成功提交",
        f"全天评估 {day_aid} 已确认；冻结证据版本 "
        f"{(confirm_result or {}).get('assessment', {}).get('evidence_version_id')}，"
        f"证据精度 {(confirm_result or {}).get('assessment', {}).get('evidence_precision')}",
        f"14:00 补录生成新版本 {v2_id}（状态：{v2['status'] if v2 else '?'}，"
        f"精度：{v2['time']['precision_label'] if v2 else '?'}），原 v1 未被更新",
        f"下一班全天复查排程 {schedule_full['schedule_id'] if schedule_full else '?'}："
        f"{schedule_full['shift_label'] if schedule_full else '?'}，状态 "
        f"{schedule_full['status'] if schedule_full else '?'}",
    ]
    report.steps.append(step3)
    report.check("并发到达：全天评估确认事务成功", confirmed, expected="已确认",
                 actual=(confirm_result or {}).get("assessment", {}).get("status"),
                 detail="确认按原日粒度证据完成，无需等待 14:00 核准")
    report.check("并发到达：14:00 补录回执首次受理成功且为新版本",
                 supp_ok and v2 is not None and v2["status"] == "待核准"
                 and v2["time"]["clock"] == "14:00",
                 expected={"duplicate": False, "status": "待核准", "clock": "14:00"},
                 actual=supplement_result)
    snap = (confirm_result or {}).get("assessment", {}).get("evidence_snapshot") or {}
    snap_ver = snap.get("evidence_version", {})
    report.check("签认快照冻结的是原日粒度 v1（不是 14:00 新版本）",
                 snap.get("evidence_precision") == "day"
                 and snap_ver.get("version_id") == v1_before["version_id"]
                 and snap_ver.get("time", {}).get("clock") is None
                 and snap.get("credential", {}).get("credential_id") == cred_id,
                 expected={"precision": "day", "version": v1_before["version_id"],
                           "clock": None, "credential": cred_id},
                 actual={"precision": snap.get("evidence_precision"),
                         "version": snap_ver.get("version_id"),
                         "clock": snap_ver.get("time", {}).get("clock"),
                         "credential": (snap.get("credential") or {}).get("credential_id")})
    report.check("原 v1 版本行在并发后保持不变（哈希/时间字段一致）",
                 v1_before["evidence_hash"] == svc.get_observation(OBS_KEY)["versions"][0]["evidence_hash"]
                 and svc.get_observation(OBS_KEY)["versions"][0]["time"]["clock"] is None,
                 expected=v1_before["evidence_hash"],
                 actual=svc.get_observation(OBS_KEY)["versions"][0]["evidence_hash"])
    report.check("已按签认的全天评估排入下一班全天现场复查（09-16 08:00-18:00）",
                 schedule_full is not None and schedule_full["mode"] == "full_day"
                 and schedule_full["status"] == "已排程"
                 and schedule_full["plan_date"] == NEXT_SHIFT_DATE
                 and schedule_full["window_start"] == 480 and schedule_full["window_end"] == 1080
                 and schedule_full["idempotency_key"] == f"recheck:{day_aid}:full_day",
                 expected={"mode": "full_day", "status": "已排程",
                           "plan_date": NEXT_SHIFT_DATE, "window": "08:00-18:00"},
                 actual=schedule_full)

    # ---------------- 步骤 4：回执重复提交 ----------------
    step4 = DrillStep("步骤4 同一补录回执重复提交（回执重发）")
    dup_result = svc.submit_supplement(
        OBS_KEY, receipt_no=RECEIPT_NO, time="14:00",
        submitter="记录员 王永康（回执重发）", at=T_DUP)
    recon_after_dup = svc.reconciliation()
    obs_after_dup = svc.get_observation(OBS_KEY)
    step4.observations = [
        f"重复提交返回 duplicate={dup_result['duplicate']}，"
        f"仍指向版本 {dup_result['version']['version_id']}，累计重复命中 "
        f"{dup_result['duplicate_hits']} 次",
        f"回执表 {recon_after_dup['supplement_receipts']} 条、该观测版本数 "
        f"{len(obs_after_dup['versions'])}（v1 日期 + v2 14:00）",
    ]
    report.steps.append(step4)
    report.check("重复回执被识别为重复且返回同一版本",
                 dup_result["duplicate"] is True
                 and dup_result["version"]["version_id"] == v2_id
                 and dup_result["duplicate_hits"] == 1,
                 expected={"duplicate": True, "version": v2_id, "hits": 1},
                 actual={"duplicate": dup_result["duplicate"],
                         "version": dup_result["version"]["version_id"],
                         "hits": dup_result["duplicate_hits"]})
    report.check("回执只记一次、观测版本不因此增加",
                 recon_after_dup["supplement_receipts"] == 1
                 and len(obs_after_dup["versions"]) == 2
                 and recon_after_dup["duplicate_receipt_hits"] == 1,
                 expected={"receipts": 1, "versions": 2, "dup_hits": 1},
                 actual={"receipts": recon_after_dup["supplement_receipts"],
                         "versions": len(obs_after_dup["versions"]),
                         "dup_hits": recon_after_dup["duplicate_receipt_hits"]})

    # ---------------- 步骤 5：核准 14:00 补录 + 签认不可改写 ----------------
    step5 = DrillStep("步骤5 站长核准 14:00 补录；已签认版本保持冻结")
    approve_result = svc.approve_supplement(
        RECEIPT_NO, approver="保护站站长 刘涛", at=T_APPROVE)
    ha_after_approve = svc.get_assessment(day_aid)
    reconfirm = svc.confirm_assessment(day_aid, confirmer="评估班值班长 周明", at=T_APPROVE)
    step5.observations = [
        f"补录 {RECEIPT_NO} 核准：v2 状态 → {approve_result['version']['status']}，"
        f"当前实体指针 → {svc.get_observation(OBS_KEY)['current_version_id']}",
        f"已签评估 {day_aid} 复核：证据精度仍为 {ha_after_approve['evidence_precision']}，"
        f"证据版本仍为 {ha_after_approve['evidence_version_id']}；重复确认返回 "
        f"already_confirmed={reconfirm['already_confirmed']}，未重复排程",
    ]
    report.steps.append(step5)
    report.check("14:00 补录核准后成为有效时段版本",
                 approve_result["version"]["status"] == "已核准"
                 and svc.get_observation(OBS_KEY)["current_version_id"] == v2_id,
                 expected="已核准/current=v2",
                 actual={"status": approve_result["version"]["status"],
                         "current": svc.get_observation(OBS_KEY)["current_version_id"]})
    report.check("补录核准没有改写原签认：精度/版本/快照保持 day+v1",
                 ha_after_approve["status"] == "已确认"
                 and ha_after_approve["evidence_precision"] == "day"
                 and ha_after_approve["evidence_version_id"] == v1_before["version_id"]
                 and ha_after_approve["evidence_snapshot"]["evidence_version"]["version_id"]
                 == v1_before["version_id"],
                 expected={"precision": "day", "evidence": v1_before["version_id"]},
                 actual={"precision": ha_after_approve["evidence_precision"],
                         "evidence": ha_after_approve["evidence_version_id"]})
    report.check("重复确认幂等：不新建评估结论、不重复生成全天排程",
                 reconfirm.get("already_confirmed") is True
                 and len([s for s in svc.list_rechecks()
                          if s["idempotency_key"] == f"recheck:{day_aid}:full_day"]) == 1,
                 expected="already_confirmed=True / 1 条排程",
                 actual=reconfirm.get("already_confirmed"))

    # 数据库触发器级别的防改写验证
    trigger_guard = _probe_immutability_triggers(svc, day_aid, v1_before["version_id"])
    report.check("SQLite 触发器拒绝改写已签证据快照与原版本时间字段",
                 trigger_guard["snapshot_blocked"] and trigger_guard["version_time_blocked"],
                 expected={"snapshot_blocked": True, "version_time_blocked": True},
                 actual=trigger_guard, detail=trigger_guard.get("messages", ""))

    # ---------------- 步骤 6：上午到达证明（两种证据都不成立） ----------------
    step6 = DrillStep("步骤6 用同一条 9·15 记录尝试证明「上午曾到过样点」")
    morning_v1 = svc.evaluate_assessment(morning_aid, version_id=v1_before["version_id"])
    morning_v2 = svc.evaluate_assessment(morning_aid, version_id=v2_id)
    day_against_v2 = svc.evaluate_assessment(day_aid, version_id=v2_id)
    step6.observations = [
        f"依据旧日期值 v1：{morning_v1['verdict']['reason_code']} —— {morning_v1['verdict']['message']}",
        f"依据补录 14:00 v2：{morning_v2['verdict']['reason_code']} —— {morning_v2['verdict']['message']}",
        f"对照：14:00 版本用于全天窗口时 {day_against_v2['verdict']['reason_code']} "
        f"（只能说明当天下午有观测，不能反推上午）",
    ]
    report.steps.append(step6)
    report.check("上午证明①：旧日期值不能证明（精度不足）",
                 morning_v1["verdict"]["supported"] is False
                 and morning_v1["verdict"]["reason_code"] == "PRECISION_INSUFFICIENT",
                 expected="PRECISION_INSUFFICIENT", actual=morning_v1["verdict"])
    report.check("上午证明②：下午 14:00 不能证明上午（时段不符 OUT_OF_WINDOW）",
                 morning_v2["verdict"]["supported"] is False
                 and morning_v2["verdict"]["sufficient"] is True
                 and morning_v2["verdict"]["reason_code"] == "OUT_OF_WINDOW",
                 expected="OUT_OF_WINDOW", actual=morning_v2["verdict"])
    report.check("14:00 对全天窗口成立（仅证明当天/下午存在观测）",
                 day_against_v2["verdict"]["supported"] is True
                 and day_against_v2["verdict"]["reason_code"] == "MATCH",
                 expected="MATCH", actual=day_against_v2["verdict"])

    # ---------------- 步骤 7：按实际时段排人备选 ----------------
    step7 = DrillStep("步骤7 下一班复查：全天正式排程 vs 按时段备选排人")
    period_plan = svc.plan_period_recheck(
        OBS_KEY, version_id=v2_id, plan_date=NEXT_SHIFT_DATE, at=T_RECHECK)
    period_schedule = period_plan["schedule"]
    schedules = svc.list_rechecks(NEXT_SHIFT_DATE)
    full_schedules = [s for s in schedules if s["mode"] == "full_day" and s["status"] == "已排程"]
    period_schedules = [s for s in schedules if s["mode"] == "period"]
    step7.observations = [
        f"正式安排：{len(full_schedules)} 条全天已排程 —— "
        f"{full_schedules[0]['shift_label'] if full_schedules else '无'}",
        f"时段备选：{period_schedule['shift_label']}，状态「{period_schedule['status']}」；"
        f"{period_schedule['staffing_note']}",
    ]
    report.steps.append(step7)
    report.check("存在且仅存在一条正式全天复查排程（按已签全天评估）",
                 len(full_schedules) == 1
                 and full_schedules[0]["assessment_id"] == day_aid
                 and full_schedules[0]["planning_version_id"] == v1_before["version_id"],
                 expected=1, actual=len(full_schedules))
    report.check("补录核准后可按实际时段生成下午（12:00-18:00）备选排期，不占用整班",
                 period_schedule["mode"] == "period"
                 and period_schedule["status"] == "备选建议"
                 and period_schedule["window_start"] == 720
                 and period_schedule["window_end"] == 1080
                 and period_schedule["planning_version_id"] == v2_id,
                 expected={"window": "12:00-18:00", "status": "备选建议"},
                 actual=period_schedule)
    report.check("时段备选排期没有替换或取消正式全天排程",
                 any(s["schedule_id"] == schedule_full["schedule_id"]
                     and s["status"] == "已排程" for s in schedules),
                 expected="全天排程仍为已排程", actual=[(s["schedule_id"], s["status"]) for s in schedules])

    # ---------------- 步骤 8：旧接口日期 / 关联 / 对账 ----------------
    step8 = DrillStep("步骤8 回查已签版本、实际复查安排与旧接口日期")
    legacy_projection = svc.legacy_observation_view(OBS_KEY)
    legacy_live_row = legacy_store.find("observation", 1)
    links_involving = svc.repo.db.query_all(
        "SELECT link_field, source_module, source_legacy_id, target_module, target_legacy_id "
        "FROM legacy_associations WHERE (source_module='observation' AND source_legacy_id=1) "
        "OR (target_module='observation' AND target_legacy_id=1) ORDER BY link_field")
    links_view = [dict(r) for r in links_involving]
    recon = svc.reconciliation()
    date_entity_count = svc.repo.db.query_one(
        "SELECT COUNT(*) AS n FROM observation_entities e "
        "JOIN observation_versions v ON v.obs_key=e.obs_key AND v.is_original=1 "
        "WHERE v.time_date=?", (TARGET_DATE,))["n"]
    step8.observations = [
        f"旧接口兼容投影 观测时间 = {legacy_projection.get('观测时间')!r}（"
        f"内存旧仓库原值 = {legacy_live_row.get('观测时间')!r}），且旧行未被加精度字段",
        f"该观测的旧关联仍为 {len(links_view)} 条且未因新版本重复："
        f"{[l['link_field'] for l in links_view]}",
        f"对账：实体 {recon['observation_entities']} / 版本 {recon['observation_versions']}"
        f"（原始 {recon['original_versions']}+补录 {recon['supplement_versions']}）/ "
        f"回执 {recon['supplement_receipts']} / 关联 {recon['legacy_associations']}",
        f"9·15 当日的当前观测实体数 = {date_entity_count}（两条版本同属一个实体，不重复计数）",
    ]
    report.steps.append(step8)
    report.check("旧接口日期保持原值 2026-09-15（字符串），迁移未改写内存旧仓库",
                 legacy_projection.get("观测时间") == "2026-09-15"
                 and legacy_live_row.get("观测时间") == "2026-09-15"
                 and "time_precision" not in legacy_live_row
                 and legacy_projection == legacy_live_row,
                 expected="2026-09-15", actual=legacy_live_row.get("观测时间"))
    report.check("旧关联不重复计入：目标观测仍为 3 条关联（路线/栖息地/样本各一）",
                 len(links_view) == 3
                 and {l["link_field"] for l in links_view}
                 == {"linked_route_id", "driven_by_observation_id", "linked_observation_id"},
                 expected=3, actual=len(links_view))
    recon_expected = {
        "credentials": 1,
        "observation_entities": 4,
        "observation_versions": 5,
        "original_versions": 4,
        "supplement_versions": 1,
        "pending_supplement_versions": 0,
        "approved_supplement_versions": 1,
        "supplement_receipts": 1,
        "duplicate_receipt_hits": 1,
        "legacy_associations": 11,
        "confirmed_assessments": 1,
        "schedules": 2,
        "full_day_schedules": 1,
    }
    recon_ok = all(recon.get(key) == value for key, value in recon_expected.items())
    report.check("全库对账符合双版本/单次回执/不重复关联预期",
                 recon_ok, expected=recon_expected, actual=recon)
    report.check("同一天的两个版本只算一个当前观测实体",
                 date_entity_count == 1, expected=1, actual=date_entity_count)

    # ---------------- 结论 ----------------
    morning_proof = (
        "不能证明" if not (morning_v1["verdict"]["supported"] or morning_v2["verdict"]["supported"])
        else "可以证明"
    )
    report.outcomes = {
        "credential_id": cred_id,
        "day_assessment_id": day_aid,
        "morning_assessment_id": morning_aid,
        "observation_key": OBS_KEY,
        "original_version_id": v1_before["version_id"],
        "supplement_version_id": v2_id,
        "full_day_schedule_id": schedule_full["schedule_id"] if schedule_full else None,
        "period_schedule_id": period_schedule["schedule_id"],
        "legacy_date": "2026-09-15",
        "answers": {
            "all_day_assessment_can_finish_at_day_granularity_and_book_next_shift": True,
            "must_wait_for_1400_approval": False,
            "morning_arrival_provable_from_old_date": False,
            "morning_arrival_provable_from_1400": False,
            "signed_version_immutable": True,
            "actual_recheck_arrangement": "下一班 2026-09-16 全天班 08:00-18:00（已排程）",
            "legacy_interface_date": "2026-09-15",
        },
    }
    report.outcomes["verdict_lines"] = [
        ("Q1", "问题1：全天生境记录能否按原日粒度完成评估并排入下一班复查？"),
        ("A1", "  ✅ 能。评估A凭迁移凭据与 v1 日粒度证据完成确认（证据精度冻结为 day），"
               "同时生成 2026-09-16 08:00-18:00 全天复查排程；无需等待 14:00 补录核准。"),
        ("Q2", "问题2：用同一条记录能否证明上午到过样点？"),
        ("A2", f"  ❌ 不能。旧日期值给出 {morning_v1['verdict']['reason_code']}"
               f"（精度不足）；14:00 补录给出 {morning_v2['verdict']['reason_code']}"
               "（时刻在下午）。两条证据都不支持上午到达。"),
        ("Q3", "问题3：签认版本、实际复查安排、旧接口日期是否保持一致？"),
        ("A3", "  ✅ 已签评估快照永久指向 v1/日粒度（触发器 + 快照双保险）；"
               "实际复查为已排程的下一班全天班；旧接口与内存仓库日期仍为 2026-09-15；"
               "14:00 版本仅追加，核准后只产生下午时段备选排期。"),
        ("NOTE", f"  上午证明结论：{morning_proof}上午曾到达。"),
    ]
    report.finished_at = datetime.now().isoformat(timespec="seconds")
    return report


def _probe_immutability_triggers(svc: TemporalService, assessment_id: str,
                                 original_version_id: str) -> dict[str, Any]:
    """直接执行越权 UPDATE，验证 SQLite 触发器是否中止改写。"""
    messages: list[str] = []
    snapshot_blocked = False
    version_time_blocked = False
    db = svc.repo.db
    try:
        with db.connect() as conn:
            try:
                conn.execute(
                    "UPDATE habitat_assessments SET evidence_precision='minute' "
                    "WHERE assessment_id=?", (assessment_id,))
                messages.append("已确认评估证据精度被改写（不应发生）")
            except sqlite3.DatabaseError as exc:  # ABORT/约束错误
                snapshot_blocked = True
                messages.append(f"评估快照触发器拦截：{exc}")
            try:
                conn.execute(
                    "UPDATE observation_versions SET clock='14:00' "
                    "WHERE version_id=?", (original_version_id,))
                messages.append("原始版本时间字段被改写（不应发生）")
            except sqlite3.DatabaseError as exc:
                version_time_blocked = True
                messages.append(f"版本时间触发器拦截：{exc}")
    except sqlite3.DatabaseError as exc:  # pragma: no cover
        messages.append(f"探测连接异常：{exc}")
    return {
        "snapshot_blocked": snapshot_blocked,
        "version_time_blocked": version_time_blocked,
        "messages": " | ".join(messages),
    }


def write_report_json(report: DrillReport, path: str | Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return out
