"""Render a Chrome demo recording with the effects its demo plan describes.

One FFmpeg run does the work: each keep segment is trimmed and retimed, the
pieces are concatenated at a constant 30 fps, callout boxes are drawn on the cut
timeline (before zoom, so they move with the picture), zoompan follows the zoom
keyframes, and click and keystroke tones are mixed over a silent track. The
filter graph goes through a script file, so a long cue list does not touch the
argument-length limit. Every subprocess call uses an argument list, not a shell.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from typing import Any

from packages.core.media.demo_edit import FRAME_HEIGHT, FRAME_WIDTH

RENDER_FPS = 30
AUDIO_RATE = 48000
CALLOUT_OUTLINE_PX = 4
# Manor's sage accent (the web app's light-theme accent), so callouts match the in-page overlay.
CALLOUT_COLOR = "0x4f7d75"
# (aevalsrc expression, burst length in ms): short decaying sine bursts.
CLICK_TONE = ("sin(2*PI*1800*t)*exp(-80*t)*0.35", 40)
KEY_TONE = ("sin(2*PI*3000*t)*exp(-120*t)*0.25", 25)
PROBE_TIMEOUT_SECONDS = 60.0


def render_demo_clip(
    src_path: str,
    plan: dict[str, Any],
    out_path: str,
    *,
    timeout_seconds: float = 900.0,
) -> dict[str, Any]:
    """Write the edited MP4 to ``out_path`` and return a report of what was written."""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("ffmpeg and ffprobe are required to render demo effects")
    if not os.path.isfile(src_path):
        raise FileNotFoundError(f"Recording not found: {src_path}")
    output_ms = int(plan["output_duration_ms"])
    if output_ms <= 0:
        raise ValueError("The demo plan has no output to render")
    graph = _filter_graph(plan)
    with tempfile.TemporaryDirectory(prefix="demo-render-") as work_dir:
        script_path = os.path.join(work_dir, "filters.txt")
        with open(script_path, "w", encoding="utf-8") as handle:
            handle.write(graph)
        _run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-y",
                "-loglevel",
                "error",
                "-i",
                src_path,
                "-filter_complex_script",
                script_path,
                "-map",
                "[vout]",
                "-map",
                "[aout]",
                "-t",
                f"{output_ms / 1000:.3f}",
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-ar",
                str(AUDIO_RATE),
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                out_path,
            ],
            timeout_seconds,
        )
    report = _probe(ffprobe, out_path)
    report.update(
        {
            "zoom_keyframes": len(plan["zoom_keyframes"]),
            "sfx_cues": len(plan["sfx_cues"]),
            "callouts": len(plan["callouts"]),
        }
    )
    return report


def _run(args: list[str], timeout_seconds: float) -> subprocess.CompletedProcess:
    try:
        completed = subprocess.run(args, capture_output=True, check=False, timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"demo render timed out after {timeout_seconds:.0f}s") from exc
    if completed.returncode != 0:
        tail = completed.stderr.decode("utf-8", errors="replace")[-2000:]
        raise RuntimeError(f"demo render failed with exit code {completed.returncode}: {tail}")
    return completed


def _probe(ffprobe: str, path: str) -> dict[str, Any]:
    completed = _run(
        [
            ffprobe,
            "-v",
            "error",
            "-count_packets",
            "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height,nb_read_packets",
            "-of",
            "json",
            path,
        ],
        PROBE_TIMEOUT_SECONDS,
    )
    data = json.loads(completed.stdout.decode("utf-8", errors="replace") or "{}")
    streams = data.get("streams") or []
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
    if video is None or audio is None:
        raise RuntimeError("demo render did not produce both a video and an audio stream")
    container = data.get("format") or {}
    return {
        "return_code": 0,
        "output_duration_ms": round(float(container.get("duration") or 0) * 1000),
        "frame_count": int(video.get("nb_read_packets") or 0),
        "bytes": int(container.get("size") or os.path.getsize(path)),
        "width": video.get("width"),
        "height": video.get("height"),
        "video_codec": video.get("codec_name"),
        "audio_codec": audio.get("codec_name"),
    }


def _filter_graph(plan: dict[str, Any]) -> str:
    segments = plan["keep_segments"]
    if not segments:
        raise ValueError("The demo plan has no keep segments")
    count = len(segments)
    chains = [
        f"[0:v]scale={FRAME_WIDTH}:{FRAME_HEIGHT},setsar=1"
        + (f",split={count}" + "".join(f"[src{i}]" for i in range(count)) if count > 1 else "[src0]")
    ]
    for index, segment in enumerate(segments):
        start = segment["start_ms"] / 1000
        end = segment["end_ms"] / 1000
        speed = float(segment["speed"])
        retime = "PTS-STARTPTS" if speed == 1.0 else f"(PTS-STARTPTS)/{speed:.4f}"
        chains.append(f"[src{index}]trim=start={start:.3f}:end={end:.3f},setpts={retime}[part{index}]")
    chains.append("".join(f"[part{i}]" for i in range(count)) + f"concat=n={count}:v=1:a=0[cut]")
    chains.append(f"[cut]fps={RENDER_FPS}[timed]")

    video_filters = [_callout_filter(callout) for callout in plan["callouts"]]
    if plan["zoom_keyframes"]:
        video_filters.append(_zoompan(plan["zoom_keyframes"]))
    video_filters.append("format=yuv420p")
    chains.append("[timed]" + ",".join(video_filters) + "[vout]")

    chains.extend(_audio_chains(plan["sfx_cues"], plan["output_duration_ms"]))
    return ";\n".join(chains)


def _callout_filter(callout: dict[str, Any]) -> str:
    rect = callout["rect"]
    x = min(max(int(rect["x"]), 0), FRAME_WIDTH - 2)
    y = min(max(int(rect["y"]), 0), FRAME_HEIGHT - 2)
    width = min(max(int(rect["w"]), 2), FRAME_WIDTH - x)
    height = min(max(int(rect["h"]), 2), FRAME_HEIGHT - y)
    start = callout["start_ms"] / 1000
    end = callout["end_ms"] / 1000
    return (
        f"drawbox=x={x}:y={y}:w={width}:h={height}:color={CALLOUT_COLOR}:t={CALLOUT_OUTLINE_PX}"
        f":enable='between(t,{start:.3f},{end:.3f})'"
    )


def _zoompan(keyframes: list[dict[str, Any]]) -> str:
    """zoompan over output frames: each keyframe's time becomes a frame index."""
    frames: list[tuple[int, float, float, float]] = []
    for keyframe in keyframes:
        frame = round(keyframe["t_ms"] * RENDER_FPS / 1000)
        point = (frame, float(keyframe["scale"]), float(keyframe["cx"]), float(keyframe["cy"]))
        if frames and frames[-1][0] == frame:
            frames[-1] = point
        else:
            frames.append(point)
    if frames[0][0] > 0:
        frames.insert(0, (0, 1.0, FRAME_WIDTH / 2, FRAME_HEIGHT / 2))
    scale = _piecewise([(frame, value) for frame, value, _cx, _cy in frames])
    center_x = _piecewise([(frame, value) for frame, _s, value, _cy in frames])
    center_y = _piecewise([(frame, value) for frame, _s, _cx, value in frames])
    return (
        f"zoompan=z='{scale}':x='{center_x}-(iw/zoom/2)':y='{center_y}-(ih/zoom/2)'"
        f":d=1:s={FRAME_WIDTH}x{FRAME_HEIGHT}:fps={RENDER_FPS}"
    )


def _piecewise(points: list[tuple[int, float]]) -> str:
    """A nested if() that interpolates linearly between (frame, value) points."""
    if len(points) == 1:
        return _number(points[0][1])
    expression = _number(points[-1][1])
    for (frame0, value0), (frame1, value1) in reversed(list(zip(points, points[1:]))):
        ramp = f"({_number(value0)}+({_number(value1 - value0)})*(on-{frame0})/{frame1 - frame0})"
        expression = f"if(lt(on,{frame1}),{ramp},{expression})"
    return expression


def _number(value: float) -> str:
    return f"({value:.4f})"


def _audio_chains(sfx_cues: list[dict[str, Any]], output_ms: int) -> list[str]:
    chains = [f"anullsrc=channel_layout=stereo:sample_rate={AUDIO_RATE}:duration={output_ms / 1000:.3f}[base]"]
    labels: list[str] = []
    for kind, tone in (("click", CLICK_TONE), ("key", KEY_TONE)):
        times = [int(cue["t_ms"]) for cue in sfx_cues if cue["kind"] == kind]
        if not times:
            continue
        expression, burst_ms = tone
        source = f"tone_{kind}"
        chains.append(
            f"aevalsrc=exprs='{expression}':sample_rate={AUDIO_RATE}:channel_layout=stereo"
            f":duration={burst_ms / 1000:.3f}[{source}]"
        )
        if len(times) == 1:
            chains.append(f"[{source}]anull[{source}_0]")
        else:
            chains.append(f"[{source}]asplit={len(times)}" + "".join(f"[{source}_{i}]" for i in range(len(times))))
        for index, time_ms in enumerate(times):
            chains.append(f"[{source}_{index}]adelay={time_ms}|{time_ms}[cue_{kind}_{index}]")
            labels.append(f"[cue_{kind}_{index}]")
    if not labels:
        chains.append("[base]anull[aout]")
        return chains
    inputs = ["[base]", *labels]
    chains.append(
        "".join(inputs)
        + f"amix=inputs={len(inputs)}:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]"
    )
    return chains
