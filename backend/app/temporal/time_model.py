"""观测时间值对象与时段覆盖判定。

设计要点
--------
1. ``date``（YYYY-MM-DD）始终存在 —— 记录员原填的日期粒度被原样保留，
   旧接口 ``观测时间`` 字段继续输出这个日期字符串。
2. ``precision`` 标明证据实际精度：日期 / 时段 / 时刻。
3. 覆盖判定把「精度不足」与「时段不符」区分开：
   - 只有日期的记录无法证明上午到过样点（``PRECISION_INSUFFICIENT``）；
   - 14:00 的具体时刻精度足够，但落在下午，同样不能证明上午
     （``OUT_OF_WINDOW``）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
# 支持 2026-09-15 14:00 / 2026-09-15T14:00 / 2026/9/15 14:00 等写法
DATETIME_RE = re.compile(
    r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?$"
)
CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

MINUTES_PER_DAY = 24 * 60


class Precision(str, Enum):
    """观测时间的证据精度等级（粒度从粗到细）。"""

    DAY = "day"            # 仅日期：2026-09-15
    PERIOD = "period"      # 明确时段：上午 / 下午 / 显式起止
    MINUTE = "minute"      # 具体时刻：14:00

    @property
    def label(self) -> str:
        return {"day": "日期粒度", "period": "时段粒度", "minute": "时刻粒度"}[self.value]


# 标准观测时段（分钟数，左闭右开；跨午夜的夜间时段在判定时按当日边界处理）
PERIOD_BOUNDS: dict[str, tuple[int, int]] = {
    "morning": (6 * 60, 12 * 60),        # 上午 06:00–12:00
    "afternoon": (12 * 60, 18 * 60),    # 下午 12:00–18:00
    "evening": (18 * 60, 22 * 60),      # 傍晚 18:00–22:00
    "night": (22 * 60, 24 * 60),        # 夜间 22:00–24:00
    "all_day": (0, MINUTES_PER_DAY),    # 全天 00:00–24:00
}

PERIOD_LABELS = {
    "morning": "上午(06:00-12:00)",
    "afternoon": "下午(12:00-18:00)",
    "evening": "傍晚(18:00-22:00)",
    "night": "夜间(22:00-24:00)",
    "all_day": "全天(00:00-24:00)",
}


def to_minutes(clock: str) -> int:
    """把 ``HH:MM`` 换算成从 00:00 起的分钟数。"""
    match = CLOCK_RE.match(clock.strip())
    if not match:
        raise ValueError(f"无法解析时刻：{clock!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"时刻超出范围：{clock!r}")
    return hour * 60 + minute


def minutes_to_clock(minutes: int) -> str:
    minutes %= MINUTES_PER_DAY
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def period_code_for_minute(minute: int) -> str:
    """按分钟数归属标准时段（14:00 → afternoon）。"""
    for code, (start, end) in PERIOD_BOUNDS.items():
        if code == "all_day":
            continue
        if start <= minute < end:
            return code
    return "all_day"


@dataclass(frozen=True)
class TimeWindow:
    """判定用的时间范围：某日期内的 ``[start_minute, end_minute)``。"""

    date: str
    start_minute: int = 0
    end_minute: int = MINUTES_PER_DAY

    def __post_init__(self) -> None:
        if not DATE_RE.match(self.date):
            raise ValueError(f"日期格式应为 YYYY-MM-DD：{self.date!r}")
        if not (0 <= self.start_minute < self.end_minute <= MINUTES_PER_DAY):
            raise ValueError("时间窗口需满足 0 <= start < end <= 1440")

    @property
    def start_clock(self) -> str:
        return minutes_to_clock(self.start_minute)

    @property
    def end_clock(self) -> str:
        return "24:00" if self.end_minute == MINUTES_PER_DAY else minutes_to_clock(self.end_minute)

    @property
    def is_all_day(self) -> bool:
        return self.start_minute == 0 and self.end_minute == MINUTES_PER_DAY

    def contains_minute(self, minute: int) -> bool:
        return self.start_minute <= minute < self.end_minute

    def overlap_minutes(self, other_start: int, other_end: int) -> int:
        return max(0, min(self.end_minute, other_end) - max(self.start_minute, other_start))

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "start": self.start_clock,
            "end": self.end_clock,
            "start_minute": self.start_minute,
            "end_minute": self.end_minute,
        }

    @classmethod
    def morning(cls, date: str) -> "TimeWindow":
        start, end = PERIOD_BOUNDS["morning"]
        return cls(date=date, start_minute=start, end_minute=end)

    @classmethod
    def afternoon(cls, date: str) -> "TimeWindow":
        start, end = PERIOD_BOUNDS["afternoon"]
        return cls(date=date, start_minute=start, end_minute=end)

    @classmethod
    def all_day(cls, date: str) -> "TimeWindow":
        return cls(date=date)


MORNING_WINDOW = TimeWindow.morning("1970-01-01")  # 仅用于复用边界常量
AFTERNOON_WINDOW = TimeWindow.afternoon("1970-01-01")
ALL_DAY_WINDOW = TimeWindow.all_day("1970-01-01")
EVENING_WINDOW = TimeWindow(date="1970-01-01", **{"start_minute": PERIOD_BOUNDS["evening"][0],
                                                   "end_minute": PERIOD_BOUNDS["evening"][1]})


@dataclass(frozen=True)
class ObservationTime:
    """升级后的观测时间值：永远保留日期，精度决定日内信息多少。"""

    date: str
    precision: Precision
    raw: str = ""
    clock: str | None = None
    period_code: str | None = None
    window_start: int | None = None
    window_end: int | None = None

    def __post_init__(self) -> None:
        if not DATE_RE.match(self.date):
            raise ValueError(f"日期格式应为 YYYY-MM-DD：{self.date!r}")
        if isinstance(self.precision, str):
            object.__setattr__(self, "precision", Precision(self.precision))
        if self.precision is Precision.MINUTE:
            if self.clock is None:
                raise ValueError("时刻精度必须提供 clock（HH:MM）")
            to_minutes(self.clock)  # 校验
        if self.precision is Precision.PERIOD:
            if self.window_start is None or self.window_end is None:
                if self.period_code not in PERIOD_BOUNDS:
                    raise ValueError("时段精度必须提供 period_code 或显式起止")
                start, end = PERIOD_BOUNDS[self.period_code]
                object.__setattr__(self, "window_start", start)
                object.__setattr__(self, "window_end", end)
            elif not (0 <= self.window_start < self.window_end <= MINUTES_PER_DAY):
                raise ValueError("时段起止非法")

    @property
    def legacy_date(self) -> str:
        """旧接口兼容投影：始终返回原日期粒度字符串。"""
        return self.date

    @property
    def period_window(self) -> tuple[int, int] | None:
        if self.precision is Precision.PERIOD and self.window_start is not None:
            return self.window_start, self.window_end or MINUTES_PER_DAY
        if self.precision is Precision.MINUTE and self.clock is not None:
            minute = to_minutes(self.clock)
            code = period_code_for_minute(minute)
            return PERIOD_BOUNDS[code]
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "precision": self.precision.value,
            "precision_label": self.precision.label,
            "raw": self.raw,
            "clock": self.clock,
            "period_code": self.period_code
            or (period_code_for_minute(to_minutes(self.clock)) if self.clock else None),
            "window": (
                {
                    "start": minutes_to_clock(self.window_start),
                    "end": "24:00" if self.window_end == MINUTES_PER_DAY else minutes_to_clock(self.window_end or 0),
                }
                if self.window_start is not None
                else None
            ),
            # 旧接口字段投影
            "legacy_观测时间": self.date,
        }


@dataclass(frozen=True)
class CoverageVerdict:
    """一次时段范围核验的结论。"""

    supported: bool          # 现有证据是否支持「在该范围内到过样点」
    sufficient: bool         # 证据精度是否足以回答该范围问题
    reason_code: str         # MATCH / OUT_OF_DATE / OUT_OF_WINDOW / PRECISION_INSUFFICIENT
    message: str
    overlap_minutes: int = 0
    precision: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "supported": self.supported,
            "sufficient": self.sufficient,
            "reason_code": self.reason_code,
            "message": self.message,
            "overlap_minutes": self.overlap_minutes,
            "precision": self.precision,
        }


def classify_legacy_time_text(text: str) -> Precision:
    """识别旧内存数据里 ``观测时间`` 文本的精度。"""
    value = (text or "").strip()
    if DATETIME_RE.match(value):
        return Precision.MINUTE
    if DATE_RE.match(value):
        return Precision.DAY
    # 无法解析的旧值按最粗的日期粒度处理，迁移时保留原文并标记
    return Precision.DAY


def parse_observation_time(
    value: str | dict[str, Any] | ObservationTime,
    *,
    fallback_date: str | None = None,
) -> ObservationTime:
    """把多种输入解析成 :class:`ObservationTime`。

    接受：
    - 旧日期字符串 ``"2026-09-15"``；
    - 日期时间字符串 ``"2026-09-15 14:00"`` / ISO ``T`` 形式；
    - 结构化 dict（``date`` / ``clock`` / ``period_code`` / ``start`` / ``end``）；
    - 已是 ``ObservationTime`` 的对象。
    """
    if isinstance(value, ObservationTime):
        return value

    if isinstance(value, dict):
        date = str(value.get("date") or fallback_date or "").strip()
        precision_raw = value.get("precision")
        clock = value.get("clock")
        period_code = value.get("period_code")
        start = value.get("start") or value.get("window_start")
        end = value.get("end") or value.get("window_end")
        if precision_raw:
            precision = Precision(str(precision_raw))
        elif clock:
            precision = Precision.MINUTE
        elif period_code or start or end:
            precision = Precision.PERIOD
        else:
            precision = Precision.DAY
        ws = we = None
        if start is not None and end is not None:
            ws = to_minutes(str(start)) if isinstance(start, str) else int(start)
            we = to_minutes(str(end)) if isinstance(end, str) else int(end)
        return ObservationTime(
            date=date,
            precision=precision,
            raw=str(value.get("raw") or ""),
            clock=str(clock) if clock else None,
            period_code=str(period_code) if period_code else None,
            window_start=ws,
            window_end=we,
        )

    text = str(value or "").strip()
    dt = DATETIME_RE.match(text)
    if dt:
        year, month, day, hour, minute = (
            int(dt.group(1)), int(dt.group(2)), int(dt.group(3)),
            int(dt.group(4)), int(dt.group(5)),
        )
        date = f"{year:04d}-{month:02d}-{day:02d}"
        clock = f"{hour:02d}:{minute:02d}"
        return ObservationTime(date=date, precision=Precision.MINUTE, raw=text, clock=clock)

    dm = DATE_RE.match(text)
    if dm:
        return ObservationTime(date=text, precision=Precision.DAY, raw=text)

    # 兼容 “2026年9月15日” 之类，或只有 HH:MM（借用 fallback_date）
    cn = re.match(r"^(\d{4})年(\d{1,2})月(\d{1,2})日(?:\s*(\d{1,2})[:：](\d{2}))?$", text)
    if cn:
        date = f"{int(cn.group(1)):04d}-{int(cn.group(2)):02d}-{int(cn.group(3)):02d}"
        if cn.group(4):
            return ObservationTime(
                date=date, precision=Precision.MINUTE, raw=text,
                clock=f"{int(cn.group(4)):02d}:{int(cn.group(5)):02d}",
            )
        return ObservationTime(date=date, precision=Precision.DAY, raw=text)

    clock_only = CLOCK_RE.match(text)
    if clock_only and fallback_date:
        return ObservationTime(
            date=fallback_date, precision=Precision.MINUTE, raw=text,
            clock=f"{int(clock_only.group(1)):02d}:{int(clock_only.group(2)):02d}",
        )

    if fallback_date:
        return ObservationTime(date=fallback_date, precision=Precision.DAY, raw=text)
    raise ValueError(f"无法解析观测时间：{value!r}")


def evaluate_coverage(window: TimeWindow, time: ObservationTime) -> CoverageVerdict:
    """判定某条观测时间证据是否覆盖目标时段。

    返回的结论严格区分三种情况：

    - ``MATCH``：证据支持（含日粒度对全天窗口）；
    - ``PRECISION_INSUFFICIENT``：精度不够，无法回答日内时段；
    - ``OUT_OF_WINDOW`` / ``OUT_OF_DATE``：精度足够但时间不在范围内。
    """
    precision_value = time.precision.value
    if time.date != window.date:
        return CoverageVerdict(
            supported=False,
            sufficient=True,
            reason_code="OUT_OF_DATE",
            message=f"观测日期 {time.date} 与核验日期 {window.date} 不一致",
            precision=precision_value,
        )

    if time.precision is Precision.DAY:
        if window.is_all_day:
            return CoverageVerdict(
                supported=True,
                sufficient=True,
                reason_code="MATCH",
                message=f"日粒度记录 {time.date} 覆盖当天全天范围",
                overlap_minutes=MINUTES_PER_DAY,
                precision=precision_value,
            )
        return CoverageVerdict(
            supported=False,
            sufficient=False,
            reason_code="PRECISION_INSUFFICIENT",
            message=(
                f"原始记录仅填日期 {time.date}（日期粒度），无法判断 "
                f"{window.start_clock}-{window.end_clock} 的日内到达情况"
            ),
            precision=precision_value,
        )

    if time.precision is Precision.MINUTE and time.clock:
        minute = to_minutes(time.clock)
        if window.contains_minute(minute):
            return CoverageVerdict(
                supported=True,
                sufficient=True,
                reason_code="MATCH",
                message=f"具体时刻 {time.clock} 落在 {window.start_clock}-{window.end_clock} 内",
                overlap_minutes=1,
                precision=precision_value,
            )
        code = period_code_for_minute(minute)
        return CoverageVerdict(
            supported=False,
            sufficient=True,
            reason_code="OUT_OF_WINDOW",
            message=(
                f"补录时刻 {time.clock} 属于{PERIOD_LABELS.get(code, code)}，"
                f"不在核验窗口 {window.start_clock}-{window.end_clock} 内"
            ),
            precision=precision_value,
        )

    # PERIOD
    bounds = time.period_window
    if bounds is None:  # pragma: no cover - 构造时已保证
        return CoverageVerdict(False, False, "PRECISION_INSUFFICIENT", "时段证据缺少边界",
                               precision=precision_value)
    start, end = bounds
    overlap = window.overlap_minutes(start, end)
    if overlap > 0:
        return CoverageVerdict(
            supported=True,
            sufficient=True,
            reason_code="MATCH",
            message=(
                f"观测时段 {minutes_to_clock(start)}-{minutes_to_clock(end)} "
                f"与核验窗口 {window.start_clock}-{window.end_clock} 重叠 {overlap} 分钟"
            ),
            overlap_minutes=overlap,
            precision=precision_value,
        )
    return CoverageVerdict(
        supported=False,
        sufficient=True,
        reason_code="OUT_OF_WINDOW",
        message=(
            f"观测时段 {minutes_to_clock(start)}-{minutes_to_clock(end)} "
            f"与核验窗口 {window.start_clock}-{window.end_clock} 无重叠"
        ),
        precision=precision_value,
    )
