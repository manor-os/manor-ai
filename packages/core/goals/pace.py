"""Pure pace_status computation. No DB, no IO — easy to test.

Pace classifies how a Goal's current_value compares against where it
"should" be given the elapsed fraction of its deadline window.

Returns one of:
  'ahead'      — > 1.10 of expected pace (or already at/beyond target)
  'on_track'   — 0.90 - 1.10
  'behind'     — 0.60 - 0.90
  'at_risk'    — < 0.60
  'achieved'   — current_value has reached the target in the baseline→target direction
  'unknown'    — missing inputs (no baseline / no deadline or period)

A recurring Goal (``period`` set) is judged per calendar period: its value is
the current period's amount. Early in a period the finished previous period
speaks for it; from half way through, the current period's own pace does.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from packages.core.goals.period import elapsed_fraction

# Before this share of a period has passed, its own count says too little.
PERIOD_JUDGE_FROM = 0.5


def compute_pace(
    *,
    current_value: Optional[Decimal],
    baseline_value: Optional[Decimal],
    target_value: Decimal,
    created_at: datetime,
    deadline: Optional[date],
    today: Optional[date] = None,
    period: Optional[str] = None,
    measured_at: Optional[datetime] = None,
    previous_period_value: Optional[Decimal] = None,
    rolling: bool = False,
) -> str:
    """Classify a Goal's pace given its progress and timeline."""
    if current_value is None or target_value is None:
        return "unknown"
    if period is not None:
        return _compute_period_pace(
            current=Decimal(current_value),
            previous=(
                Decimal(previous_period_value)
                if previous_period_value is not None else None
            ),
            baseline=Decimal(baseline_value) if baseline_value is not None else None,
            target=Decimal(target_value),
            elapsed=1.0 if rolling else elapsed_fraction(
                period, measured_at or datetime.now().astimezone(),
            ),
        )

    current = Decimal(current_value)
    target = Decimal(target_value)
    baseline = Decimal(baseline_value) if baseline_value is not None else None

    # Already done → no pace classification needed. Goals may be either
    # higher-is-better (followers, revenue) or lower-is-better (latency, stale
    # rate). The baseline tells us the intended direction.
    if baseline is not None and target < baseline:
        achieved = current <= target
    else:
        achieved = current >= target
    if achieved:
        return "achieved"

    if deadline is None or baseline_value is None:
        return "unknown"

    today = today or date.today()
    start = created_at.date() if isinstance(created_at, datetime) else created_at
    total_days = (deadline - start).days
    if total_days <= 0:
        # Deadline already passed without achievement.
        return "at_risk"

    elapsed_days = max(0, (today - start).days)
    elapsed_frac = min(1.0, elapsed_days / total_days)

    distance = target - baseline
    if distance == 0:
        # Target equals baseline — degenerate; treat as achieved if
        # current >= target, else unknown (no movement expected).
        return "unknown"

    progress_frac = float(
        (current - baseline) / distance
    )

    # Avoid divide-by-zero when no meaningful time has elapsed yet. A brand-new
    # workspace can still have imported/sandbox evidence, so keep positive
    # movement visible instead of downgrading an already-moving goal to unknown.
    if elapsed_frac < 0.01:
        if progress_frac > 0.01:
            return "ahead"
        if progress_frac < -0.01:
            return "at_risk"
        return "unknown"

    return _classify(progress_frac / elapsed_frac)


def _classify(ratio: float) -> str:
    if ratio >= 1.10:
        return "ahead"
    if ratio >= 0.90:
        return "on_track"
    if ratio >= 0.60:
        return "behind"
    return "at_risk"


def _compute_period_pace(
    *,
    current: Decimal,
    previous: Optional[Decimal],
    baseline: Optional[Decimal],
    target: Decimal,
    elapsed: float,
) -> str:
    """Pace of a Goal whose target restarts each period.

    Values are per-period amounts, so progress is measured from zero. A
    baseline above the target marks a cap ("at most 3 incidents a week").
    """
    if baseline is not None and target < baseline:
        if current > target:
            return "at_risk"
        if elapsed < PERIOD_JUDGE_FROM and previous is not None and previous > target:
            return _classify(float(target / previous)) if previous > 0 else "on_track"
        return "on_track"

    if target <= 0:
        return "unknown"
    if current >= target:
        return "achieved"
    if elapsed >= PERIOD_JUDGE_FROM:
        return _classify(float(current / target) / elapsed)
    if previous is not None:
        return _classify(float(previous / target))
    return "unknown"
