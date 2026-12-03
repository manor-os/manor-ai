"""Recurring Goal periods.

A Goal with a ``period`` restarts its target every calendar period: "15
coding questions each week" is judged against this week's count, not the
all-time total. Periods follow the same UTC calendar boundaries as Workspace
Stat windows (weeks start on Monday) so a Stat-backed Goal and its Stat agree
on what "this week" is.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

GOAL_PERIODS = ("day", "week", "month", "quarter", "year")

_PERIOD_ALIASES = {
    "daily": "day",
    "weekly": "week",
    "monthly": "month",
    "quarterly": "quarter",
    "yearly": "year",
    "annual": "year",
    "annually": "year",
}

# Stat windows that report one period's value. Rolling windows always cover
# a full period, so no part of them is "still to come".
_STAT_WINDOW_PERIODS = {
    "calendar_week": ("week", False),
    "calendar_month": ("month", False),
    "rolling_24h": ("day", True),
    "rolling_7d": ("week", True),
    "rolling_30d": ("month", True),
}


def normalize_goal_period(value: object) -> Optional[str]:
    """Return a canonical period, ``None`` for a one-off Goal, or raise."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in {"", "none", "once", "one_off"}:
        return None
    text = _PERIOD_ALIASES.get(text, text)
    if text not in GOAL_PERIODS:
        raise ValueError(
            f"unsupported Goal period {value!r}; expected one of "
            f"{', '.join(GOAL_PERIODS)} or none"
        )
    return text


def stat_window_period(window: object) -> tuple[Optional[str], bool]:
    """(period, rolling) a Stat window reports, or (None, False) for totals."""
    return _STAT_WINDOW_PERIODS.get(str(window or "").strip().lower(), (None, False))


def validate_period_for_stat_window(period: Optional[str], window: object) -> None:
    """A recurring Goal needs a Stat that reports per-period values."""
    if period is None:
        return
    window_period, _ = stat_window_period(window)
    if window_period != period:
        raise ValueError(
            f"a Goal repeated each {period} needs a Stat that reports one {period} "
            f"(its window is {window or 'latest'})"
        )


def period_bounds(period: str, at: datetime) -> tuple[datetime, datetime]:
    """[start, end) of the calendar period containing ``at`` (UTC)."""
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    at = at.astimezone(timezone.utc)
    day = at.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        return day, day + timedelta(days=1)
    if period == "week":
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=7)
    if period == "month":
        start = day.replace(day=1)
        return start, _add_months(start, 1)
    if period == "quarter":
        start = day.replace(month=3 * ((day.month - 1) // 3) + 1, day=1)
        return start, _add_months(start, 3)
    if period == "year":
        start = day.replace(month=1, day=1)
        return start, start.replace(year=start.year + 1)
    raise ValueError(f"unsupported Goal period {period!r}")


def previous_period_bounds(period: str, at: datetime) -> tuple[datetime, datetime]:
    start, _ = period_bounds(period, at)
    return period_bounds(period, start - timedelta(microseconds=1))


def elapsed_fraction(period: str, at: datetime) -> float:
    start, end = period_bounds(period, at)
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    return min(1.0, max(0.0, (at - start) / (end - start)))


def _add_months(start: datetime, months: int) -> datetime:
    month_index = start.month - 1 + months
    return start.replace(year=start.year + month_index // 12, month=month_index % 12 + 1)
