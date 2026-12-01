"""观测时间值对象与时段覆盖判定的单元测试。"""
from __future__ import annotations

import pytest

from app.temporal.time_model import (
    Precision,
    TimeWindow,
    evaluate_coverage,
    parse_observation_time,
    period_code_for_minute,
    to_minutes,
)

DATE = "2026-09-15"


class TestParseObservationTime:
    def test_plain_date_is_day_precision_and_keeps_date(self):
        t = parse_observation_time("2026-09-15")
        assert t.precision is Precision.DAY
        assert t.date == DATE
        assert t.legacy_date == DATE
        assert t.clock is None

    def test_datetime_text_is_minute_precision(self):
        t = parse_observation_time("2026-09-15 14:00")
        assert t.precision is Precision.MINUTE
        assert t.date == DATE
        assert t.clock == "14:00"
        assert t.period_code is None  # 由判定层按分钟推导

    def test_iso_t_separator(self):
        t = parse_observation_time("2026-09-15T09:30")
        assert t.precision is Precision.MINUTE
        assert t.clock == "09:30"

    def test_clock_only_uses_fallback_date(self):
        t = parse_observation_time("14:00", fallback_date=DATE)
        assert t.date == DATE
        assert t.precision is Precision.MINUTE
        assert t.clock == "14:00"

    def test_structured_period_morning(self):
        t = parse_observation_time({"date": DATE, "period_code": "morning"})
        assert t.precision is Precision.PERIOD
        assert (t.window_start, t.window_end) == (360, 720)

    def test_structured_explicit_window(self):
        t = parse_observation_time({"date": DATE, "precision": "period",
                                    "start": "07:00", "end": "11:30"})
        assert t.window_start == 420
        assert t.window_end == 690

    def test_unparseable_raises(self):
        with pytest.raises(ValueError):
            parse_observation_time("某个未知时间")

    def test_invalid_clock_rejected(self):
        with pytest.raises(ValueError):
            parse_observation_time("25:00", fallback_date=DATE)


class TestPeriodBounds:
    @pytest.mark.parametrize("minute,code", [
        (6 * 60, "morning"),       # 06:00 含起点
        (11 * 60 + 59, "morning"),
        (12 * 60, "afternoon"),    # 12:00 起算下午
        (14 * 60, "afternoon"),    # 题述 14 点
        (17 * 60 + 59, "afternoon"),
        (18 * 60, "evening"),
        (22 * 60, "night"),
    ])
    def test_period_code_for_minute(self, minute, code):
        assert period_code_for_minute(minute) == code

    def test_to_minutes(self):
        assert to_minutes("14:00") == 840


class TestCoverage:
    def test_day_record_covers_all_day(self):
        t = parse_observation_time(DATE)
        verdict = evaluate_coverage(TimeWindow.all_day(DATE), t)
        assert verdict.supported is True
        assert verdict.reason_code == "MATCH"
        assert verdict.precision == "day"

    def test_day_record_cannot_prove_morning(self):
        t = parse_observation_time(DATE)
        verdict = evaluate_coverage(TimeWindow.morning(DATE), t)
        assert verdict.supported is False
        assert verdict.sufficient is False
        assert verdict.reason_code == "PRECISION_INSUFFICIENT"
        assert "日期粒度" in verdict.message

    def test_1400_cannot_prove_morning_but_is_definite_out_of_window(self):
        t = parse_observation_time("14:00", fallback_date=DATE)
        verdict = evaluate_coverage(TimeWindow.morning(DATE), t)
        assert verdict.supported is False
        assert verdict.sufficient is True  # 精度足够，结论是“不在上午”
        assert verdict.reason_code == "OUT_OF_WINDOW"
        assert "14:00" in verdict.message and "下午" in verdict.message

    def test_1400_matches_afternoon_window(self):
        t = parse_observation_time("14:00", fallback_date=DATE)
        verdict = evaluate_coverage(TimeWindow.afternoon(DATE), t)
        assert verdict.supported is True
        assert verdict.reason_code == "MATCH"

    def test_1400_matches_all_day(self):
        t = parse_observation_time("2026-09-15 14:00")
        verdict = evaluate_coverage(TimeWindow.all_day(DATE), t)
        assert verdict.supported is True
        assert verdict.reason_code == "MATCH"

    def test_explicit_morning_period_covers_morning(self):
        t = parse_observation_time({"date": DATE, "period_code": "morning"})
        verdict = evaluate_coverage(TimeWindow.morning(DATE), t)
        assert verdict.supported is True
        assert verdict.reason_code == "MATCH"
        assert verdict.overlap_minutes == 360

    def test_afternoon_period_does_not_overlap_morning(self):
        t = parse_observation_time({"date": DATE, "period_code": "afternoon"})
        verdict = evaluate_coverage(TimeWindow.morning(DATE), t)
        assert verdict.supported is False
        assert verdict.reason_code == "OUT_OF_WINDOW"
        assert verdict.overlap_minutes == 0

    def test_date_mismatch(self):
        t = parse_observation_time("2026-09-16")
        verdict = evaluate_coverage(TimeWindow.morning(DATE), t)
        assert verdict.reason_code == "OUT_OF_DATE"
        assert verdict.supported is False

    def test_window_validation(self):
        with pytest.raises(ValueError):
            TimeWindow(date="2026-09-15", start_minute=720, end_minute=360)
        with pytest.raises(ValueError):
            TimeWindow(date="2026/09/15")
