"""观测时间精度升级领域包。

把物种观测的「观测时间」从单一日期字符串升级为带精度的结构化值：

- ``day``    只有日期（记录员只填了日期，原粒度必须保留）；
- ``period`` 明确观测时段（上午/下午等，或显式起止分钟）；
- ``minute`` 具体观测时刻（如补登的 14:00）。

旧接口仍可通过 ``ObservationTime.legacy_date`` 投影回原来的 ``YYYY-MM-DD``
日期值，新旧接口并行过渡。
"""
from __future__ import annotations

from app.temporal.time_model import (
    MORNING_WINDOW,
    AFTERNOON_WINDOW,
    ALL_DAY_WINDOW,
    EVENING_WINDOW,
    Precision,
    CoverageVerdict,
    ObservationTime,
    TimeWindow,
    classify_legacy_time_text,
    evaluate_coverage,
    parse_observation_time,
    period_code_for_minute,
)

__all__ = [
    "MORNING_WINDOW",
    "AFTERNOON_WINDOW",
    "ALL_DAY_WINDOW",
    "EVENING_WINDOW",
    "Precision",
    "CoverageVerdict",
    "ObservationTime",
    "TimeWindow",
    "classify_legacy_time_text",
    "evaluate_coverage",
    "parse_observation_time",
    "period_code_for_minute",
]
