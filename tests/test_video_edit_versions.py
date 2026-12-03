"""A new version of a video starts from a copy of the last one, and its review says what changed.

A revision that edited the last version's own files lost that version's source, and a camera call it
added for 0:17 scrambled the opening without the agent noticing: it looked only at what it changed.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from packages.core.ai.tools import video_edit_tools as tools

RUNTIME = Path(__file__).resolve().parents[1] / "packages/core/ai/skills/video-edit/scripts/video_runtime.py"


def _project(root: Path, *, duration: float = 6.0, music: str = "assets/references/bed.mp3") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(
        f'<div id="root" data-composition-id="main" data-duration="{duration}">'
        f'<audio id="narration" class="clip" src="assets/references/take.wav" data-start="0"></audio>'
        f'<audio id="music-bed" class="clip" src="{music}" data-start="0" data-volume="0.2"></audio></div>',
        encoding="utf-8",
    )
    (root / "compositions").mkdir(exist_ok=True)
    (root / "compositions/film.html").write_text("<template>film</template>", encoding="utf-8")
    (root / "assets/references").mkdir(parents=True, exist_ok=True)
    (root / "assets/references/take.wav").write_bytes(b"voice")
    return root


def _sheets(project: Path, colours: list[str]) -> None:
    """A dense review's sheets, one solid tile per sampled second."""
    review = project / "snapshots/manor-review"
    review.mkdir(parents=True, exist_ok=True)
    per_sheet = tools.DENSE_SHEET_COLUMNS * tools.DENSE_SHEET_ROWS
    width, height = tools.DENSE_TILE
    for first in range(0, len(colours), per_sheet):
        sheet = Image.new("RGB", (tools.DENSE_SHEET_COLUMNS * width, tools.DENSE_SHEET_ROWS * height), "black")
        draw = ImageDraw.Draw(sheet)
        for slot, colour in enumerate(colours[first:first + per_sheet]):
            x, y = (slot % tools.DENSE_SHEET_COLUMNS) * width, (slot // tools.DENSE_SHEET_COLUMNS) * height
            draw.rectangle((x, y, x + width - 1, y + height - 1), fill=colour)
        sheet.save(review / f"dense-{first // per_sheet + 1:02d}.jpg", quality=82)


def test_review_sheets_are_read_the_way_the_runtime_draws_them():
    spec = importlib.util.spec_from_file_location("video_runtime_sheets", RUNTIME)
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)
    assert (runtime.DENSE_SHEET_COLUMNS, runtime.DENSE_SHEET_ROWS) == (tools.DENSE_SHEET_COLUMNS, tools.DENSE_SHEET_ROWS)
    assert runtime.DENSE_TILE == tools.DENSE_TILE


def test_a_new_version_starts_from_a_copy_and_the_last_one_keeps_its_files(tmp_path: Path):
    earlier = _project(tmp_path / "v1/video")
    (earlier / "renders").mkdir()
    (earlier / "renders/product-video.mp4").write_bytes(b"mp4")
    _sheets(earlier, ["#123456"] * 3)
    new = tmp_path / "v2/video"
    new.mkdir(parents=True)

    copied = tools._copy_video_project(earlier, new)

    assert copied == 3
    assert (new / "compositions/film.html").read_text() == "<template>film</template>"
    assert (new / "assets/references/take.wav").read_bytes() == b"voice"
    # The earlier render and review frames are that version's own.
    assert not (new / "renders").exists() and not (new / "snapshots").exists()
    (new / "compositions/film.html").write_text("<template>changed</template>")
    assert (earlier / "compositions/film.html").read_text() == "<template>film</template>"


@pytest.mark.asyncio
async def test_start_copies_once_and_refuses_what_is_not_an_earlier_project(tmp_path: Path, monkeypatch):
    from packages.core.services import entity_fs

    _project(tmp_path / "Videos/v1")
    monkeypatch.setattr(entity_fs, "assert_entity_filesystem_ready", lambda: str(tmp_path))
    monkeypatch.setattr(entity_fs, "get_entity_root", lambda _entity_id: str(tmp_path))
    started: list[dict] = []

    async def fake_start(**kwargs):
        started.append(kwargs)
        return json.dumps({"status": "ready"})

    monkeypatch.setattr(tools, "_start_video_session", fake_start)

    async def call(**arguments):
        return json.loads(await tools._video_edit_handler(entity_id="entity-1", user_id="user-1", **arguments))

    assert (await call(operation="start", project_path="Videos/v2", copy_from="Videos/v1"))["status"] == "ready"
    assert started[-1]["copy_dir"] == tmp_path / "Videos/v1" and started[-1]["copy_rel"] == "Videos/v1"
    for copy_from in ("Videos/missing", "Videos/v2"):
        refused = await call(operation="start", project_path="Videos/v2", copy_from=copy_from)
        assert refused["error"] == "copy_from_not_a_project", copy_from
    assert len(started) == 1


def test_copy_refuses_a_non_empty_target_without_overwriting_its_files(tmp_path: Path):
    earlier = _project(tmp_path / "v1/video")
    target = tmp_path / "v2/video"
    (target / "compositions").mkdir(parents=True)
    existing = target / "compositions/film.html"
    existing.write_text("keep this partial version", encoding="utf-8")

    with pytest.raises(FileExistsError, match="copy target must be empty"):
        tools._copy_video_project(earlier, target)

    assert existing.read_text(encoding="utf-8") == "keep this partial version"
    assert not (target / "assets/references/take.wav").exists()


def test_review_reports_what_differs_from_the_last_version_and_marks_it(tmp_path: Path):
    earlier = _project(tmp_path / "v1/video")
    current = _project(tmp_path / "v2/video", music="assets/references/quiet.mp3")
    (current / "compositions/film.html").write_text("<template>film, s3 changed</template>")
    times = [index * 0.5 for index in range(24)]
    before = ["#204060"] * 24
    after = list(before)
    for index in (0, 1, 2, 9, 10):  # the opening broke as well as the scene that was asked for
        after[index] = "#f0f0f0"
    _sheets(earlier, before)
    _sheets(current, after)

    changes = tools._changes_from_previous(
        project_dir=current, previous_dir=earlier, previous_rel="v1/video", times=times,
    )

    assert changes["picture"]["changed_spans"] == [
        {"from_seconds": 0.0, "to_seconds": 1.0},
        {"from_seconds": 4.5, "to_seconds": 5.0},
    ]
    assert changes["picture"]["changed_frames"] == 5 and changes["picture"]["frames"] == 24
    assert changes["source"]["modified"] == ["compositions/film.html", "index.html"]
    assert changes["audio"] == {"changed": ["music-bed"], "added": [], "removed": []}
    # The changed frames are outlined on the sheet the agent opens; the others are left alone.
    with Image.open(current / "snapshots/manor-review/dense-01.jpg") as sheet:
        width, height = tools.DENSE_TILE
        assert sheet.getpixel((4, 4))[0] > 200 and sheet.getpixel((4, 4))[1] < 120
        assert sheet.getpixel((3 * width + 4, 4))[0] < 100


def test_review_says_why_frames_cannot_be_compared(tmp_path: Path):
    earlier = _project(tmp_path / "v1/video", duration=6.0)
    current = _project(tmp_path / "v2/video", duration=7.5)
    assert "different length" in tools._changes_from_previous(
        project_dir=current, previous_dir=earlier, previous_rel="v1/video", times=[0.0, 0.5],
    )["picture"]["skipped"]
    same = _project(tmp_path / "v3/video", duration=6.0)
    assert "no dense review sheets" in tools._changes_from_previous(
        project_dir=same, previous_dir=earlier, previous_rel="v1/video", times=[0.0, 0.5],
    )["picture"]["skipped"]
