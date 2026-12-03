"""Plan the edits for a Chrome demo recording from its action log.

Pure: no database, no FFmpeg, no I/O. ``demo_render.render_demo_clip`` applies
the plan. Times in the plan are milliseconds:

- ``keep_segments`` are in SOURCE time and cover ``[0, duration_ms]`` exactly.
  Active regions play at 1.0x. A quiet stretch between two activity marks that
  is longer than ``idle_gap_ms`` plays at ``idle_speed``, except ``keep_pad_ms``
  at each end, which stays at 1.0x.
- ``zoom_keyframes``, ``sfx_cues`` and ``callouts`` are in OUTPUT time, after the
  cut and speed changes, because the renderer applies them to the cut timeline.
  ``zoom_keyframes`` are linear between points, starting at 0.
"""

from __future__ import annotations

import heapq
import math
from bisect import bisect_right
from collections.abc import Callable
from typing import Any

FRAME_WIDTH = 1920
FRAME_HEIGHT = 1080
FULL_CENTER = (FRAME_WIDTH / 2, FRAME_HEIGHT / 2)
MAX_EVENTS = 2000
MAX_KEYFRAMES = 80
MAX_LABEL_CHARS = 80
MAX_ZOOM_LIMIT = 3.0
ZOOM_IN_MS = 600
ZOOM_EASE_OUT_START_MS = 900
ZOOM_EASE_OUT_END_MS = 1500
# Activity closer together than this stays one zoom session; a longer pause lets the camera ease out.
SESSION_GAP_MS = ZOOM_IN_MS + ZOOM_EASE_OUT_END_MS
CALLOUT_MS = 1200
# Pans smaller than this (in frame pixels, L1) do not move the camera.
MIN_PAN_PX = 24
ACTION_KINDS = frozenset({"click", "type", "navigate", "scroll"})
TARGET_KINDS = frozenset({"click", "type"})
SFX_KIND_BY_ACTION = {"click": "click", "navigate": "click", "type": "key"}

Rect = tuple[float, float, float, float]  # x0, y0, x1, y1 in frame pixels


def valid_demo_events(events: Any, duration_ms: float | None = None) -> list[dict[str, Any]]:
    """The well-formed entries, sorted by time (duplicates kept in input order).

    Only the first ``MAX_EVENTS`` raw entries are read. An entry is dropped when
    it is not an object, has a bad ``t_ms`` or ``kind``, has a malformed
    ``rect``, or falls after ``duration_ms``. A rect with no area is ignored
    rather than dropping the entry. A label is trimmed to ``MAX_LABEL_CHARS``.
    """
    if not isinstance(events, (list, tuple)):
        return []
    kept = []
    for raw in events[:MAX_EVENTS]:
        event = _normalize_event(raw, duration_ms)
        if event is not None:
            kept.append(event)
    kept.sort(key=lambda event: event["t_ms"])
    return kept


def build_demo_plan(
    events: Any,
    duration_ms: float,
    *,
    max_zoom: float = 1.5,
    idle_gap_ms: float = 2500,
    keep_pad_ms: float = 600,
    idle_speed: float = 4.0,
) -> dict[str, Any]:
    """Plan the zoom, cut, sound cues and callouts for one recording."""
    duration = _finite(duration_ms)
    if duration is None or round(duration) <= 0:
        raise ValueError("duration_ms must be a positive number")
    total = round(duration)
    zoom = _bounded(max_zoom, 1.0, MAX_ZOOM_LIMIT, default=1.5)
    gap = round(_bounded(idle_gap_ms, 0.0, math.inf, default=2500))
    pad = round(_bounded(keep_pad_ms, 0.0, math.inf, default=600))
    speed = _bounded(idle_speed, 1.0, 16.0, default=4.0)

    activity = valid_demo_events(events, total)
    keep = _keep_segments(activity, total, gap, pad, speed)
    to_output = _output_mapper(keep)
    output_ms = to_output(total)
    return {
        "zoom_keyframes": _zoom_keyframes(activity, to_output, zoom, output_ms),
        "keep_segments": keep,
        "sfx_cues": _sfx_cues(activity, to_output),
        "callouts": _callouts(activity, to_output, output_ms),
        "output_duration_ms": output_ms,
    }


def source_to_output_ms(keep_segments: list[dict[str, Any]], source_ms: float) -> int:
    """Map a source time to the output timeline defined by ``keep_segments``."""
    return _output_mapper(keep_segments)(source_ms)


def _normalize_event(raw: Any, duration_ms: float | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    t_ms = _whole_number(raw.get("t_ms"))
    kind = raw.get("kind")
    if t_ms is None or t_ms < 0 or not isinstance(kind, str) or kind not in ACTION_KINDS:
        return None
    if duration_ms is not None and t_ms > duration_ms:
        return None
    rect = None
    if raw.get("rect") is not None:
        parsed = _parse_rect(raw["rect"])
        if parsed is None:
            return None
        rect = _clip_rect(parsed)
    label = raw.get("label")
    return {
        "t_ms": t_ms,
        "kind": kind,
        "rect": rect,
        "label": label.strip()[:MAX_LABEL_CHARS] if isinstance(label, str) else "",
    }


def _whole_number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _bounded(value: Any, low: float, high: float, *, default: float) -> float:
    number = _finite(value)
    if number is None:
        number = default
    return min(max(number, low), high)


def _parse_rect(raw: Any) -> tuple[float, float, float, float] | None:
    if not isinstance(raw, dict):
        return None
    values = [_finite(raw.get(key)) for key in ("x", "y", "w", "h")]
    if any(value is None for value in values):
        return None
    return values[0], values[1], values[2], values[3]


def _clip_rect(xywh: tuple[float, float, float, float]) -> Rect | None:
    x, y, w, h = xywh
    x0, y0 = min(max(x, 0.0), FRAME_WIDTH), min(max(y, 0.0), FRAME_HEIGHT)
    x1, y1 = min(max(x + w, 0.0), FRAME_WIDTH), min(max(y + h, 0.0), FRAME_HEIGHT)
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None
    return (x0, y0, x1, y1)


def _keep_segments(
    activity: list[dict[str, Any]],
    total: int,
    idle_gap_ms: int,
    pad_ms: int,
    idle_speed: float,
) -> list[dict[str, Any]]:
    if not activity:
        return [{"start_ms": 0, "end_ms": total, "speed": 1.0}]
    marks = sorted({0, total, *(event["t_ms"] for event in activity)})
    spans: list[tuple[int, int, float]] = []
    cursor = 0
    for left, right in zip(marks, marks[1:]):
        if right - left <= idle_gap_ms or right - left <= 2 * pad_ms:
            continue
        start, end = left + pad_ms, right - pad_ms
        if start > cursor:
            spans.append((cursor, start, 1.0))
        spans.append((start, end, idle_speed))
        cursor = end
    if cursor < total:
        spans.append((cursor, total, 1.0))
    merged: list[dict[str, Any]] = []
    for start, end, speed in spans:
        if merged and merged[-1]["speed"] == speed:
            merged[-1]["end_ms"] = end
        else:
            merged.append({"start_ms": start, "end_ms": end, "speed": speed})
    return merged


def _output_mapper(segments: list[dict[str, Any]]) -> Callable[[float], int]:
    starts = [segment["start_ms"] for segment in segments]
    output_starts: list[float] = []
    elapsed = 0.0
    for segment in segments:
        output_starts.append(elapsed)
        elapsed += (segment["end_ms"] - segment["start_ms"]) / segment["speed"]
    total_output = round(elapsed)

    def to_output(source_ms: float) -> int:
        if source_ms <= starts[0]:
            return 0
        if source_ms >= segments[-1]["end_ms"]:
            return total_output
        index = bisect_right(starts, source_ms) - 1
        segment = segments[index]
        into = min(source_ms, segment["end_ms"]) - segment["start_ms"]
        return round(output_starts[index] + into / segment["speed"])

    return to_output


def _sfx_cues(activity: list[dict[str, Any]], to_output: Callable[[float], int]) -> list[dict[str, Any]]:
    cues = []
    for event in activity:
        kind = SFX_KIND_BY_ACTION.get(event["kind"])
        if kind:
            cues.append({"t_ms": to_output(event["t_ms"]), "kind": kind})
    return cues


def _callouts(
    activity: list[dict[str, Any]],
    to_output: Callable[[float], int],
    output_ms: int,
) -> list[dict[str, Any]]:
    callouts = []
    for event in activity:
        if event["kind"] != "click" or event["rect"] is None:
            continue
        start = to_output(event["t_ms"])
        end = min(start + CALLOUT_MS, output_ms)
        if end <= start:
            continue
        x0, y0, x1, y1 = event["rect"]
        left, top = round(x0), round(y0)
        callouts.append(
            {
                "start_ms": start,
                "end_ms": end,
                "rect": {"x": left, "y": top, "w": max(1, round(x1) - left), "h": max(1, round(y1) - top)},
                "text": event["label"],
            }
        )
    return callouts


def _zoom_keyframes(
    activity: list[dict[str, Any]],
    to_output: Callable[[float], int],
    zoom_max: float,
    output_ms: int,
) -> list[dict[str, Any]]:
    if zoom_max <= 1.0 or not activity:
        return []
    # Each point: (output ms, scale, cx, cy). Every time is on the output timeline, so the
    # ease-out lasts as long on screen as it is written: after the last activity, an idle
    # stretch is sped up, and a source-time ease would shrink to a fraction of a second.
    points: list[tuple[int, float, float, float]] = []
    for session in _sessions(activity):
        targets = [event for event in session if event["kind"] in TARGET_KINDS and event["rect"] is not None]
        if not targets:
            continue
        first = targets[0]
        center = _rect_center(first["rect"])
        # With the default keep_pad, this lead-in lies in the 1.0x padding before the target.
        _push(points, to_output(max(0, first["t_ms"] - ZOOM_IN_MS)), 1.0, *FULL_CENTER)
        _push(points, to_output(first["t_ms"]), zoom_max, *center)
        for target in targets[1:]:
            next_center = _rect_center(target["rect"])
            if abs(next_center[0] - center[0]) + abs(next_center[1] - center[1]) >= MIN_PAN_PX:
                center = next_center
                _push(points, to_output(target["t_ms"]), zoom_max, *center)
        last_out = to_output(session[-1]["t_ms"])
        _push(points, last_out + ZOOM_EASE_OUT_START_MS, zoom_max, *center)
        _push(points, last_out + ZOOM_EASE_OUT_END_MS, 1.0, *FULL_CENTER)

    frames: list[tuple[int, float, float, float]] = []
    for out, scale, cx, cy in sorted(points, key=lambda point: point[0]):
        if out > output_ms:
            # Past the end of the output the last value holds, so drop the rest.
            continue
        if frames and frames[-1][0] == out:
            frames[-1] = (out, scale, cx, cy)
        else:
            frames.append((out, scale, cx, cy))
    if not frames:
        return []
    if frames[0][0] > 0:
        frames.insert(0, (0, 1.0, *FULL_CENTER))
    kept = _thin(frames, MAX_KEYFRAMES, zoom_max)
    return [
        {"t_ms": out, "scale": round(scale, 3), "cx": round(cx, 3), "cy": round(cy, 3)} for out, scale, cx, cy in kept
    ]


def _sessions(activity: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    sessions = [[activity[0]]]
    for event in activity[1:]:
        if event["t_ms"] - sessions[-1][-1]["t_ms"] > SESSION_GAP_MS:
            sessions.append([event])
        else:
            sessions[-1].append(event)
    return sessions


def _push(points: list[tuple[int, float, float, float]], ms: int, scale: float, cx: float, cy: float) -> None:
    """Append a keyframe with its center clamped so the crop stays inside the frame."""
    half_w = FRAME_WIDTH / (2 * scale)
    half_h = FRAME_HEIGHT / (2 * scale)
    clamped = (
        min(max(cx, half_w), FRAME_WIDTH - half_w),
        min(max(cy, half_h), FRAME_HEIGHT - half_h),
    )
    if points and points[-1][0] == ms:
        points[-1] = (ms, scale, *clamped)
    else:
        points.append((ms, scale, *clamped))


def _rect_center(rect: Rect) -> tuple[float, float]:
    x0, y0, x1, y1 = rect
    return (x0 + x1) / 2, (y0 + y1) / 2


def _thin(
    points: list[tuple[int, float, float, float]],
    limit: int,
    zoom_max: float,
) -> list[tuple[int, float, float, float]]:
    """Drop the points the linear path loses least without, until ``limit`` remain.

    The error of a point is how far it sits from the straight line between its
    neighbours, in units of the zoom range and the frame size. Endpoints stay.
    """
    count = len(points)
    if count <= limit:
        return points
    spans = (max(zoom_max - 1.0, 1e-9), float(FRAME_WIDTH), float(FRAME_HEIGHT))
    prev = list(range(-1, count - 1))
    nxt = list(range(1, count + 1))
    alive = [True] * count
    version = [0] * count

    def cost(index: int) -> float:
        return _deviation(points[prev[index]], points[index], points[nxt[index]], spans)

    heap = [(cost(index), index, 0) for index in range(1, count - 1)]
    heapq.heapify(heap)
    remaining = count
    while remaining > limit and heap:
        _cost, index, stamp = heapq.heappop(heap)
        if not alive[index] or stamp != version[index]:
            continue
        alive[index] = False
        remaining -= 1
        left, right = prev[index], nxt[index]
        nxt[left] = right
        prev[right] = left
        for neighbour in (left, right):
            if 0 < neighbour < count - 1:
                version[neighbour] += 1
                heapq.heappush(heap, (cost(neighbour), neighbour, version[neighbour]))
    return [point for point, keep in zip(points, alive) if keep]


def _deviation(
    left: tuple[int, float, float, float],
    middle: tuple[int, float, float, float],
    right: tuple[int, float, float, float],
    spans: tuple[float, float, float],
) -> float:
    span = right[0] - left[0]
    fraction = (middle[0] - left[0]) / span if span > 0 else 0.0
    worst = 0.0
    for channel, unit in zip((1, 2, 3), spans):
        predicted = left[channel] + (right[channel] - left[channel]) * fraction
        worst = max(worst, abs(middle[channel] - predicted) / unit)
    return worst
