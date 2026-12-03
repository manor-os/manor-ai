"""Demo effects: the pure planner, and one real FFmpeg render of a short clip."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from packages.core.media.demo_edit import (
    FRAME_HEIGHT,
    FRAME_WIDTH,
    MAX_KEYFRAMES,
    build_demo_plan,
    source_to_output_ms,
    valid_demo_events,
)


def _click(t_ms: int, x: float, y: float, *, w: float = 120, h: float = 40, label: str = "") -> dict:
    return {"t_ms": t_ms, "kind": "click", "rect": {"x": x, "y": y, "w": w, "h": h}, "label": label}


def test_zoom_targets_are_clamped_so_the_crop_stays_inside_the_frame():
    # Both clicks sit in a corner: the centre of each zoomed crop must be pulled inside the frame.
    events = [_click(1000, 0, 0, w=40, h=40), _click(2000, 1880, 1040, w=40, h=40)]

    plan = build_demo_plan(events, 6000, max_zoom=1.5)

    keyframes = plan["zoom_keyframes"]
    assert keyframes and all(1.0 <= frame["scale"] <= 1.5 for frame in keyframes)
    for frame in keyframes:
        half_w = FRAME_WIDTH / (2 * frame["scale"])
        half_h = FRAME_HEIGHT / (2 * frame["scale"])
        assert half_w - 0.01 <= frame["cx"] <= FRAME_WIDTH - half_w + 0.01
        assert half_h - 0.01 <= frame["cy"] <= FRAME_HEIGHT - half_h + 0.01
    # The zoomed-in corner targets were clamped to the nearest inside position.
    assert {round(frame["cx"]) for frame in keyframes if frame["scale"] == 1.5} == {640, 1280}
    assert {round(frame["cy"]) for frame in keyframes if frame["scale"] == 1.5} == {360, 720}


def test_idle_time_is_sped_up_only_beyond_the_gap_and_keeps_its_padding_at_full_speed():
    close = build_demo_plan([{"t_ms": 1000, "kind": "scroll"}, {"t_ms": 2000, "kind": "scroll"}], 4000)
    assert close["keep_segments"] == [{"start_ms": 0, "end_ms": 4000, "speed": 1.0}]

    # The 5 s quiet gap keeps 600 ms at each end at 1.0x and speeds up the 3.8 s middle.
    long_gap = build_demo_plan([{"t_ms": 1000, "kind": "scroll"}, {"t_ms": 6000, "kind": "scroll"}], 8000)
    assert long_gap["keep_segments"] == [
        {"start_ms": 0, "end_ms": 1600, "speed": 1.0},
        {"start_ms": 1600, "end_ms": 5400, "speed": 4.0},
        {"start_ms": 5400, "end_ms": 8000, "speed": 1.0},
    ]
    assert long_gap["output_duration_ms"] == 1600 + 3800 // 4 + 2600


@pytest.mark.parametrize(
    "events",
    [
        [{"t_ms": 300, "kind": "click"}, {"t_ms": 900, "kind": "type"}, {"t_ms": 4000, "kind": "click"}],
        [{"t_ms": 2000, "kind": "navigate"}, {"t_ms": 2100, "kind": "scroll"}, {"t_ms": 9000, "kind": "type"}],
    ],
)
def test_keep_segments_cover_the_duration_exactly_without_gaps_or_overlaps(events):
    duration = 10_000

    segments = build_demo_plan(events, duration)["keep_segments"]

    assert segments[0]["start_ms"] == 0
    assert segments[-1]["end_ms"] == duration
    for before, after in zip(segments, segments[1:]):
        assert before["end_ms"] == after["start_ms"]
    assert {segment["speed"] for segment in segments} <= {1.0, 4.0}
    assert all(segment["end_ms"] > segment["start_ms"] for segment in segments)


def test_sound_cues_and_callouts_use_output_time_and_clip_the_label():
    events = [
        {"t_ms": 1000, "kind": "type", "rect": None},
        _click(6000, 100, 100, w=50, h=20, label="x" * 200),
        {"t_ms": 6500, "kind": "scroll"},
    ]

    plan = build_demo_plan(events, 8000)

    # Output timeline: 0-1600 at 1x, 1600-2550 at 4x (the idle middle), then 2550 onward at 1x.
    assert plan["sfx_cues"] == [{"t_ms": 1000, "kind": "key"}, {"t_ms": 3150, "kind": "click"}]
    assert plan["callouts"] == [
        {
            "start_ms": 3150,
            "end_ms": 4350,
            "rect": {"x": 100, "y": 100, "w": 50, "h": 20},
            "text": "x" * 80,
        }
    ]
    assert plan["output_duration_ms"] == 5150
    assert source_to_output_ms(plan["keep_segments"], 6000) == 3150


@pytest.mark.parametrize("events", [[], "not a list", None])
def test_no_action_log_plans_no_zoom_and_one_full_speed_segment(events):
    plan = build_demo_plan(events, 5000)

    assert plan == {
        "zoom_keyframes": [],
        "keep_segments": [{"start_ms": 0, "end_ms": 5000, "speed": 1.0}],
        "sfx_cues": [],
        "callouts": [],
        "output_duration_ms": 5000,
    }


def test_malformed_action_log_entries_are_dropped_and_the_rest_are_kept():
    events = [
        {"t_ms": 500, "kind": "click", "rect": None},  # valid
        {"t_ms": -1, "kind": "click"},  # negative time
        {"t_ms": True, "kind": "click"},  # a bool is not a time
        {"t_ms": 900, "kind": "drag"},  # unknown kind
        {"t_ms": 950, "kind": "type", "rect": "not a rect"},  # malformed rect
        {"t_ms": 1200, "kind": "type", "rect": {"x": 1, "y": 2, "w": "3", "h": 4}},  # non-numeric rect
        {"t_ms": 99_999, "kind": "type"},  # after the end of the recording
        "not an event",
    ]

    assert [event["t_ms"] for event in valid_demo_events(events, 3000)] == [500]
    plan = build_demo_plan(events, 3000)
    assert plan["sfx_cues"] == [{"t_ms": 500, "kind": "click"}]


def test_zoom_keyframes_are_capped_and_stay_in_time_order():
    # 200 clicks one second apart form one zoom session with a different target each time.
    events = [_click(i * 1000, (i * 97) % 1700, (i * 53) % 900, w=40, h=30) for i in range(200)]

    keyframes = build_demo_plan(events, 201_000)["zoom_keyframes"]

    assert 0 < len(keyframes) <= MAX_KEYFRAMES
    times = [frame["t_ms"] for frame in keyframes]
    assert all(before < after for before, after in zip(times, times[1:]))


@pytest.mark.parametrize("duration", [0, -5])
def test_a_non_positive_duration_is_rejected(duration):
    with pytest.raises(ValueError):
        build_demo_plan([], duration)


@pytest.mark.media_integration
def test_render_applies_cut_zoom_callouts_and_sound_to_a_real_clip(tmp_path):
    from packages.core.media.demo_render import render_demo_clip

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg and ffprobe are required for the demo render lane")
    source = tmp_path / "recording.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=640x360:rate=30:duration=3",
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(source),
        ],
        check=True,
        capture_output=True,
    )
    events = [
        _click(300, 100, 80, label="Save"),
        {"t_ms": 2700, "kind": "type", "rect": {"x": 400, "y": 300, "w": 300, "h": 30}},
    ]
    plan = build_demo_plan(events, 3000, idle_gap_ms=500)
    assert any(segment["speed"] == 4.0 for segment in plan["keep_segments"])
    assert plan["zoom_keyframes"] and plan["callouts"]
    output = tmp_path / "demo-effects.mp4"

    report = render_demo_clip(str(source), plan, str(output), timeout_seconds=120)

    assert output.is_file() and output.stat().st_size == report["bytes"] > 0
    assert abs(report["output_duration_ms"] - plan["output_duration_ms"]) <= 100
    assert (report["width"], report["height"]) == (1920, 1080)
    assert report["video_codec"] == "h264" and report["audio_codec"] == "aac"
    assert report["frame_count"] > 0
    probe = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "json",
            str(output),
        ],
        check=True,
        capture_output=True,
    )
    assert sorted(stream["codec_type"] for stream in json.loads(probe.stdout)["streams"]) == ["audio", "video"]
