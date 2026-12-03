import asyncio
import hashlib
import itertools
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core.ai.tools import media_tools


def test_media_tools_registered():
    names = [schema["function"]["name"] for schema, _handler in media_tools.get_tools()]
    assert names == [
        "search_free_music",
        "import_free_music",
        "wait_media_jobs",
        "merge_videos",
        "align_subtitles",
        "build_narration_timeline",
        "prepare_narration_timeline",
        "inspect_narration_recovery",
        "normalize_audio_loudness",
        "compose_video_timeline",
        "probe_media",
        "verify_media_sources",
        "measure_media_audio_alignment",
        "render_frame_samples",
        "transcribe_video",
        "analyze_audio",
        "analyze_music_structure",
        "listen_to_audio",
        "validate_subtitles",
        "still_to_video",
        "derive_image_aspect",
        "apply_demo_effects",
    ]


def test_composer_accepts_audio_list_from_saved_timeline():
    narration = {"id": "voice", "type": "narration", "path": "voice.wav", "start": 0, "end": 5}
    music = {"id": "bed", "type": "music", "path": "music.mp3", "start": 0, "end": 5}
    assert media_tools._timeline_audio_track_items({"audio": [narration, music]}) == (
        [narration, music], "audio"
    )
    assert media_tools._timeline_audio_track_items({
        "audio_tracks": [narration], "audio": [music],
    }) == ([narration], "audio_tracks")


def test_media_verification_tools_are_classified_as_read_only():
    from packages.core.ai.runtime.approval_classifier import classify_runtime_tool
    from packages.core.ai.runtime.tool_effect_classification import RuntimeToolEffect

    for name, arguments in (
        ("verify_stickman_final_media", {
            "final_video_path": "runs/run-1/final/video.mp4", "subtitle_path": "runs/run-1/subtitles/final.ass",
            "narration_timeline_path": "runs/run-1/technical/narration-timeline.json", "target_duration_seconds": 120,
        }),
        ("verify_media_sources", {
            "final_video_document_id": "video-document", "expected_final_video_sha256": "a" * 64,
            "source_audio_document_id": "audio-document", "expected_source_audio_sha256": "b" * 64, "duration_seconds": 30,
        }),
        ("measure_media_audio_alignment", {
            "reference_document_id": "reference-document", "target_document_id": "target-document",
        }),
    ):
        classification = classify_runtime_tool(name, arguments)
        assert classification.effect is RuntimeToolEffect.READ_ONLY


def test_inspect_narration_recovery_is_classified_as_read_only():
    from packages.core.ai.runtime.approval_classifier import classify_runtime_tool
    from packages.core.ai.runtime.tool_effect_classification import RuntimeToolEffect

    classification = classify_runtime_tool(
        "inspect_narration_recovery",
        {
            "transcript_path": "runs/run-1/technical/narration-script.txt",
            "segment_manifest_path": "runs/run-1/technical/segments.json",
            "source_audio_directory": "runs/run-1/audio",
        },
    )

    assert classification.effect is RuntimeToolEffect.READ_ONLY


def test_product_video_qa_tool_schemas_are_strict_and_bounded():
    schemas = {
        schema["function"]["name"]: schema["function"]["parameters"]
        for schema in (
            media_tools.PROBE_MEDIA_SCHEMA,
            media_tools.VERIFY_MEDIA_SOURCES_SCHEMA,
            media_tools.MEASURE_MEDIA_AUDIO_ALIGNMENT_SCHEMA,
            media_tools.VERIFY_STICKMAN_FINAL_MEDIA_SCHEMA,
            media_tools.RENDER_FRAME_SAMPLES_SCHEMA,
            media_tools.ANALYZE_AUDIO_SCHEMA,
            media_tools.VALIDATE_SUBTITLES_SCHEMA,
            media_tools.STILL_TO_VIDEO_SCHEMA,
        )
    }

    for name in (
        "probe_media",
        "verify_media_sources",
        "measure_media_audio_alignment",
        "verify_stickman_final_media",
        "render_frame_samples",
        "analyze_audio",
        "validate_subtitles",
        "still_to_video",
    ):
        assert schemas[name]["additionalProperties"] is False

    from jsonschema import Draft202012Validator

    probe_validator = Draft202012Validator(schemas["probe_media"])
    for arguments in ({"input_path": "audio.wav"}, {"document_id": "document-1"}):
        assert probe_validator.is_valid(arguments)
    assert schemas["verify_stickman_final_media"]["required"] == [
        "final_video_path",
        "subtitle_path",
        "narration_timeline_path",
        "target_duration_seconds",
    ]
    assert schemas["verify_media_sources"]["required"] == [
        "final_video_document_id", "expected_final_video_sha256", "source_audio_document_id",
        "expected_source_audio_sha256", "duration_seconds",
    ]
    assert schemas["measure_media_audio_alignment"]["required"] == [
        "reference_document_id", "target_document_id",
    ]
    assert schemas["measure_media_audio_alignment"]["properties"]["duration_seconds"] == {
        "type": "number", "minimum": 5, "maximum": 60, "default": 20,
    }
    alignment_validator = Draft202012Validator(schemas["measure_media_audio_alignment"])
    assert alignment_validator.is_valid({
        "reference_document_id": "reference-document", "target_document_id": "target-document",
    })
    assert not alignment_validator.is_valid({
        "reference_document_id": "reference-document", "target_document_id": "target-document",
        "input_path": "forbidden-path.mp3",
    })
    assert not alignment_validator.is_valid({
        "reference_document_id": "reference-document", "target_document_id": "target-document",
        "duration_seconds": 4.9,
    })
    assert schemas["render_frame_samples"]["required"] == ["output_dir"]
    frame_validator = Draft202012Validator(schemas["render_frame_samples"])
    assert frame_validator.is_valid({"input_path": "video.mp4", "output_dir": "frames"})
    assert frame_validator.is_valid({"document_id": "video-document", "output_dir": "frames"})
    assert frame_validator.is_valid({
        "document_id": "video-document", "output_dir": "frames", "expected_source_sha256": "a" * 64,
    })
    assert not frame_validator.is_valid({"document_id": "", "output_dir": "frames"})
    assert not frame_validator.is_valid({
        "document_id": "video-document", "output_dir": "frames", "expected_source_sha256": "not-a-hash",
    })
    assert schemas["render_frame_samples"]["properties"]["max_samples"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 24,
        "default": 12,
    }
    assert schemas["render_frame_samples"]["properties"]["interval_seconds"]["minimum"] == 0.25
    audio_validator = Draft202012Validator(schemas["analyze_audio"])
    assert audio_validator.is_valid({"input_path": "audio.wav"})
    assert audio_validator.is_valid({"document_id": "audio-document"})
    assert audio_validator.is_valid({"document_id": "audio-document", "expected_source_sha256": "b" * 64})
    assert not audio_validator.is_valid({"document_id": ""})
    assert not audio_validator.is_valid({"document_id": "audio-document", "expected_source_sha256": "not-a-hash"})
    assert schemas["analyze_audio"]["properties"]["loudness_tolerance_lu"] == {
        "type": "number",
        "minimum": 0,
        "maximum": 3,
        "default": 0,
    }
    assert schemas["validate_subtitles"]["required"] == ["subtitle_path"]
    assert schemas["still_to_video"]["required"] == ["input_path", "output_name"]
    assert schemas["still_to_video"]["properties"]["duration_seconds"]["minimum"] == 0.1
    assert schemas["still_to_video"]["properties"]["duration_seconds"]["maximum"] == 30


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "extra"),
    [
        (media_tools._render_frame_samples_handler, {"output_dir": "frames"}),
        (media_tools._analyze_audio_handler, {}),
    ],
)
async def test_document_source_hash_is_rejected_for_path_inputs_and_must_be_hex(handler, extra):
    path_hash = json.loads(await handler(
        entity_id="entity-1", input_path="source.mp4", expected_source_sha256="a" * 64, **extra,
    ))
    malformed_hash = json.loads(await handler(
        entity_id="entity-1", document_id="source-document", expected_source_sha256="not-a-hash", **extra,
    ))
    missing_source = json.loads(await handler(entity_id="entity-1", **extra))
    multiple_sources = json.loads(await handler(
        entity_id="entity-1", input_path="source.mp4", document_id="source-document", **extra,
    ))

    assert path_hash["error"] == "expected_source_sha256 requires document_id"
    assert malformed_hash["error"] == "expected_source_sha256 must be a 64-character hexadecimal SHA-256"
    assert missing_source["error"].startswith("Neither input_path nor document_id")
    # The caller learns which value to drop, not just the rule it broke.
    assert "'source.mp4'" in multiple_sources["error"] and "'source-document'" in multiple_sources["error"]


@pytest.mark.asyncio
async def test_measure_media_audio_alignment_uses_workspace_document_scope(monkeypatch):
    observed = {}

    async def fake_measure(**kwargs):
        observed.update(kwargs)
        return {"status": "completed", "measured": True, "target_time_offset_seconds": 0.125}

    monkeypatch.setattr(
        "packages.core.services.workspace_media_source_verification.measure_media_audio_alignment",
        fake_measure,
    )

    result = json.loads(
        await media_tools._measure_media_audio_alignment_handler(
            entity_id="entity-1",
            user_id="user-1",
            workspace_id="workspace-1",
            conversation_id="conversation-1",
            reference_document_id="reference-document",
            target_document_id="target-document",
            reference_start_seconds=12.5,
            target_start_seconds=12.625,
            duration_seconds=25,
        )
    )

    assert result == {
        "status": "completed", "measured": True, "target_time_offset_seconds": 0.125,
    }
    assert observed == {
        "entity_id": "entity-1",
        "user_id": "user-1",
        "workspace_id": "workspace-1",
        "conversation_id": "conversation-1",
        "tool_name": "measure_media_audio_alignment",
        "reference_document_id": "reference-document",
        "target_document_id": "target-document",
        "reference_start_seconds": 12.5,
        "target_start_seconds": 12.625,
        "duration_seconds": 25,
    }


@pytest.mark.asyncio
async def test_measure_media_audio_alignment_requires_active_workspace_user_and_returns_tool_error():
    result = json.loads(
        await media_tools._measure_media_audio_alignment_handler(
            entity_id="entity-1",
            workspace_id="workspace-1",
            reference_document_id="reference-document",
            target_document_id="target-document",
        )
    )

    assert result["status"] == "error"
    assert result["code"] == "media_audio_alignment_failed"
    assert "active Workspace and user" in result["error"]


@pytest.mark.asyncio
async def test_measure_media_audio_alignment_preserves_measurement_failure_code(monkeypatch):
    from packages.core.services.workspace_media_source_verification import (
        MediaSourceVerificationError,
    )

    async def failed_measure(**_kwargs):
        raise MediaSourceVerificationError("The requested media span cannot be decoded.")

    monkeypatch.setattr(
        "packages.core.services.workspace_media_source_verification.measure_media_audio_alignment",
        failed_measure,
    )

    result = json.loads(
        await media_tools._measure_media_audio_alignment_handler(
            entity_id="entity-1",
            user_id="user-1",
            workspace_id="workspace-1",
            reference_document_id="reference-document",
            target_document_id="target-document",
        )
    )

    assert result == {
        "status": "error",
        "code": "media_audio_alignment_failed",
        "error": "The requested media span cannot be decoded.",
    }


@pytest.mark.asyncio
async def test_verify_stickman_final_media_uses_measured_receipts(monkeypatch, tmp_path):
    workspace_base_dir = "Workspaces/_by_id/workspace-folder"
    run_root = tmp_path / workspace_base_dir / "runs" / "lineage-1"
    final_video = run_root / "final" / "video.mp4"
    subtitle = run_root / "subtitles" / "final.ass"
    timeline = run_root / "technical" / "narration-timeline.json"
    final_video.parent.mkdir(parents=True)
    subtitle.parent.mkdir(parents=True)
    timeline.parent.mkdir(parents=True)
    final_video.write_bytes(b"video")
    subtitle.write_text("[Script Info]\n", encoding="utf-8")
    timeline.write_text(json.dumps({"quality_warnings": []}), encoding="utf-8")

    async def fake_workspace_base_dir(**_kwargs):
        return workspace_base_dir

    async def fake_probe(_ffprobe, path):
        assert path == str(final_video)
        return {
            "decodable": True,
            "duration_seconds": 120.4,
            "has_video": True,
            "has_audio": True,
            "video_stream": {"width": 1280, "height": 720},
        }

    async def fake_audio(**kwargs):
        assert kwargs["input_path"] == (
            "Workspaces/_by_id/workspace-folder/runs/lineage-1/final/video.mp4"
        )
        assert kwargs["loudness_tolerance_lu"] == 0.5
        return json.dumps({"status": "completed", "verdict": "pass"})

    async def fake_subtitles(**kwargs):
        assert kwargs["subtitle_path"] == (
            "Workspaces/_by_id/workspace-folder/runs/lineage-1/subtitles/final.ass"
        )
        assert kwargs["media_path"] == (
            "Workspaces/_by_id/workspace-folder/runs/lineage-1/final/video.mp4"
        )
        return json.dumps({"status": "completed", "verdict": "pass", "cue_count": 12})

    async def fake_documents(entity_id, rel_paths):
        assert entity_id == "entity-1"
        assert rel_paths == [
            "Workspaces/_by_id/workspace-folder/runs/lineage-1/final/video.mp4"
        ]
        return {
            rel_paths[0]: {
                "document_id": "document-final-video",
                "name": "video.mp4",
                "fs_path": rel_paths[0],
                "mime_type": "video/mp4",
                "file_type": "mp4",
                "file_size": 5,
            }
        }

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", fake_workspace_base_dir)
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", fake_probe)
    monkeypatch.setattr(media_tools, "_analyze_audio_handler", fake_audio)
    monkeypatch.setattr(media_tools, "_validate_subtitles_handler", fake_subtitles)
    monkeypatch.setattr(media_tools, "_lookup_documents_by_rel_paths", fake_documents)

    result = json.loads(
        await media_tools._verify_stickman_final_media_handler(
            entity_id="entity-1",
            final_video_path=(
                "Workspaces/_by_id/workspace-folder/runs/lineage-1/final/video.mp4"
            ),
            subtitle_path=(
                "Workspaces/_by_id/workspace-folder/runs/lineage-1/subtitles/final.ass"
            ),
            narration_timeline_path=(
                "Workspaces/_by_id/workspace-folder/runs/lineage-1/technical/"
                "narration-timeline.json"
            ),
            target_duration_seconds=120,
            workflow_lineage_root_run_id="lineage-1",
        )
    )

    assert result["status"] == "completed"
    assert result["publication_ready"] is True
    assert result["verified_video_source"] == (
        "Workspaces/_by_id/workspace-folder/runs/lineage-1/final/video.mp4"
    )
    assert result["document_id"] == "document-final-video"
    assert result["filename"] == "video.mp4"
    assert result["sha256"] == hashlib.sha256(b"video").hexdigest()
    assert result["duration_seconds"] == 120.4
    assert result["duration_tolerance_seconds"] == 6.0
    assert result["duration_within_target_tolerance"] is True
    assert result["subtitle_cue_count"] == 12


@pytest.mark.asyncio
async def test_verify_stickman_final_media_keeps_a_series_episode_in_its_project_folder(monkeypatch, tmp_path):
    """A series episode is made in its project folder; its video and thumbnail become the episode's results."""
    home = "Workspaces/_by_id/workspace-folder"
    episode = f"{home}/projects/daily-calm/e02-slow-mornings"
    for rel, data in (("final/video.mp4", b"video"), ("subtitles/final.ass", b"[Script Info]\n"),
                      ("technical/narration-timeline.json", b'{"quality_warnings": []}')):
        (tmp_path / episode / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / episode / rel).write_bytes(data)
    marked = []

    async def base_dir(**_kwargs):
        return home

    async def probe(_ffprobe, _path):
        # The planned 60 seconds plus the series' 3-second intro.
        return {"decodable": True, "duration_seconds": 63.4, "has_video": True, "has_audio": True,
                "video_stream": {"width": 1280, "height": 720}}

    async def passes(**_kwargs):
        return json.dumps({"status": "completed", "verdict": "pass", "cue_count": 9})

    async def documents(_entity_id, rel_paths):
        return {rel_paths[0]: {"document_id": "doc-video", "fs_path": rel_paths[0], "mime_type": "video/mp4"}}

    async def mark(entity_id, folder, final_paths):
        marked.append((entity_id, folder, final_paths))

    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path))
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", base_dir)
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", probe)
    monkeypatch.setattr(media_tools, "_analyze_audio_handler", passes)
    monkeypatch.setattr(media_tools, "_validate_subtitles_handler", passes)
    monkeypatch.setattr(media_tools, "_lookup_documents_by_rel_paths", documents)
    monkeypatch.setattr(media_tools, "mark_production_results", mark)

    result = json.loads(await media_tools._verify_stickman_final_media_handler(
        entity_id="entity-1", final_video_path=f"{episode}/final/video.mp4",
        subtitle_path=f"{episode}/subtitles/final.ass",
        narration_timeline_path=f"{episode}/technical/narration-timeline.json",
        target_duration_seconds=60, opening_seconds=3,
        result_paths=["projects/daily-calm/e02-slow-mornings/thumbnail.png"],
        workflow_lineage_root_run_id="lineage-1",
        _workflow_project_root_from_context="projects/daily-calm/e02-slow-mornings",
    ))

    assert result["publication_ready"] is True, result["findings"]
    assert marked == [("entity-1", episode, {f"{episode}/final/video.mp4", f"{episode}/thumbnail.png"})]


@pytest.mark.asyncio
async def test_verify_stickman_final_media_preserves_audio_qa_failure_details(
    monkeypatch,
    tmp_path,
):
    run_root = tmp_path / "runs" / "lineage-1"
    final_video = run_root / "final" / "video.mp4"
    subtitle = run_root / "subtitles" / "final.ass"
    timeline = run_root / "technical" / "narration-timeline.json"
    final_video.parent.mkdir(parents=True)
    subtitle.parent.mkdir(parents=True)
    timeline.parent.mkdir(parents=True)
    final_video.write_bytes(b"video")
    subtitle.write_text("[Script Info]\n", encoding="utf-8")
    timeline.write_text(json.dumps({"quality_warnings": []}), encoding="utf-8")

    audio_qa = {
        "status": "completed",
        "verdict": "fail",
        "duration_seconds": 120.033,
        "non_empty": True,
        "integrated_lufs": -15.8,
        "loudness_range_lu": 6.4,
        "true_peak_dbfs": -1.5,
        "clipping_detected": False,
        "total_silence_seconds": 28.1,
        "leading_silence_seconds": 0.0,
        "trailing_silence_seconds": 0.0,
        "silence_ratio": 0.2341,
        "thresholds": {
            "target_lufs_min": -15.0,
            "target_lufs_max": -13.0,
            "max_true_peak_dbfs": -1.0,
            "max_silence_ratio": 0.35,
        },
        "findings": [
            {
                "code": "integrated_loudness_out_of_range",
                "actual_lufs": -15.8,
                "minimum_lufs": -15.0,
                "maximum_lufs": -13.0,
            }
        ],
    }

    async def fake_workspace_base_dir(**_kwargs):
        return ""

    async def fake_probe(_ffprobe, _path):
        return {
            "decodable": True,
            "duration_seconds": 120.033,
            "has_video": True,
            "has_audio": True,
            "video_stream": {"width": 1280, "height": 720},
        }

    async def fake_audio(**_kwargs):
        return json.dumps(audio_qa)

    async def fake_subtitles(**_kwargs):
        return json.dumps({"status": "completed", "verdict": "pass", "cue_count": 1})

    async def fake_documents(_entity_id, rel_paths):
        return {
            rel_paths[0]: {
                "document_id": "document-final-video",
                "name": "video.mp4",
                "fs_path": rel_paths[0],
                "mime_type": "video/mp4",
                "file_type": "mp4",
                "file_size": 5,
            }
        }

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", fake_workspace_base_dir)
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", fake_probe)
    monkeypatch.setattr(media_tools, "_analyze_audio_handler", fake_audio)
    monkeypatch.setattr(media_tools, "_validate_subtitles_handler", fake_subtitles)
    monkeypatch.setattr(media_tools, "_lookup_documents_by_rel_paths", fake_documents)

    result = json.loads(
        await media_tools._verify_stickman_final_media_handler(
            entity_id="entity-1",
            final_video_path="runs/lineage-1/final/video.mp4",
            subtitle_path="runs/lineage-1/subtitles/final.ass",
            narration_timeline_path="runs/lineage-1/technical/narration-timeline.json",
            target_duration_seconds=120,
            workflow_lineage_root_run_id="lineage-1",
        )
    )

    assert result["publication_ready"] is False
    assert result["audio_qa"] == audio_qa
    assert result["findings"] == [
        {
            "code": "final_media_audio_qa_failed",
            "audio_qa": audio_qa,
        }
    ]
    assert result["blocker"] == "final_media_audio_qa_failed"


@pytest.mark.asyncio
async def test_verify_stickman_final_media_blocks_missing_narration_quality_evidence(
    monkeypatch,
    tmp_path,
):
    run_root = tmp_path / "runs" / "lineage-1"
    final_video = run_root / "final" / "video.mp4"
    subtitle = run_root / "subtitles" / "final.ass"
    timeline = run_root / "technical" / "narration-timeline.json"
    final_video.parent.mkdir(parents=True)
    subtitle.parent.mkdir(parents=True)
    timeline.parent.mkdir(parents=True)
    final_video.write_bytes(b"video")
    subtitle.write_text("[Script Info]\n", encoding="utf-8")
    timeline.write_text(
        json.dumps(
            {
                "quality_warnings": [
                    {"code": "narration_quality_evidence_unavailable_after_reconstruction"}
                ]
            }
        ),
        encoding="utf-8",
    )

    async def fake_workspace_base_dir(**_kwargs):
        return ""

    async def fake_probe(_ffprobe, _path):
        return {
            "decodable": True,
            "duration_seconds": 120.0,
            "has_video": True,
            "has_audio": True,
            "video_stream": {"width": 1280, "height": 720},
        }

    async def fake_audio(**_kwargs):
        return json.dumps({"status": "completed", "verdict": "pass"})

    async def fake_subtitles(**_kwargs):
        return json.dumps({"status": "completed", "verdict": "pass", "cue_count": 1})

    async def fake_documents(_entity_id, rel_paths):
        return {
            rel_paths[0]: {
                "document_id": "document-final-video",
                "name": "video.mp4",
                "fs_path": rel_paths[0],
                "mime_type": "video/mp4",
                "file_type": "mp4",
                "file_size": 5,
            }
        }

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", fake_workspace_base_dir)
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", fake_probe)
    monkeypatch.setattr(media_tools, "_analyze_audio_handler", fake_audio)
    monkeypatch.setattr(media_tools, "_validate_subtitles_handler", fake_subtitles)
    monkeypatch.setattr(media_tools, "_lookup_documents_by_rel_paths", fake_documents)

    result = json.loads(
        await media_tools._verify_stickman_final_media_handler(
            entity_id="entity-1",
            final_video_path="runs/lineage-1/final/video.mp4",
            subtitle_path="runs/lineage-1/subtitles/final.ass",
            narration_timeline_path="runs/lineage-1/technical/narration-timeline.json",
            target_duration_seconds=120,
            workflow_lineage_root_run_id="lineage-1",
        )
    )

    assert result["status"] == "completed"
    assert result["publication_ready"] is False
    assert {item["code"] for item in result["findings"]} == {
        "narration_quality_evidence_unavailable_after_reconstruction"
    }


def test_align_subtitles_accepts_canonical_transcript_and_audio_sources():
    props = media_tools.ALIGN_SUBTITLES_SCHEMA["function"]["parameters"]["properties"]

    assert "transcript_path" in props
    assert "audio_path" in props


def test_build_narration_timeline_requires_canonical_transcript_and_segments():
    schemas = {
        schema["function"]["name"]: schema["function"]["parameters"]
        for schema, _handler in media_tools.get_tools()
    }

    schema = schemas["build_narration_timeline"]

    assert schema["required"] == ["transcript_path", "segments"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["segments"]["minItems"] == 1
    assert schema["properties"]["segments"]["items"]["required"] == ["audio_path"]
    assert schema["properties"]["segments"]["items"]["properties"][
        "start_seconds"
    ]["minimum"] == 0
    assert schema["properties"]["block_durations_seconds"]["minItems"] == 1
    assert schema["properties"]["minimum_block_fill_ratio"]["default"] == 0.72
    assert schema["properties"]["maximum_block_fill_ratio"]["default"] == 0.9
    assert schema["properties"]["initial_quality_warnings"] == {
        "type": "array",
        "items": {"type": "object"},
        "description": (
            "Previously measured narration timing warnings that must remain attached "
            "when rebuilding a timeline from unchanged normalized audio."
        ),
    }


def test_narration_recovery_schema_keeps_block_repair_opt_in():
    schemas = {
        schema["function"]["name"]: schema["function"]["parameters"]
        for schema, _handler in media_tools.get_tools()
    }

    inspector = schemas["inspect_narration_recovery"]
    preparer = schemas["prepare_narration_timeline"]

    assert inspector["properties"]["block_durations_seconds"]["minItems"] == 1
    assert "block_durations_seconds" not in inspector["required"]
    assert preparer["properties"]["force_normalize_segment_ids"] == {
        "type": "array",
        "items": {"type": "string", "pattern": "^S[0-9]{3}$"},
        "uniqueItems": True,
        "description": (
            "Exact repaired source segment IDs whose existing normalized "
            "derivatives must not be reused."
        ),
    }
    assert "force_normalize_segment_ids" not in preparer["required"]


def test_narration_segment_cue_bounds_use_decoded_duration_and_silence():
    start, end = media_tools._narration_segment_cue_bounds(
        duration_seconds=2.5,
        leading_silence_seconds=0.3,
        trailing_silence_seconds=0.2,
        padding_seconds=0.08,
    )

    assert start == pytest.approx(0.22)
    assert end == pytest.approx(2.38)


@pytest.mark.asyncio
async def test_build_narration_timeline_writes_measured_cues_without_stt(monkeypatch, tmp_path):
    (tmp_path / "narration-script.txt").write_text(
        "First line. Second line.", encoding="utf-8"
    )
    (tmp_path / "line-1.wav").write_bytes(b"RIFF-first")
    (tmp_path / "line-2.wav").write_bytes(b"RIFF-second")

    async def fake_probe(_ffprobe, path):
        return {"duration_seconds": 2.5 if path.endswith("line-1.wav") else 1.5}

    async def fake_run(args, *, timeout_seconds):
        assert timeout_seconds >= 120
        input_path = args[args.index("-i") + 1]
        if input_path.endswith("line-1.wav"):
            return "", "silence_start: 0\nsilence_end: 0.3\nsilence_start: 2.3\nsilence_end: 2.5\n"
        return "", "silence_start: 0\nsilence_end: 0.1\nsilence_start: 1.1\nsilence_end: 1.5\n"

    async def fake_provenance(*, audio_rel_path, transcript, **_kwargs):
        assert audio_rel_path in {"line-1.wav", "line-2.wav"}
        assert transcript in {"First line.", "Second line."}
        return True

    async def unexpected_stt(**_kwargs):
        raise AssertionError("segment timing must not call STT")

    async def fake_target(*, output_name, **_kwargs):
        filename = Path(output_name).name
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(tmp_path / filename),
            rel_path=filename,
            filename=filename,
        )

    def fake_write(_entity_id, rel_path, data, **_kwargs):
        target = tmp_path / rel_path
        target.write_bytes(data)
        return str(target)

    registered = []

    async def fake_register(**kwargs):
        registered.append(kwargs)
        return f"doc-{len(registered)}"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(
        "packages.core.services.entity_fs.write_entity_file_atomic",
        fake_write,
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_run_process", fake_run)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", fake_provenance)
    monkeypatch.setattr(media_tools, "_transcribe_narration_audio", unexpected_stt)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(
        await media_tools._build_narration_timeline_handler(
            entity_id="entity-1",
            user_id="user-1",
            transcript_path="narration-script.txt",
            segments=[
                {"audio_path": "line-1.wav", "text": "First line."},
                {
                    "audio_path": "line-2.wav",
                    "text": "Second line.",
                    "start_seconds": 15,
                },
            ],
            manifest_name="narration-manifest.json",
            timeline_name="narration-timeline.json",
            cues_name="subtitle-cues.json",
            require_normalized_segments=False,
            initial_quality_warnings=[{"code": "prior_timing_warning"}],
        )
    )

    assert result["status"] == "completed"
    assert result["total_duration_seconds"] == pytest.approx(16.5)
    assert result["cue_count"] == 2
    assert result["timing_source"] == "measured_tts_segment_audio"
    assert result["quality_warnings"] == [{"code": "prior_timing_warning"}]
    assert result["audio_tracks"] == [
        {
            "id": "narration-001",
            "type": "narration",
            "path": "line-1.wav",
            "start": 0.0,
            "end": 2.5,
        },
        {
            "id": "narration-002",
            "type": "narration",
            "path": "line-2.wav",
            "start": 15.0,
            "end": 16.5,
        },
    ]
    cues = json.loads((tmp_path / "subtitle-cues.json").read_text(encoding="utf-8"))
    assert cues["cues"] == [
        {
            "type": "narration",
            "text": "First line.",
            "start": 0.22,
            "end": 2.38,
            "measured": True,
            "timing_source": "measured_tts_segment_audio",
        },
        {
            "type": "narration",
            "text": "Second line.",
            "start": 15.02,
            "end": 16.18,
            "measured": True,
            "timing_source": "measured_tts_segment_audio",
        },
    ]
    manifest = json.loads((tmp_path / "narration-manifest.json").read_text(encoding="utf-8"))
    timeline = json.loads((tmp_path / "narration-timeline.json").read_text(encoding="utf-8"))
    assert manifest["quality_warnings"] == [{"code": "prior_timing_warning"}]
    assert timeline["quality_warnings"] == [{"code": "prior_timing_warning"}]
    assert len(registered) == 3


@pytest.mark.asyncio
async def test_build_narration_timeline_rejects_segment_with_mismatched_provenance(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "narration-script.txt").write_text("Exact line.", encoding="utf-8")
    (tmp_path / "line-1.wav").write_bytes(b"RIFF-first")

    async def mismatched_provenance(**_kwargs):
        return False

    async def receipt_provenance(**_kwargs):
        return "Different line.", "line-1.wav"

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        media_tools,
        "_audio_prompt_matches_transcript",
        mismatched_provenance,
    )
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", receipt_provenance)

    result = json.loads(
        await media_tools._build_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="narration-script.txt",
            segments=[{"audio_path": "line-1.wav", "text": "Exact line."}],
            require_normalized_segments=False,
        )
    )

    assert result["status"] == "error"
    assert result["code"] == "narration_segment_provenance_mismatch"
    assert result["provided_text"] == "Exact line."
    assert result["receipt_text"] == "Different line."


@pytest.mark.asyncio
async def test_build_narration_timeline_derives_text_from_audio_receipt(monkeypatch, tmp_path):
    (tmp_path / "narration-script.txt").write_text("Receipt line.", encoding="utf-8")
    (tmp_path / "line-1.wav").write_bytes(b"RIFF-first")

    async def receipt_provenance(**_kwargs):
        return "Receipt line.", "tts-source.wav"

    async def matching_provenance(*, transcript, **_kwargs):
        assert transcript == "Receipt line."
        return True

    async def fake_profile(**_kwargs):
        return {
            "version": 1,
            "provider": "google",
            "model": "tts",
            "voice": "Puck",
            "voice_instructions": "Clear.",
        }

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 1.0}

    async def fake_run(_args, *, timeout_seconds):
        assert timeout_seconds >= 120
        return "", ""

    async def fake_target(*, output_name, **_kwargs):
        filename = Path(output_name).name
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(tmp_path / filename),
            rel_path=filename,
            filename=filename,
        )

    def fake_write(_entity_id, rel_path, data, **_kwargs):
        target = tmp_path / rel_path
        target.write_bytes(data)
        return str(target)

    async def fake_register(**_kwargs):
        return "doc-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(
        "packages.core.services.entity_fs.write_entity_file_atomic", fake_write
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", receipt_provenance)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", matching_provenance)
    monkeypatch.setattr(media_tools, "_audio_narrator_profile", fake_profile)
    monkeypatch.setattr(media_tools, "_audio_narrator_provenance", _with_reference(fake_profile))
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_run_process", fake_run)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)
    result = json.loads(
        await media_tools._build_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="narration-script.txt",
            segments=[{"audio_path": "line-1.wav"}],
            manifest_name="manifest.json",
            timeline_name="timeline.json",
            cues_name="cues.json",
            require_normalized_segments=False,
        )
    )

    assert result["status"] == "completed"
    cues = json.loads((tmp_path / "cues.json").read_text(encoding="utf-8"))
    assert cues["cues"][0]["text"] == "Receipt line."


@pytest.mark.asyncio
async def test_build_narration_timeline_rejects_segments_with_different_narrator_profiles(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "narration-script.txt").write_text(
        "First line. Second line.", encoding="utf-8"
    )
    (tmp_path / "line-1.wav").write_bytes(b"RIFF-first")
    (tmp_path / "line-2.wav").write_bytes(b"RIFF-second")

    async def fake_provenance(**_kwargs):
        return True

    async def fake_profile(*, audio_rel_path, **_kwargs):
        return {
            "version": 1,
            "provider": "google",
            "model": "google/gemini-3.1-flash-tts-preview",
            "voice": "Puck" if audio_rel_path.endswith("line-1.wav") else "Zephyr",
            "voice_instructions": "Warm, deliberate delivery.",
        }

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 1.0}

    async def fake_run(_args, *, timeout_seconds):
        assert timeout_seconds >= 120
        return "", ""

    async def fake_target(*, output_name, **_kwargs):
        filename = Path(output_name).name
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(tmp_path / filename),
            rel_path=filename,
            filename=filename,
        )

    def fake_write(_entity_id, rel_path, data, **_kwargs):
        target = tmp_path / rel_path
        target.write_bytes(data)
        return str(target)

    async def fake_register(**_kwargs):
        return "document-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(
        "packages.core.services.entity_fs.write_entity_file_atomic",
        fake_write,
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", fake_provenance)
    monkeypatch.setattr(media_tools, "_audio_narrator_profile", fake_profile, raising=False)
    monkeypatch.setattr(media_tools, "_audio_narrator_provenance", _with_reference(fake_profile), raising=False)
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_run_process", fake_run)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(
        await media_tools._build_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="narration-script.txt",
            segments=[
                {"audio_path": "line-1.wav", "text": "First line."},
                {"audio_path": "line-2.wav", "text": "Second line."},
            ],
            require_normalized_segments=False,
        )
    )

    assert result["status"] == "error"
    assert result["code"] == "narration_segment_profile_mismatch"


@pytest.mark.asyncio
async def test_build_narration_timeline_requires_duration_normalized_segments(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "narration-script.txt").write_text("Exact line.", encoding="utf-8")
    (tmp_path / "line-1.wav").write_bytes(b"RIFF-first")

    async def missing_normalization(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        media_tools,
        "_audio_normalization_provenance",
        missing_normalization,
    )

    result = json.loads(
        await media_tools._build_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="narration-script.txt",
            segments=[{"audio_path": "line-1.wav", "text": "Exact line."}],
        )
    )

    assert result["status"] == "error"
    assert result["code"] == "narration_segment_not_normalized"


@pytest.mark.asyncio
async def test_build_narration_timeline_rejects_unnatural_normalized_tempo(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "narration-script.txt").write_text("Exact line.", encoding="utf-8")
    (tmp_path / "line-1.wav").write_bytes(b"RIFF-first")

    async def unnatural_normalization(**_kwargs):
        return {
            "operation": "normalize_audio_loudness",
            "target_duration_seconds": 2.0,
            "tempo_factor": 3.25,
            "narration_profile": {"voice": "Puck"},
        }

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        media_tools,
        "_audio_normalization_provenance",
        unnatural_normalization,
    )

    result = json.loads(
        await media_tools._build_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="narration-script.txt",
            segments=[{"audio_path": "line-1.wav"}],
        )
    )

    assert result["status"] == "error"
    assert result["code"] == "narration_segment_tempo_out_of_range"


@pytest.mark.asyncio
async def test_build_narration_timeline_reports_inconsistent_tempo_within_block_as_warning(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "narration-script.txt").write_text("First.Second.", encoding="utf-8")
    (tmp_path / "line-1.wav").write_bytes(b"RIFF-first")
    (tmp_path / "line-2.wav").write_bytes(b"RIFF-second")

    async def normalization(*, audio_rel_path, **_kwargs):
        return {
            "operation": "normalize_audio_loudness",
            "target_duration_seconds": 6.3,
            "tempo_factor": 1.0 if audio_rel_path == "line-1.wav" else 1.25,
            "narration_profile": {"voice": "Puck"},
        }

    async def matching_provenance(**_kwargs):
        return True

    async def same_profile(**_kwargs):
        return {"voice": "Puck"}

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 6.3}

    async def fake_run(_args, *, timeout_seconds):
        assert timeout_seconds >= 120
        return "", ""

    async def fake_target(*, output_name, **_kwargs):
        filename = Path(output_name).name
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(tmp_path / filename),
            rel_path=filename,
            filename=filename,
        )

    def fake_write(_entity_id, rel_path, data, **_kwargs):
        target = tmp_path / rel_path
        target.write_bytes(data)
        return str(target)

    async def fake_register(**_kwargs):
        return "doc-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_audio_normalization_provenance", normalization)
    monkeypatch.setattr(
        media_tools, "_audio_prompt_matches_transcript", matching_provenance
    )
    monkeypatch.setattr(media_tools, "_audio_narrator_profile", same_profile)
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_run_process", fake_run)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(
        "packages.core.services.entity_fs.write_entity_file_atomic", fake_write
    )
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(
        await media_tools._build_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="narration-script.txt",
            segments=[
                {"audio_path": "line-1.wav", "text": "First.", "start_seconds": 0},
                {"audio_path": "line-2.wav", "text": "Second."},
            ],
            block_durations_seconds=[15],
        )
    )

    assert result["status"] == "completed"
    warning = result["quality_warnings"][0]
    assert warning["code"] == "narration_block_tempo_inconsistent"
    assert warning["block_index"] == 1
    assert warning["slowest_tempo_factor"] == 1.0
    assert warning["fastest_tempo_factor"] == 1.25
    assert warning["maximum_relative_spread"] == pytest.approx(
        media_tools.NARRATION_MAX_BLOCK_TEMPO_RELATIVE_SPREAD
    )


@pytest.mark.asyncio
async def test_build_narration_timeline_reports_underfilled_visual_block_as_warning(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "narration-script.txt").write_text("Exact line.", encoding="utf-8")
    (tmp_path / "line-1.wav").write_bytes(b"RIFF-first")

    async def matching_provenance(**_kwargs):
        return True

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 2.0}

    async def fake_run(_args, *, timeout_seconds):
        assert timeout_seconds >= 120
        return "", ""

    async def fake_target(*, output_name, **_kwargs):
        filename = Path(output_name).name
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(tmp_path / filename),
            rel_path=filename,
            filename=filename,
        )

    def fake_write(_entity_id, rel_path, data, **_kwargs):
        target = tmp_path / rel_path
        target.write_bytes(data)
        return str(target)

    async def fake_register(**_kwargs):
        return "doc-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        media_tools,
        "_audio_prompt_matches_transcript",
        matching_provenance,
    )
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_run_process", fake_run)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(
        "packages.core.services.entity_fs.write_entity_file_atomic", fake_write
    )
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(
        await media_tools._build_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="narration-script.txt",
            segments=[
                {"audio_path": "line-1.wav", "text": "Exact line.", "start_seconds": 0}
            ],
            require_normalized_segments=False,
            block_durations_seconds=[15],
        )
    )

    assert result["status"] == "completed"
    warning = result["quality_warnings"][0]
    assert warning["code"] == "narration_block_fill_out_of_range"
    assert warning["block_index"] == 1
    assert warning["measured_fill_ratio"] == pytest.approx(2 / 15, abs=0.0001)
    assert warning["minimum_fill_ratio"] == 0.72
    assert warning["maximum_fill_ratio"] == 0.9


@pytest.mark.asyncio
async def test_build_narration_timeline_reports_missing_boundary_with_aligned_fill_ratio(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "narration-script.txt").write_text("Exact line.", encoding="utf-8")
    (tmp_path / "line-1.wav").write_bytes(b"RIFF-first")

    async def matching_provenance(**_kwargs):
        return True

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 2.0}

    async def fake_run(_args, *, timeout_seconds):
        assert timeout_seconds >= 120
        return "", ""

    async def fake_target(*, output_name, **_kwargs):
        filename = Path(output_name).name
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(tmp_path / filename),
            rel_path=filename,
            filename=filename,
        )

    def fake_write(_entity_id, rel_path, data, **_kwargs):
        target = tmp_path / rel_path
        target.write_bytes(data)
        return str(target)

    async def fake_register(**_kwargs):
        return "doc-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        media_tools,
        "_audio_prompt_matches_transcript",
        matching_provenance,
    )
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_run_process", fake_run)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(
        "packages.core.services.entity_fs.write_entity_file_atomic", fake_write
    )
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(
        await media_tools._build_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="narration-script.txt",
            segments=[
                {"audio_path": "line-1.wav", "text": "Exact line.", "start_seconds": 1}
            ],
            require_normalized_segments=False,
            block_durations_seconds=[5],
        )
    )

    assert result["status"] == "completed"
    assert result["block_fill_ratios"] == pytest.approx([0.6])
    assert len(result["block_fill_ratios"]) == len(result["block_durations_seconds"])
    warning = result["quality_warnings"][0]
    assert warning["code"] == "narration_block_boundary_missing"
    assert warning["block_index"] == 1
    assert warning["expected_start_seconds"] == 0.0
    assert warning["observed_matching_count"] == 1


@pytest.mark.asyncio
async def test_build_narration_timeline_reports_crossed_boundary_with_end_evidence(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "narration-script.txt").write_text("Exact line.", encoding="utf-8")
    (tmp_path / "line-1.wav").write_bytes(b"RIFF-first")

    async def matching_provenance(**_kwargs):
        return True

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 6.0}

    async def fake_run(_args, *, timeout_seconds):
        assert timeout_seconds >= 120
        return "", ""

    async def fake_target(*, output_name, **_kwargs):
        filename = Path(output_name).name
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(tmp_path / filename),
            rel_path=filename,
            filename=filename,
        )

    def fake_write(_entity_id, rel_path, data, **_kwargs):
        target = tmp_path / rel_path
        target.write_bytes(data)
        return str(target)

    async def fake_register(**_kwargs):
        return "doc-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        media_tools,
        "_audio_prompt_matches_transcript",
        matching_provenance,
    )
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_run_process", fake_run)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(
        "packages.core.services.entity_fs.write_entity_file_atomic", fake_write
    )
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(
        await media_tools._build_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="narration-script.txt",
            segments=[
                {"audio_path": "line-1.wav", "text": "Exact line.", "start_seconds": 0}
            ],
            require_normalized_segments=False,
            block_durations_seconds=[5],
        )
    )

    assert result["status"] == "completed"
    warning = next(
        item
        for item in result["quality_warnings"]
        if item["code"] == "narration_block_boundary_crossed"
    )
    assert warning["block_index"] == 1
    assert warning["block_end_seconds"] == 5.0


def test_narration_audio_output_names_preserve_run_namespace():
    assert media_tools._narrator_profile_audio_output_name(
        "runs/topic/audio/normalized/segment-01.wav", "Puck"
    ) == "runs/topic/audio/normalized/puck/segment-01.wav"
    assert media_tools._narrator_profile_audio_output_name(
        "runs/topic/audio/puck/segment-01.wav", "Puck"
    ) == "runs/topic/audio/puck/segment-01.wav"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "segment_id_template",
    ["S{index:03d}", "segment-{index:03d}", "{index:03d}"],
)
@pytest.mark.parametrize("source_extension", ["wav", "mp3"])
async def test_prepare_narration_timeline_uses_one_measured_tempo_per_block(
    monkeypatch,
    tmp_path,
    segment_id_template,
    source_extension,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio" / "puck").mkdir(parents=True)
    (tmp_path / "technical" / "script.txt").write_text(
        "First clause. Second clause. Third clause. Fourth clause.",
        encoding="utf-8",
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [
                {"segment_id": segment_id_template.format(index=1), "block_id": "B01", "text": "First clause."},
                {"segment_id": segment_id_template.format(index=2), "block_id": "B01", "text": "Second clause."},
                {"segment_id": segment_id_template.format(index=3), "block_id": "B02", "text": "Third clause."},
                {"segment_id": segment_id_template.format(index=4), "block_id": "B02", "text": "Fourth clause."},
            ]
        ),
        encoding="utf-8",
    )
    for index in range(1, 5):
        (tmp_path / "audio" / "puck" / f"segment-{index:03d}.{source_extension}").write_bytes(
            b"RIFF"
        )

    durations = {
        f"segment-001.{source_extension}": 4.0,
        f"segment-002.{source_extension}": 8.0,
        f"segment-003.{source_extension}": 3.0,
        f"segment-004.{source_extension}": 9.0,
    }
    normalized_calls = []
    timeline_calls = []

    async def fake_workspace_base(**_kwargs):
        return ""

    async def matching_provenance(**_kwargs):
        return True

    async def same_profile(**_kwargs):
        return {"voice": "Puck"}

    async def fake_probe(_ffprobe, path):
        return {"duration_seconds": durations[Path(path).name]}

    async def fake_normalize(**kwargs):
        normalized_calls.append(kwargs)
        index = len(normalized_calls)
        return json.dumps(
            {
                "status": "completed",
                "fs_path": f"audio/normalized/puck/segment-{index:03d}.wav",
            }
        )

    async def fake_build(**kwargs):
        timeline_calls.append(kwargs)
        return json.dumps(
            {
                "status": "completed",
                "total_duration_seconds": 27.6,
                "minimum_narration_fill_ratio": 0.8,
            }
        )

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", fake_workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", matching_provenance)
    monkeypatch.setattr(media_tools, "_audio_narrator_profile", same_profile)
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_normalize_audio_loudness_handler", fake_normalize)
    monkeypatch.setattr(media_tools, "_build_narration_timeline_handler", fake_build)

    result = json.loads(
        await media_tools._prepare_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
            normalized_output_directory="audio/normalized",
            block_durations_seconds=[15, 15],
            timeline_name="technical/timeline.json",
        )
    )

    assert result["status"] == "completed"
    assert result["source_segment_count"] == 4
    assert result["normalized_segment_count"] == 4
    assert result["block_tempo_factors"] == {"B01": pytest.approx(12 / 12.6), "B02": pytest.approx(12 / 12.6)}
    assert result["block_occupancy_ratios"] == {"B01": 0.84, "B02": 0.84}
    first_targets = [
        call["target_duration_seconds"] for call in normalized_calls[:2]
    ]
    assert first_targets == pytest.approx([4.2, 8.4])
    assert first_targets[1] / first_targets[0] == pytest.approx(2.0)
    assert timeline_calls[0]["segments"] == [
        {"audio_path": "audio/normalized/puck/segment-001.wav", "start_seconds": 0.0},
        {"audio_path": "audio/normalized/puck/segment-002.wav"},
        {"audio_path": "audio/normalized/puck/segment-003.wav", "start_seconds": 15.0},
        {"audio_path": "audio/normalized/puck/segment-004.wav"},
    ]


@pytest.mark.asyncio
async def test_prepare_narration_timeline_adapts_fill_before_slowing_below_natural_tempo(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio" / "alloy").mkdir(parents=True)
    (tmp_path / "technical" / "script.txt").write_text("A short natural clause.", encoding="utf-8")
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps([{"segment_id": "segment-001", "block_id": "B01", "text": "A short natural clause."}]),
        encoding="utf-8",
    )
    (tmp_path / "audio" / "alloy" / "segment-001.mp3").write_bytes(b"ID3")
    normalized_calls = []

    async def fake_workspace_base(**_kwargs):
        return ""

    async def matching_provenance(**_kwargs):
        return True

    async def same_profile(**_kwargs):
        return {"voice": "Alloy"}

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 3.0}

    async def fake_normalize(**kwargs):
        normalized_calls.append(kwargs)
        return json.dumps({"status": "completed", "fs_path": "audio/normalized/segment-001.wav"})

    async def fake_build(**_kwargs):
        return json.dumps({"status": "completed", "minimum_narration_fill_ratio": 0.8})

    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path))
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", fake_workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", matching_provenance)
    monkeypatch.setattr(media_tools, "_audio_narrator_profile", same_profile)
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_normalize_audio_loudness_handler", fake_normalize)
    monkeypatch.setattr(media_tools, "_build_narration_timeline_handler", fake_build)

    result = json.loads(
        await media_tools._prepare_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
            normalized_output_directory="audio/normalized",
            block_durations_seconds=[5],
            occupancy_ratio=0.84,
            minimum_block_fill_ratio=0.72,
            maximum_block_fill_ratio=0.9,
            timeline_name="technical/timeline.json",
        )
    )

    assert result["status"] == "completed"
    assert result["block_occupancy_ratios"] == {"B01": 0.8}
    assert result["block_tempo_factors"] == {"B01": 0.75}
    assert normalized_calls[0]["target_duration_seconds"] == pytest.approx(4.0)


@pytest.mark.asyncio
async def test_inspect_narration_recovery_reuses_receipts_by_prompt_not_filename(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio").mkdir()
    (tmp_path / "technical" / "script.txt").write_text(
        "First clause. Second clause. Third clause.", encoding="utf-8"
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [
                {"segment_id": "S001", "block_id": "B01", "text": "First clause."},
                {"segment_id": "S002", "block_id": "B01", "text": "Second clause."},
                {"segment_id": "S003", "block_id": "B01", "text": "Third clause."},
            ]
        ),
        encoding="utf-8",
    )
    for name in ("segment-001.wav", "segment-002.wav", "segment-003.wav"):
        (tmp_path / "audio" / name).write_bytes(b"RIFF")

    prompts = {
        "audio/segment-001.wav": "First clause.",
        "audio/segment-002.wav": "Third clause.",
        "audio/segment-003.wav": "Second clause.",
    }

    async def provenance(*, audio_rel_path, **_kwargs):
        return prompts[audio_rel_path], audio_rel_path

    async def workspace_base(**_kwargs):
        return ""

    async def readable_probe(_ffprobe, _path):
        return {"duration_seconds": 1.0}

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", provenance)
    monkeypatch.setattr(media_tools, "_probe_media", readable_probe)

    result = json.loads(
        await media_tools._inspect_narration_recovery_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
        )
    )

    assert result["status"] == "completed"
    assert result["recovery_action"] == "continue"
    assert result["reused_segment_ids"] == ["S001", "S002", "S003"]
    assert result["repair_segments"] == []
    assert result["source_segments"] == [
        {"segment_id": "S001", "source_path": "audio/segment-001.wav"},
        {"segment_id": "S002", "source_path": "audio/segment-003.wav"},
        {"segment_id": "S003", "source_path": "audio/segment-002.wav"},
    ]


@pytest.mark.asyncio
async def test_inspect_narration_recovery_repairs_only_unfit_duration_anomaly(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio" / "puck").mkdir(parents=True)
    segments = [
        {"segment_id": "S001", "block_id": "B01", "text": "First normal clause."},
        {"segment_id": "S002", "block_id": "B01", "text": "pause for five seconds."},
        {"segment_id": "S003", "block_id": "B01", "text": "Another normal clause."},
        {"segment_id": "S004", "block_id": "B01", "text": "Fourth normal clause."},
        {"segment_id": "S005", "block_id": "B02", "text": "Final normal clause."},
    ]
    (tmp_path / "technical" / "script.txt").write_text(
        " ".join(item["text"] for item in segments), encoding="utf-8"
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(segments), encoding="utf-8"
    )
    durations = {
        "segment-001.wav": 3.0,
        "segment-002.wav": 14.8,
        "segment-003.wav": 3.0,
        "segment-004.wav": 3.0,
        "segment-005.wav": 3.0,
    }
    prompts = {}
    for index, item in enumerate(segments, start=1):
        path = tmp_path / "audio" / "puck" / f"segment-{index:03d}.wav"
        path.write_bytes(b"RIFF")
        prompts[f"audio/puck/segment-{index:03d}.wav"] = item["text"]

    async def workspace_base(**_kwargs):
        return ""

    async def provenance(*, audio_rel_path, **_kwargs):
        return prompts[audio_rel_path], audio_rel_path

    async def fake_probe(_ffprobe, path):
        return {"duration_seconds": durations[Path(path).name]}

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", provenance)
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)

    result = json.loads(
        await media_tools._inspect_narration_recovery_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
            block_durations_seconds=[15, 15],
        )
    )

    assert result["status"] == "repair_required"
    assert result["recovery_action"] == "repair_segments"
    assert result["code"] == "narration_source_duration_anomaly"
    assert result["reused_segment_ids"] == ["S001", "S003", "S004", "S005"]
    assert result["repair_segments"] == [
        {
            "segment_id": "S002",
            "text": "pause for five seconds.",
            "output_name": "audio/segment-002.wav",
        }
    ]
    assert result["inventory"]["warnings"] == [
        {
            "code": "narration_source_duration_anomaly",
            "segment_id": "S002",
            "block_id": "B01",
            "source_path": "audio/puck/segment-002.wav",
            "duration_seconds": 14.8,
        }
    ]


@pytest.mark.asyncio
async def test_inspect_narration_recovery_accepts_ordered_numeric_segment_ids(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "technical" / "script.txt").write_text(
        "First clause. Second clause.", encoding="utf-8"
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [
                {"segment_id": "001", "block_id": "B01", "text": "First clause."},
                {"segment_id": "002", "block_id": "B01", "text": "Second clause."},
            ]
        ),
        encoding="utf-8",
    )

    async def unexpected_provenance(**_kwargs):
        raise AssertionError("missing source directory must not inspect provenance")

    async def workspace_base(**_kwargs):
        return ""

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", unexpected_provenance)

    result = json.loads(
        await media_tools._inspect_narration_recovery_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio/missing",
        )
    )

    assert result["status"] == "repair_required"
    assert result["recovery_action"] == "repair_segments"
    assert result["repair_segments"] == [
        {
            "segment_id": "S001",
            "text": "First clause.",
            "output_name": "audio/missing/segment-001.wav",
        },
        {
            "segment_id": "S002",
            "text": "Second clause.",
            "output_name": "audio/missing/segment-002.wav",
        },
    ]


@pytest.mark.asyncio
async def test_inspect_narration_recovery_repairs_all_segments_when_source_directory_missing(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "technical" / "script.txt").write_text(
        "First clause. Second clause.", encoding="utf-8"
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [
                {"segment_id": "S001", "block_id": "B01", "text": "First clause."},
                {"segment_id": "S002", "block_id": "B01", "text": "Second clause."},
            ]
        ),
        encoding="utf-8",
    )

    async def unexpected_provenance(**_kwargs):
        raise AssertionError("missing source directory must not inspect provider provenance")

    async def workspace_base(**_kwargs):
        return ""

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", unexpected_provenance)

    result = json.loads(
        await media_tools._inspect_narration_recovery_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio/missing",
        )
    )

    assert result["status"] == "repair_required"
    assert result["recovery_action"] == "repair_segments"
    assert result["source_segments"] == []
    assert result["repair_segments"] == [
        {
            "segment_id": "S001",
            "text": "First clause.",
            "output_name": "audio/missing/segment-001.wav",
        },
        {
            "segment_id": "S002",
            "text": "Second clause.",
            "output_name": "audio/missing/segment-002.wav",
        },
    ]


@pytest.mark.asyncio
async def test_inspect_narration_recovery_prefers_matching_base_receipts_for_repeated_text(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio").mkdir()
    (tmp_path / "technical" / "script.txt").write_text(
        "Repeat clause. Repeat clause.", encoding="utf-8"
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [
                {"segment_id": "S001", "block_id": "B01", "text": "Repeat clause."},
                {"segment_id": "S002", "block_id": "B01", "text": "Repeat clause."},
            ]
        ),
        encoding="utf-8",
    )
    for name in ("segment-001.wav", "segment-002.mp3"):
        (tmp_path / "audio" / name).write_bytes(b"RIFF")

    async def provenance(*, audio_rel_path, **_kwargs):
        return "Repeat clause.", audio_rel_path

    async def workspace_base(**_kwargs):
        return ""

    async def readable_probe(_ffprobe, _path):
        return {"duration_seconds": 1.0}

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", provenance)
    monkeypatch.setattr(media_tools, "_probe_media", readable_probe)

    result = json.loads(
        await media_tools._inspect_narration_recovery_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
        )
    )

    assert result["status"] == "completed"
    assert result["recovery_action"] == "continue"
    assert result["source_segments"] == [
        {"segment_id": "S001", "source_path": "audio/segment-001.wav"},
        {"segment_id": "S002", "source_path": "audio/segment-002.mp3"},
    ]


@pytest.mark.asyncio
async def test_inspect_narration_recovery_prefers_base_receipt_over_retry(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio").mkdir()
    (tmp_path / "technical" / "script.txt").write_text("Exact clause.", encoding="utf-8")
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [{"segment_id": "S001", "block_id": "B01", "text": "Exact clause."}]
        ),
        encoding="utf-8",
    )
    for name in ("segment-001.wav", "segment-001-retry.wav"):
        (tmp_path / "audio" / name).write_bytes(b"RIFF")

    async def provenance(*, audio_rel_path, **_kwargs):
        return "Exact clause.", audio_rel_path

    async def workspace_base(**_kwargs):
        return ""

    async def readable_probe(_ffprobe, _path):
        return {"duration_seconds": 1.0}

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", provenance)
    monkeypatch.setattr(media_tools, "_probe_media", readable_probe)

    result = json.loads(
        await media_tools._inspect_narration_recovery_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
        )
    )

    assert result["status"] == "completed"
    assert result["recovery_action"] == "continue"
    assert result["source_segments"] == [
        {"segment_id": "S001", "source_path": "audio/segment-001.wav"}
    ]


@pytest.mark.asyncio
async def test_narration_recovery_prefers_unique_collision_retry_for_expected_segment(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio").mkdir()
    (tmp_path / "technical" / "script.txt").write_text(
        "First clause. Second clause.", encoding="utf-8"
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [
                {"segment_id": "S001", "block_id": "B01", "text": "First clause."},
                {"segment_id": "S002", "block_id": "B01", "text": "Second clause."},
            ]
        ),
        encoding="utf-8",
    )
    for name in (
        "segment-001.wav",
        "segment-001-2.wav",
        "segment-002.wav",
        "segment-003.wav",
    ):
        (tmp_path / "audio" / name).write_bytes(b"RIFF")

    prompts = {
        "audio/segment-001.wav": "Stale split clause.",
        "audio/segment-001-2.wav": "First clause.",
        "audio/segment-002.wav": "First clause.",
        "audio/segment-003.wav": "Second clause.",
    }
    normalized_calls = []

    async def provenance(*, audio_rel_path, **_kwargs):
        return prompts[audio_rel_path], audio_rel_path

    async def matches_prompt(*, audio_rel_path, transcript, **_kwargs):
        return prompts[audio_rel_path] == transcript

    async def workspace_base(**_kwargs):
        return ""

    async def same_profile(**_kwargs):
        return {"voice": "Puck"}

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 1.0}

    async def fake_normalize(**kwargs):
        normalized_calls.append(kwargs)
        return json.dumps(
            {
                "status": "completed",
                "fs_path": f"audio/normalized/{Path(kwargs['input_path']).name}",
            }
        )

    async def fake_build(**_kwargs):
        return json.dumps({"status": "completed", "minimum_narration_fill_ratio": 0.8})

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", provenance)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", matches_prompt)
    monkeypatch.setattr(media_tools, "_audio_narrator_profile", same_profile)
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_normalize_audio_loudness_handler", fake_normalize)
    monkeypatch.setattr(media_tools, "_build_narration_timeline_handler", fake_build)

    inspection = json.loads(
        await media_tools._inspect_narration_recovery_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
        )
    )

    assert inspection["status"] == "completed"
    assert inspection["source_segments"] == [
        {"segment_id": "S001", "source_path": "audio/segment-001-2.wav"},
        {"segment_id": "S002", "source_path": "audio/segment-003.wav"},
    ]

    prepared = json.loads(
        await media_tools._prepare_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
            normalized_output_directory="audio/normalized",
            block_durations_seconds=[15],
            timeline_name="technical/timeline.json",
        )
    )

    assert prepared["status"] == "completed"
    assert [call["input_path"] for call in normalized_calls] == [
        "audio/segment-001-2.wav",
        "audio/segment-003.wav",
    ]


@pytest.mark.asyncio
async def test_inspect_narration_recovery_repairs_unreadable_source_receipt(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio").mkdir()
    (tmp_path / "technical" / "script.txt").write_text("Exact clause.", encoding="utf-8")
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [{"segment_id": "S001", "block_id": "B01", "text": "Exact clause."}]
        ),
        encoding="utf-8",
    )
    (tmp_path / "audio" / "segment-001.wav").write_bytes(b"RIFF")

    async def provenance(*, audio_rel_path, **_kwargs):
        return "Exact clause.", audio_rel_path

    async def unreadable_probe(_ffprobe, _path):
        raise ValueError("invalid media")

    async def workspace_base(**_kwargs):
        return ""

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", provenance)
    monkeypatch.setattr(media_tools, "_probe_media", unreadable_probe)

    result = json.loads(
        await media_tools._inspect_narration_recovery_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
        )
    )

    assert result["status"] == "repair_required"
    assert result["recovery_action"] == "repair_segments"
    assert result["source_segments"] == []
    assert result["repair_segments"] == [
        {
            "segment_id": "S001",
            "text": "Exact clause.",
            "output_name": "audio/segment-001.wav",
        }
    ]
    assert result["inventory"]["warnings"] == [
        {
            "code": "narration_source_media_unreadable",
            "source_path": "audio/segment-001.wav",
        }
    ]


@pytest.mark.asyncio
async def test_inspect_narration_recovery_rejects_ambiguous_receipts(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio").mkdir()
    (tmp_path / "technical" / "script.txt").write_text(
        "First clause.", encoding="utf-8"
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [{"segment_id": "S001", "block_id": "B01", "text": "First clause."}]
        ),
        encoding="utf-8",
    )
    for name in ("receipt-a.wav", "receipt-b.wav"):
        (tmp_path / "audio" / name).write_bytes(b"RIFF")

    async def provenance(*, audio_rel_path, **_kwargs):
        return "First clause.", audio_rel_path

    async def workspace_base(**_kwargs):
        return ""

    async def readable_probe(_ffprobe, _path):
        return {"duration_seconds": 1.0}

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", provenance)
    monkeypatch.setattr(media_tools, "_probe_media", readable_probe)

    result = json.loads(
        await media_tools._inspect_narration_recovery_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
        )
    )

    assert result["status"] == "error"
    assert result["code"] == "narration_source_receipt_ambiguous"


@pytest.mark.asyncio
async def test_inspect_narration_recovery_lists_only_missing_segment(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio").mkdir()
    (tmp_path / "technical" / "script.txt").write_text(
        "First clause. Second clause.", encoding="utf-8"
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [
                {"segment_id": "S001", "block_id": "B01", "text": "First clause."},
                {"segment_id": "S002", "block_id": "B01", "text": "Second clause."},
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "audio" / "segment-001.wav").write_bytes(b"RIFF")

    async def provenance(*, audio_rel_path, **_kwargs):
        return "First clause.", audio_rel_path

    async def workspace_base(**_kwargs):
        return ""

    async def readable_probe(_ffprobe, _path):
        return {"duration_seconds": 1.0}

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", provenance)
    monkeypatch.setattr(media_tools, "_probe_media", readable_probe)

    result = json.loads(
        await media_tools._inspect_narration_recovery_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
        )
    )

    assert result["status"] == "repair_required"
    assert result["recovery_action"] == "repair_segments"
    assert result["reused_segment_ids"] == ["S001"]
    assert result["repair_segments"] == [
        {
            "segment_id": "S002",
            "text": "Second clause.",
            "output_name": "audio/segment-002.wav",
        }
    ]


@pytest.mark.asyncio
async def test_inspect_narration_recovery_rebuilds_script_when_block_mapping_is_missing(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "technical" / "script.txt").write_text(
        "First clause.", encoding="utf-8"
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps([{"segment_id": "S001", "text": "First clause."}]),
        encoding="utf-8",
    )

    async def workspace_base(**_kwargs):
        return ""

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)

    result = json.loads(
        await media_tools._inspect_narration_recovery_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
        )
    )

    assert result["status"] == "repair_required"
    assert result["recovery_action"] == "rebuild_script"
    assert result["code"] == "narration_segment_manifest_invalid"


@pytest.mark.asyncio
async def test_inspect_narration_recovery_rebuilds_script_when_manifest_is_not_an_array(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "technical" / "script.txt").write_text(
        "First clause.", encoding="utf-8"
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps({"segment_id": "S001", "text": "First clause."}),
        encoding="utf-8",
    )

    async def workspace_base(**_kwargs):
        return ""

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)

    result = json.loads(
        await media_tools._inspect_narration_recovery_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
        )
    )

    assert result["status"] == "repair_required"
    assert result["recovery_action"] == "rebuild_script"
    assert result["code"] == "narration_segment_manifest_invalid"


@pytest.mark.asyncio
async def test_prepare_narration_timeline_rebinds_receipts_by_prompt(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio" / "puck").mkdir(parents=True)
    (tmp_path / "technical" / "script.txt").write_text(
        "First clause. Second clause.", encoding="utf-8"
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [
                {"segment_id": "S001", "block_id": "B01", "text": "First clause."},
                {"segment_id": "S002", "block_id": "B01", "text": "Second clause."},
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "audio" / "puck" / "segment-001.wav").write_bytes(b"RIFF")
    (tmp_path / "audio" / "puck" / "segment-002.wav").write_bytes(b"RIFF")
    prompts = {
        "audio/puck/segment-001.wav": "Second clause.",
        "audio/puck/segment-002.wav": "First clause.",
    }
    normalized_calls = []

    async def workspace_base(**_kwargs):
        return ""

    async def matches_prompt(*, audio_rel_path, transcript, **_kwargs):
        return prompts[audio_rel_path] == transcript

    async def same_profile(**_kwargs):
        return {"voice": "Puck"}

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 6.0}

    async def fake_normalize(**kwargs):
        normalized_calls.append(kwargs)
        return json.dumps(
            {
                "status": "completed",
                "fs_path": f"audio/normalized/segment-{len(normalized_calls):03d}.wav",
            }
        )

    async def fake_build(**_kwargs):
        return json.dumps({"status": "completed", "minimum_narration_fill_ratio": 0.8})

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", matches_prompt)
    monkeypatch.setattr(media_tools, "_audio_narrator_profile", same_profile)
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_normalize_audio_loudness_handler", fake_normalize)
    monkeypatch.setattr(media_tools, "_build_narration_timeline_handler", fake_build)

    result = json.loads(
        await media_tools._prepare_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
            normalized_output_directory="audio/normalized",
            block_durations_seconds=[15],
            timeline_name="technical/timeline.json",
        )
    )

    assert result["status"] == "completed"
    assert result["rebound_source_segments"] == ["S001", "S002"]
    assert [call["input_path"] for call in normalized_calls] == [
        "audio/puck/segment-002.wav",
        "audio/puck/segment-001.wav",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("force_normalize_segment_ids", "expected_normalized_inputs"),
    [
        (None, ["audio/puck/segment-002.wav"]),
        (
            ["S001"],
            ["audio/puck/segment-001.wav", "audio/puck/segment-002.wav"],
        ),
    ],
)
async def test_prepare_narration_timeline_reuses_normalized_segments_unless_forced(
    monkeypatch,
    tmp_path,
    force_normalize_segment_ids,
    expected_normalized_inputs,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio" / "puck").mkdir(parents=True)
    (tmp_path / "runs" / "run-1" / "audio" / "normalized" / "puck").mkdir(
        parents=True
    )
    (tmp_path / "technical" / "script.txt").write_text(
        "First clause. Second clause.", encoding="utf-8"
    )
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [
                {"segment_id": "S001", "block_id": "B01", "text": "First clause."},
                {"segment_id": "S002", "block_id": "B01", "text": "Second clause."},
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "audio" / "puck" / "segment-001.wav").write_bytes(b"RIFF")
    (tmp_path / "audio" / "puck" / "segment-002.wav").write_bytes(b"RIFF")
    (
        tmp_path / "runs" / "run-1" / "audio" / "normalized" / "puck" / "segment-001.wav"
    ).write_bytes(b"RIFF-normalized")
    normalized_calls = []

    async def workspace_base(**_kwargs):
        return ""

    async def matches_prompt(*, audio_rel_path, transcript, **_kwargs):
        return {
            "audio/puck/segment-001.wav": "First clause.",
            "audio/puck/segment-002.wav": "Second clause.",
        }[audio_rel_path] == transcript

    async def same_profile(**_kwargs):
        return {"voice": "Puck"}

    async def fake_normalization_provenance(*, audio_rel_path, **_kwargs):
        if audio_rel_path == "runs/run-1/audio/normalized/puck/segment-001.wav":
            return {
                "operation": "normalize_audio_loudness",
                "input_path": "audio/puck/segment-001.wav",
                "target_duration_seconds": 6.3,
                "tempo_factor": 6 / 6.3,
                "narration_profile": {"voice": "Puck"},
            }
        return None

    async def fake_probe(_ffprobe, path):
        return {
            "duration_seconds": 6.3
            if "normalized" in Path(path).parts
            else 6.0
        }

    async def fake_normalize(**kwargs):
        normalized_calls.append(kwargs)
        segment_name = Path(kwargs["input_path"]).name
        return json.dumps(
            {
                "status": "completed",
                "fs_path": f"runs/run-1/audio/normalized/puck/{segment_name}",
            }
        )

    async def fake_build(**kwargs):
        assert [segment["audio_path"] for segment in kwargs["segments"]] == [
            "runs/run-1/audio/normalized/puck/segment-001.wav",
            "runs/run-1/audio/normalized/puck/segment-002.wav",
        ]
        return json.dumps({"status": "completed", "quality_warnings": []})

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", matches_prompt)
    monkeypatch.setattr(media_tools, "_audio_narrator_profile", same_profile)
    monkeypatch.setattr(
        media_tools, "_audio_normalization_provenance", fake_normalization_provenance
    )
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_normalize_audio_loudness_handler", fake_normalize)
    monkeypatch.setattr(media_tools, "_build_narration_timeline_handler", fake_build)

    result = json.loads(
        await media_tools._prepare_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
            normalized_output_directory="runs/run-1/audio/normalized",
            block_durations_seconds=[15],
            force_normalize_segment_ids=force_normalize_segment_ids,
            timeline_name="technical/timeline.json",
        )
    )

    assert result["status"] == "completed"
    assert [call["input_path"] for call in normalized_calls] == expected_normalized_inputs
    assert normalized_calls[0]["target_duration_seconds"] == pytest.approx(6.3)
    assert result["normalized_audio_paths"] == [
        "runs/run-1/audio/normalized/puck/segment-001.wav",
        "runs/run-1/audio/normalized/puck/segment-002.wav",
    ]


@pytest.mark.asyncio
async def test_prepare_narration_timeline_keeps_out_of_range_block_as_warning(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio" / "puck").mkdir(parents=True)
    (tmp_path / "technical" / "script.txt").write_text("Long clause.", encoding="utf-8")
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [{"segment_id": "S001", "block_id": "B01", "text": "Long clause."}]
        ),
        encoding="utf-8",
    )
    (tmp_path / "audio" / "puck" / "segment-001.wav").write_bytes(b"RIFF")
    normalized_calls = []

    async def workspace_base(**_kwargs):
        return ""

    async def matching_provenance(**_kwargs):
        return True

    async def same_profile(**_kwargs):
        return {"voice": "Puck"}

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 20.0}

    async def fake_normalize(**kwargs):
        normalized_calls.append(kwargs)
        return json.dumps({"status": "completed", "fs_path": "audio/normalized/segment-001.wav"})

    async def fake_build(**kwargs):
        return json.dumps(
            {
                "status": "completed",
                "quality_warnings": kwargs["initial_quality_warnings"],
            }
        )

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", matching_provenance)
    monkeypatch.setattr(media_tools, "_audio_narrator_profile", same_profile)
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_normalize_audio_loudness_handler", fake_normalize)
    monkeypatch.setattr(media_tools, "_build_narration_timeline_handler", fake_build)

    result = json.loads(
        await media_tools._prepare_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
            normalized_output_directory="audio/normalized",
            block_durations_seconds=[5],
            timeline_name="technical/timeline.json",
        )
    )

    assert result["status"] == "completed"
    warning = result["quality_warnings"][0]
    assert warning["code"] == "narration_block_tempo_out_of_range"
    assert warning["block_id"] == "B01"
    assert normalized_calls[0]["target_duration_seconds"] == pytest.approx(20 / 1.5)


@pytest.mark.asyncio
async def test_prepare_narration_timeline_persists_out_of_range_warning_in_artifacts(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "technical").mkdir()
    (tmp_path / "audio" / "puck").mkdir(parents=True)
    (tmp_path / "technical" / "script.txt").write_text("Long clause.", encoding="utf-8")
    (tmp_path / "technical" / "segments.json").write_text(
        json.dumps(
            [{"segment_id": "S001", "block_id": "B01", "text": "Long clause."}]
        ),
        encoding="utf-8",
    )
    (tmp_path / "audio" / "puck" / "segment-001.wav").write_bytes(b"RIFF")
    normalized_durations: dict[str, float] = {}

    async def workspace_base(**_kwargs):
        return ""

    async def matching_provenance(**_kwargs):
        return True

    async def prompt_provenance(*, audio_rel_path, **_kwargs):
        return "Long clause.", audio_rel_path

    async def same_profile(**_kwargs):
        return {"voice": "Puck"}

    async def normalization_provenance(*, audio_rel_path, **_kwargs):
        return {
            "operation": "normalize_audio_loudness",
            "target_duration_seconds": normalized_durations[audio_rel_path],
            "tempo_factor": 1.5,
            "narration_profile": {"voice": "Puck"},
        }

    async def fake_probe(_ffprobe, path):
        rel_path = Path(path).relative_to(tmp_path).as_posix()
        duration = normalized_durations.get(rel_path, 20.0)
        return {"duration_seconds": duration}

    async def fake_normalize(**kwargs):
        rel_path = kwargs["output_name"]
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"RIFF-normalized")
        normalized_durations[rel_path] = kwargs["target_duration_seconds"]
        return json.dumps({"status": "completed", "fs_path": rel_path})

    async def fake_run(_args, *, timeout_seconds):
        assert timeout_seconds >= 120
        return "", ""

    async def fake_target(*, output_name, **_kwargs):
        target = tmp_path / output_name
        return SimpleNamespace(
            abs_dir=str(target.parent),
            abs_path=str(target),
            rel_path=output_name,
            filename=target.name,
        )

    def fake_write(_entity_id, rel_path, data, **_kwargs):
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return str(target)

    async def fake_register(**_kwargs):
        return "doc-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(
        "packages.core.services.entity_fs.write_entity_file_atomic", fake_write
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", matching_provenance)
    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", prompt_provenance)
    monkeypatch.setattr(media_tools, "_audio_narrator_profile", same_profile)
    monkeypatch.setattr(media_tools, "_audio_normalization_provenance", normalization_provenance)
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_normalize_audio_loudness_handler", fake_normalize)
    monkeypatch.setattr(media_tools, "_run_process", fake_run)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(
        await media_tools._prepare_narration_timeline_handler(
            entity_id="entity-1",
            transcript_path="technical/script.txt",
            segment_manifest_path="technical/segments.json",
            source_audio_directory="audio",
            normalized_output_directory="audio/normalized",
            block_durations_seconds=[5],
            occupancy_ratio=0.81,
            manifest_name="technical/manifest.json",
            timeline_name="technical/timeline.json",
            cues_name="technical/cues.json",
        )
    )

    manifest = json.loads(
        (tmp_path / result["manifest"]["fs_path"]).read_text(encoding="utf-8")
    )
    timeline = json.loads(
        (tmp_path / result["timeline"]["fs_path"]).read_text(encoding="utf-8")
    )
    expected_warning = {
        "code": "narration_block_tempo_out_of_range",
        "block_id": "B01",
        "requested_tempo_factor": 4.938272,
        "applied_tempo_factor": 1.5,
        "block_occupancy_ratio": 2.666667,
        "minimum_fill_ratio": 0.72,
        "maximum_fill_ratio": 0.9,
        "minimum_tempo_factor": 0.75,
        "maximum_tempo_factor": 1.5,
    }
    for payload in (result, manifest, timeline):
        warnings = [
            warning
            for warning in payload["quality_warnings"]
            if warning["code"] == "narration_block_tempo_out_of_range"
        ]
        assert warnings == [expected_warning]


@pytest.mark.asyncio
async def test_align_subtitles_renders_measured_tts_segment_cues_without_stt(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "subtitle-cues.json").write_text(
        json.dumps(
            {
                "cues": [
                    {
                        "type": "narration",
                        "text": "First line.",
                        "start": 0.22,
                        "end": 2.38,
                        "measured": True,
                        "timing_source": "measured_tts_segment_audio",
                    },
                    {
                        "type": "narration",
                        "text": "Second line.",
                        "start": 2.52,
                        "end": 3.68,
                        "measured": True,
                        "timing_source": "measured_tts_segment_audio",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "narration-script.txt").write_text(
        "First line. Second line.", encoding="utf-8"
    )
    output_path = tmp_path / "subtitles.ass"

    async def unexpected_stt(**_kwargs):
        raise AssertionError("measured TTS segment cues must not call STT")

    async def fake_target(**_kwargs):
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(output_path),
            rel_path="subtitles.ass",
            filename="subtitles.ass",
        )

    def fake_write(_entity_id, _rel_path, data, **_kwargs):
        output_path.write_bytes(data)
        return str(output_path)

    async def fake_register(**_kwargs):
        return "doc-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(
        "packages.core.services.entity_fs.write_entity_file_atomic",
        fake_write,
    )
    monkeypatch.setattr(media_tools, "_transcribe_narration_audio", unexpected_stt)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            cues_path="subtitle-cues.json",
            transcript_path="narration-script.txt",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["status"] == "completed"
    assert result["transcript_matches"] is True
    assert result["alignment_metrics"]["measured_timestamps"] is True
    assert result["alignment_metrics"]["transcription_model"] == "tts_segment_provenance"
    assert result["alignment_metrics"]["timing_sources"] == [
        "measured_tts_segment_audio"
    ]


def test_semantic_alignment_uses_measured_english_segment_boundaries():
    sentences = media_tools._canonical_sentences(
        "Open the Workspace. Start the approved workflow!"
    )
    segments = [
        {"start": 0.2, "end": 2.7, "text": "Open the workspace"},
        {"start": 2.9, "end": 5.8, "text": "Start the approved workflow."},
    ]

    aligned, metrics = media_tools._align_sentences_to_segments(sentences, segments)

    assert sentences == ["Open the Workspace.", "Start the approved workflow!"]
    assert aligned[0].start == pytest.approx(0.2)
    assert aligned[-1].end == pytest.approx(5.8)
    assert [cue.text for cue in aligned] == sentences
    assert all(cue.estimated is False for cue in aligned)
    assert metrics["similarity"] >= 0.90
    assert metrics["coverage"] == 1.0
    assert metrics["missing_sentence_indexes"] == []


def test_semantic_alignment_segments_cjk_without_spaces_and_normalizes_punctuation():
    sentences = media_tools._canonical_sentences(
        "打开工作区。然后启动工作流！\n检查生成结果？"
    )
    segments = [
        {"start": 0.2, "end": 1.8, "text": "打开工作区"},
        {"start": 1.9, "end": 3.8, "text": "然后启动工作流!"},
        {"start": 4.0, "end": 5.8, "text": "检查生成结果?"},
    ]

    aligned, metrics = media_tools._align_sentences_to_segments(sentences, segments)

    assert sentences == ["打开工作区。", "然后启动工作流！", "检查生成结果？"]
    assert [cue.text for cue in aligned] == sentences
    assert aligned[0].start == pytest.approx(0.2)
    assert aligned[-1].end == pytest.approx(5.8)
    assert metrics["similarity"] == pytest.approx(1.0)
    assert metrics["coverage"] == 1.0


def test_semantic_alignment_rejects_low_similarity_segments():
    aligned, metrics = media_tools._align_sentences_to_segments(
        ["Open the Workspace."],
        [{"start": 0.2, "end": 1.8, "text": "Delete the account"}],
    )

    assert aligned == []
    assert metrics["similarity"] < 0.90
    assert metrics["coverage"] == 0.0
    assert metrics["missing_sentence_indexes"] == [1]


def _homophone_narration():
    # Real Whisper output for a TTS take: 记纪要 heard as 寄寄药 in the middle sentence.
    sentences = media_tools._canonical_sentences(
        "把任务放进日程，电脑离线也不耽误。开会时它在旁边记纪要；在飞书群里也能随时接住新任务。扣子，和 AI 一起，把工作往前推进。"
    )
    segments = [
        {"start": 0.0, "end": 4.0, "text": "把任务放进日程,电脑离线也不耽误。"},
        {"start": 4.0, "end": 11.0, "text": "开会时,它在旁边寄寄药, 在飞书群里也能随时接住新任务。"},
        {"start": 11.0, "end": 15.0, "text": "扣子和AI一起, 把工作往前推进。"},
    ]
    return sentences, segments


def test_semantic_alignment_splits_later_segments_after_a_misheard_number():
    # Real Whisper output: 三十八 heard as 38 left the splitter's sentence cursor behind,
    # so the next two-sentence segment was never split and both its sentences were lost.
    sentences = ["从三十八份资料出发，演示把趋势、争议点和来源整理成综述。", "对你来说，重点不只是得到回答。", "还可以围绕具体任务，查看整理后的成果。"]
    segments = [
        {"start": 23.0, "end": 29.0, "text": "从38份资料出发,演示把趋势、争议点和来源整理成综述。"},
        {"start": 29.0, "end": 37.0, "text": "对你来说,重点不只是得到回答,还可以围绕具体任务,查看整理后的成果。"},
    ]
    words = [
        {"start": 29.0 + index * 0.25, "end": 29.2 + index * 0.25, "text": char}
        for index, char in enumerate("对你来说重点不只是得到回答还可以围绕具体任务查看整理后的成果")
    ]

    aligned, metrics = media_tools._align_sentences_to_segments(sentences, segments, words=words, prompt_verified=True)

    assert metrics["coverage"] == 1.0
    assert [cue.timing_source for cue in aligned[1:]] == ["measured_stt_words", "measured_stt_words"]
    assert aligned[1].end <= aligned[2].start


def test_semantic_alignment_splits_later_segments_after_a_sentence_split_at_its_commas():
    # Real Whisper output at a normal explainer pace: one long sentence came back as three
    # comma fragments, which left the splitter's cursor behind, and the closing two-sentence
    # segment was never split.
    sentences = [
        "Inside, a ready-made AI team is waiting, from a campaign producer to rights and marketing specialists.",
        "The Campaign app keeps it together.",
        "Your team does the work.",
        "You make the calls.",
    ]
    segments = [
        {"start": 17.8, "end": 21.24, "text": "Inside, a ready-made AI team is waiting,"},
        {"start": 21.24, "end": 24.16, "text": "from a campaign producer,"},
        {"start": 24.16, "end": 28.28, "text": "to rights and marketing specialists."},
        {"start": 28.6, "end": 30.68, "text": "The campaign app keeps it together."},
        {"start": 62.68, "end": 66.04, "text": "Your team does the work, you make the calls."},
    ]
    timed = [("Your", 62.82), ("team", 63.02), ("does", 63.34), ("the", 63.58), ("work", 63.8),
             ("you", 64.54), ("make", 64.72), ("the", 64.9), ("calls", 65.2)]
    words = [{"text": text, "start": start, "end": start + 0.2} for text, start in timed]

    aligned, metrics = media_tools._align_sentences_to_segments(sentences, segments, words=words, prompt_verified=True)

    assert metrics["coverage"] == 1.0
    assert [cue.timing_source for cue in aligned[2:]] == ["measured_stt_words", "measured_stt_words"]
    assert aligned[2].end <= aligned[3].start == pytest.approx(64.54)


def test_semantic_alignment_splits_with_word_timings_from_a_drifting_second_call():
    # Real case: the word-level STT call ran about a second behind the segment call, so the
    # segment's window held the previous sentence's tail and lost its own last words.
    sentences = ["从三十八份资料出发。", "对你来说，重点不只是得到回答。", "还可以查看成果。"]
    segments = [
        {"start": 20.0, "end": 26.0, "text": "从38份资料出发。"},
        {"start": 26.0, "end": 33.0, "text": "对你来说,重点不只是得到回答,还可以查看成果。"},
    ]
    chars = "整理成综述资料出发对你来说重点不只是得到回答还可以查看成果"
    words = [{"start": 24.6 + index * 0.33, "end": 24.8 + index * 0.33, "text": char} for index, char in enumerate(chars)]

    aligned, metrics = media_tools._align_sentences_to_segments(sentences, segments, words=words, prompt_verified=True)

    assert metrics["coverage"] == 1.0
    assert aligned[1].start == pytest.approx(24.6 + 9 * 0.33)
    assert aligned[2].end == pytest.approx(24.8 + (len(chars) - 1) * 0.33)


def test_semantic_alignment_never_overlaps_segment_and_word_timings():
    # A segment ended at 28.0 s while the next sentence's first word started at 27.9 s.
    sentences = ["从三十八份资料出发。", "对你来说，重点不只是得到回答。", "还可以查看成果。"]
    segments = [
        {"start": 21.0, "end": 28.0, "text": "从三十八份资料出发。"},
        {"start": 28.0, "end": 35.0, "text": "对你来说,重点不只是得到回答,还可以查看成果。"},
    ]
    words = [
        {"start": 27.9 + index * 0.3, "end": 28.1 + index * 0.3, "text": char}
        for index, char in enumerate("对你来说重点不只是得到回答还可以查看成果")
    ]

    aligned, _metrics = media_tools._align_sentences_to_segments(sentences, segments, words=words, prompt_verified=True)

    assert all(earlier.end <= later.start for earlier, later in zip(aligned, aligned[1:]))
    assert aligned[0].end == pytest.approx(27.9)


def test_semantic_alignment_keeps_later_sentences_after_one_misheard_sentence():
    sentences, segments = _homophone_narration()

    aligned, metrics = media_tools._align_sentences_to_segments(sentences, segments)

    # The misheard sentence stays missing, but it no longer swallows the sentence after it.
    assert metrics["aligned_sentence_indexes"] == [1, 3]
    assert metrics["missing_sentence_indexes"] == [2]
    assert aligned[-1].start == pytest.approx(11.0)


def test_semantic_alignment_accepts_homophones_when_the_audio_prompt_is_the_transcript():
    sentences, segments = _homophone_narration()

    aligned, metrics = media_tools._align_sentences_to_segments(sentences, segments, prompt_verified=True)

    assert metrics["aligned_sentence_indexes"] == [1, 2, 3]
    assert metrics["coverage"] == 1.0
    assert 0.90 <= metrics["similarity"] < 1.0
    assert [(cue.start, cue.end) for cue in aligned] == [(0.0, 4.0), (4.0, 11.0), (11.0, 15.0)]
    # Verified provenance does not rescue narration that says something else.
    _aligned, unrelated = media_tools._align_sentences_to_segments(
        ["Open the Workspace."], [{"start": 0.2, "end": 1.8, "text": "Delete the account"}], prompt_verified=True,
    )
    assert unrelated["aligned_sentence_indexes"] == []


def _brand_name_narration():
    # Real Whisper output for a TTS take: the brand 扣子 heard as QOZ in the closing line.
    sentences = media_tools._canonical_sentences(
        "云手机对应 App 与移动端流程。想一想你手头的工作适合从哪里开始。打开扣子网页版，把工作交给扣子。"
    )
    segments = [
        {"start": 56.5, "end": 60.0, "text": "云手机对应App与移动端流程。"},
        {"start": 61.5, "end": 65.0, "text": "想一想你手头的工作适合从哪里开始。"},
        {"start": 65.0, "end": 66.5, "text": "打开QOZ网页板,"},
        {"start": 66.5, "end": 68.5, "text": "把工作交给QOZ。"},
    ]
    return sentences, segments


def test_semantic_alignment_gives_a_misheard_closing_line_the_audio_left_after_its_neighbours():
    sentences, segments = _brand_name_narration()

    _cues, unverified = media_tools._align_sentences_to_segments(sentences, segments)
    assert unverified["missing_sentence_indexes"] == [3]

    cues, metrics = media_tools._align_sentences_to_segments(sentences, segments, prompt_verified=True)

    assert metrics["aligned_sentence_indexes"] == [1, 2, 3]
    assert metrics["coverage"] == 1.0
    assert [(cue.index, cue.start, cue.end) for cue in cues] == [(1, 56.5, 60.0), (2, 61.5, 65.0), (3, 65.0, 68.5)]
    assert cues[-1].timing_source == "measured_stt_segments_between_aligned"
    # The misheard line still counts at its raw score.
    assert metrics["similarity"] < 1.0


def test_semantic_alignment_reports_verified_provenance_and_anchors_a_brand_heard_in_english():
    # Real Whisper output: 扣子 heard as "codes" twice in the closing line.
    sentences = media_tools._canonical_sentences("处理工作不只需要思考，也需要能动手的设备。打开扣子网页版，把工作交给扣子。")
    segments = [
        {"start": 40.0, "end": 44.0, "text": "处理工作不只需要思考 也需要能动手的设备"},
        {"start": 44.0, "end": 46.0, "text": "打开 codes 网页板 把工作交给 codes"},
    ]

    _cues, unverified = media_tools._align_sentences_to_segments(sentences, segments)
    cues, verified = media_tools._align_sentences_to_segments(sentences, segments, prompt_verified=True)

    assert unverified["transcript_verified"] is False and unverified["missing_sentence_indexes"] == [2]
    assert verified["transcript_verified"] is True
    assert verified["aligned_sentence_indexes"] == [1, 2]
    assert (cues[-1].start, cues[-1].end) == (44.0, 46.0)


def test_semantic_alignment_leaves_a_gap_with_two_misheard_sentences_unassigned():
    sentences = media_tools._canonical_sentences("第一句话。第二句话很长。第三句话也很长。第四句话。")
    segments = [
        {"start": 0.0, "end": 1.0, "text": "第一句话。"},
        {"start": 1.0, "end": 2.5, "text": "完全不同的内容"},
        {"start": 2.5, "end": 4.0, "text": "另外一些听错的词"},
        {"start": 4.0, "end": 5.0, "text": "第四句话。"},
    ]

    _cues, metrics = media_tools._align_sentences_to_segments(sentences, segments, prompt_verified=True)

    # Which segment belongs to which of two unmatched sentences is unknown, so neither is guessed.
    assert {2, 3} <= set(metrics["missing_sentence_indexes"])


def test_semantic_alignment_reports_coverage_below_95_percent():
    sentences = [f"Canonical sentence {index}." for index in range(1, 21)]
    segments = [
        {
            "start": float(index),
            "end": float(index + 1),
            "text": f"Canonical sentence {index + 1}.",
        }
        for index in range(18)
    ]

    aligned, metrics = media_tools._align_sentences_to_segments(sentences, segments)

    assert len(aligned) == 18
    assert metrics["coverage"] == pytest.approx(0.90)
    assert metrics["coverage"] < 0.95
    assert metrics["missing_sentence_indexes"] == [19, 20]


def test_semantic_alignment_similarity_scores_unmatched_canonical_sentences_as_zero():
    sentences = [
        f"Canonical narration step {index} opens feature number {index}."
        for index in range(1, 21)
    ]
    segments = [
        {
            "start": float(index - 1),
            "end": float(index),
            "text": sentence,
        }
        for index, sentence in enumerate(sentences[:19], start=1)
    ]

    aligned, metrics = media_tools._align_sentences_to_segments(sentences, segments)

    assert len(aligned) == 19
    assert metrics["coverage"] == pytest.approx(0.95)
    assert metrics["similarity"] == pytest.approx(0.95)
    assert metrics["missing_sentence_indexes"] == [20]


def test_semantic_alignment_uses_word_timestamps_for_sentences_inside_one_segment():
    sentences = ["Open the project.", "Choose the final render."]
    cues, metrics = media_tools._align_sentences_to_segments(
        sentences,
        [
            {
                "start": 0.2,
                "end": 5.8,
                "text": "Open the project Choose the final render",
            }
        ],
        words=[
            {"start": 0.3, "end": 0.7, "text": "Open"},
            {"start": 0.8, "end": 1.0, "text": "the"},
            {"start": 1.1, "end": 1.7, "text": "project"},
            {"start": 2.5, "end": 3.1, "text": "Choose"},
            {"start": 3.2, "end": 3.5, "text": "the"},
            {"start": 3.6, "end": 4.1, "text": "final"},
            {"start": 4.2, "end": 5.5, "text": "render"},
        ],
    )

    assert [cue.text for cue in cues] == sentences
    assert (cues[0].start, cues[0].end) == pytest.approx((0.3, 1.7))
    assert (cues[1].start, cues[1].end) == pytest.approx((2.5, 5.5))
    assert all(cue.measured and not cue.estimated for cue in cues)
    assert {cue.timing_source for cue in cues} == {"measured_stt_words"}
    assert metrics["similarity"] == pytest.approx(1.0)
    assert metrics["coverage"] == pytest.approx(1.0)
    assert metrics["timing_sources"] == ["measured_stt_words"]


def test_semantic_alignment_uses_cjk_word_timestamps_inside_one_segment():
    sentences = ["打开项目。", "选择最终视频！"]
    cues, metrics = media_tools._align_sentences_to_segments(
        sentences,
        [{"start": 1.0, "end": 4.6, "text": "打开项目选择最终视频"}],
        words=[
            {"start": 1.1, "end": 1.5, "text": "打开"},
            {"start": 1.6, "end": 2.0, "text": "项目"},
            {"start": 2.5, "end": 2.9, "text": "选择"},
            {"start": 3.0, "end": 3.5, "text": "最终"},
            {"start": 3.6, "end": 4.4, "text": "视频"},
        ],
    )

    assert [cue.text for cue in cues] == sentences
    assert (cues[0].start, cues[0].end) == pytest.approx((1.1, 2.0))
    assert (cues[1].start, cues[1].end) == pytest.approx((2.5, 4.4))
    assert {cue.timing_source for cue in cues} == {"measured_stt_words"}
    assert metrics["similarity"] == pytest.approx(1.0)
    assert metrics["coverage"] == pytest.approx(1.0)


def test_semantic_alignment_uses_best_complete_word_timestamp_match():
    sentences = ["Open the account settings now.", "Go."]
    cues, metrics = media_tools._align_sentences_to_segments(
        sentences,
        [
            {
                "start": 0.1,
                "end": 3.5,
                "text": "Open the account settings now Go",
            }
        ],
        words=[
            {"start": 0.1, "end": 0.4, "text": "Open"},
            {"start": 0.5, "end": 0.7, "text": "the"},
            {"start": 0.8, "end": 1.2, "text": "account"},
            {"start": 1.3, "end": 1.8, "text": "settings"},
            {"start": 1.9, "end": 2.2, "text": "now"},
            {"start": 3.0, "end": 3.4, "text": "Go"},
        ],
    )

    assert [cue.text for cue in cues] == sentences
    assert [(cue.start, cue.end) for cue in cues] == pytest.approx(
        [(0.1, 2.2), (3.0, 3.4)]
    )
    assert metrics["similarity"] == pytest.approx(1.0)
    assert metrics["coverage"] == pytest.approx(1.0)
    assert metrics["timing_sources"] == ["measured_stt_words"]


def test_semantic_alignment_rejects_multi_sentence_segment_without_word_timestamps():
    with pytest.raises(
        media_tools.SubtitleWordTimestampsRequiredError,
        match="word-level timestamps",
    ):
        media_tools._align_sentences_to_segments(
            ["Open the project.", "Choose the final render."],
            [
                {
                    "start": 0.2,
                    "end": 5.8,
                    "text": "Open the project Choose the final render",
                }
            ],
        )


def test_semantic_alignment_scene_coverage_uses_declared_scenes_and_clip_boundaries():
    sentences = ["First line.", "Second line."]
    cues, metrics = media_tools._align_sentences_to_segments(
        sentences,
        [
            {"start": 0.2, "end": 2.4, "text": "First line."},
            {"start": 2.7, "end": 5.8, "text": "Second line."},
        ],
    )

    coverage = media_tools._scene_alignment_coverage(
        [
            {
                "scenes": [
                    {"scene_id": "scene-1", "narration_text": "First line."},
                    {"scene_id": "scene-2", "narration_text": "Second line."},
                ],
                "clips": [
                    {
                        "scene_id": "scene-1",
                        "start": 0.0,
                        "end": 2.5,
                    },
                    {
                        "scene_id": "scene-2",
                        "start": 2.5,
                        "end": 6.0,
                    },
                ]
            }
        ],
        sentences,
        cues,
        metrics["aligned_sentence_indexes"],
    )

    assert coverage == {
        "coverage": 1.0,
        "covered_scene_ids": ["scene-1", "scene-2"],
        "missing_scene_ids": [],
        "missing_interval_scene_ids": [],
        "unmapped_scene_ids": [],
    }


def test_scene_coverage_ignores_arbitrary_clip_id_without_scene_declaration():
    sentences = ["Open settings."]
    cues, metrics = media_tools._align_sentences_to_segments(
        sentences,
        [{"start": 0.0, "end": 1.0, "text": "Open settings."}],
    )

    coverage = media_tools._scene_alignment_coverage(
        [
            {
                "clips": [
                    {
                        "id": "not-a-scene",
                        "start": 0.0,
                        "end": 1.0,
                        "narration_text": "Open settings.",
                    }
                ]
            }
        ],
        sentences,
        cues,
        metrics["aligned_sentence_indexes"],
    )

    assert coverage["coverage"] == 1.0
    assert coverage["covered_scene_ids"] == []
    assert coverage["missing_scene_ids"] == []


def test_scene_coverage_supports_explicit_visual_segments_and_reports_missing_alignment():
    sentences = ["Open settings.", "Publish the video."]
    cues, metrics = media_tools._align_sentences_to_segments(
        sentences,
        [{"start": 0.0, "end": 1.0, "text": "Open settings."}],
    )

    coverage = media_tools._scene_alignment_coverage(
        [
            {
                "segments": [
                    {
                        "scene_id": "scene-1",
                        "start": 0.0,
                        "end": 1.0,
                        "narration_text": "Open settings.",
                    },
                    {
                        "scene_id": "scene-2",
                        "start": 1.0,
                        "end": 2.0,
                        "narration_text": "Publish the video.",
                    },
                ]
            }
        ],
        sentences,
        cues,
        metrics["aligned_sentence_indexes"],
    )

    assert coverage["coverage"] == pytest.approx(0.5)
    assert coverage["covered_scene_ids"] == ["scene-1"]
    assert coverage["missing_scene_ids"] == ["scene-2"]


def test_scene_coverage_supports_visual_scene_intervals_with_narration_ranges():
    sentences = ["Open settings.", "Publish the video."]
    cues, metrics = media_tools._align_sentences_to_segments(
        sentences,
        [
            {"start": 0.0, "end": 1.0, "text": "Open settings."},
            {"start": 1.0, "end": 2.0, "text": "Publish the video."},
        ],
    )

    coverage = media_tools._scene_alignment_coverage(
        [
            {
                "visual_scene_intervals": [
                    {
                        "scene_id": "scene-1",
                        "visual_start_seconds": 10.0,
                        "visual_end_seconds": 11.0,
                        "narration_start_seconds": 0.0,
                        "narration_end_seconds": 1.0,
                    },
                    {
                        "scene_id": "scene-2",
                        "visual_start_seconds": 11.0,
                        "visual_end_seconds": 12.0,
                        "narration_start_seconds": 1.0,
                        "narration_end_seconds": 2.0,
                    },
                ]
            }
        ],
        sentences,
        cues,
        metrics["aligned_sentence_indexes"],
    )

    assert coverage == {
        "coverage": 1.0,
        "covered_scene_ids": ["scene-1", "scene-2"],
        "missing_scene_ids": [],
        "missing_interval_scene_ids": [],
        "unmapped_scene_ids": [],
    }


def test_scene_coverage_does_not_treat_generic_cue_id_as_scene_id():
    sentences = ["Open settings."]
    cues, metrics = media_tools._align_sentences_to_segments(
        sentences,
        [{"start": 0.0, "end": 1.0, "text": "Open settings."}],
    )

    coverage = media_tools._scene_alignment_coverage(
        [
            {
                "cues": [
                    {
                        "id": "scene-forged",
                        "start": 0.0,
                        "end": 1.0,
                        "text": "Open settings.",
                    }
                ]
            }
        ],
        sentences,
        cues,
        metrics["aligned_sentence_indexes"],
    )

    assert coverage["covered_scene_ids"] == []
    assert coverage["missing_scene_ids"] == []


@pytest.mark.parametrize(
    "segment",
    [
        {
            "id": "generic-segment",
            "start": 0.0,
            "end": 1.0,
            "narration_text": "Open settings.",
        },
        {
            "scene_id": "scene-without-end",
            "start": 0.0,
            "narration_text": "Open settings.",
        },
    ],
)
def test_scene_coverage_ignores_non_visual_or_incomplete_segment_entries(segment):
    sentences = ["Open settings."]
    cues, metrics = media_tools._align_sentences_to_segments(
        sentences,
        [{"start": 0.0, "end": 1.0, "text": "Open settings."}],
    )

    coverage = media_tools._scene_alignment_coverage(
        [
            {
                "segments": [segment],
                "cues": [
                    {
                        "scene_id": segment.get("scene_id") or segment.get("id"),
                        "start": 0.0,
                        "end": 1.0,
                        "text": "Open settings.",
                        "measured": True,
                    }
                ],
            }
        ],
        sentences,
        cues,
        metrics["aligned_sentence_indexes"],
    )

    assert coverage["covered_scene_ids"] == []
    assert coverage["missing_scene_ids"] == []


def test_scene_coverage_requires_mapped_cue_to_intersect_declared_interval():
    sentences = ["Open settings."]
    cues, metrics = media_tools._align_sentences_to_segments(
        sentences,
        [{"start": 0.0, "end": 1.0, "text": "Open settings."}],
    )

    coverage = media_tools._scene_alignment_coverage(
        [
            {
                "scenes": [
                    {
                        "scene_id": "scene-late",
                        "start": 100.0,
                        "end": 110.0,
                        "narration_text": "Open settings.",
                    }
                ]
            }
        ],
        sentences,
        cues,
        metrics["aligned_sentence_indexes"],
    )

    assert coverage["coverage"] == 0.0
    assert coverage["covered_scene_ids"] == []
    assert coverage["missing_scene_ids"] == ["scene-late"]


def test_scene_coverage_reports_declared_scene_without_stable_interval():
    sentences = ["Open settings."]
    cues, metrics = media_tools._align_sentences_to_segments(
        sentences,
        [{"start": 0.0, "end": 1.0, "text": "Open settings."}],
    )

    coverage = media_tools._scene_alignment_coverage(
        [
            {
                "scenes": [
                    {
                        "scene_id": "scene-no-range",
                        "narration_text": "Open settings.",
                    }
                ]
            }
        ],
        sentences,
        cues,
        metrics["aligned_sentence_indexes"],
    )

    assert coverage["coverage"] == 0.0
    assert coverage["covered_scene_ids"] == []
    assert coverage["missing_scene_ids"] == ["scene-no-range"]
    assert coverage["missing_interval_scene_ids"] == ["scene-no-range"]


def test_subtitle_font_size_and_margin_defaults_follow_canvas_short_edge():
    assert media_tools._subtitle_font_size(1920, 1080) == 52
    assert media_tools._subtitle_margin_v(1920, 1080) == 72
    assert media_tools._subtitle_font_size(1280, 720) == 35
    assert media_tools._subtitle_margin_v(1280, 720) == 48


def test_subtitle_font_size_defaults_preserve_explicit_style_overrides():
    style = media_tools._subtitle_style(
        1920,
        1080,
        {"font_size": 32, "margin_v": 64, "outline": 3, "shadow": 2},
    )

    assert style == {
        "font_size": 32,
        "margin_v": 64,
        "outline": 3,
        "shadow": 2,
        "alignment": 2,
        "max_lines": 2,
    }


def test_subtitle_font_size_default_reaches_ass_renderer_with_two_line_limit():
    cue = media_tools.SubtitleCue(
        index=1,
        start=0.2,
        end=5.8,
        text=(
            "This measured sentence is deliberately long enough to require more than two "
            "wrapped subtitle lines and therefore multiple timed ASS dialogue cues."
        ),
        cue_type="narration",
    )

    ass = media_tools._render_subtitles(
        [cue],
        subtitle_format="ass",
        max_chars_per_line=24,
        style={},
    )

    assert "Style: Default,Arial,52," in ass
    assert ",2,0,2,40,40,72,1" in ass
    dialogue_lines = [line for line in ass.splitlines() if line.startswith("Dialogue:")]
    assert len(dialogue_lines) > 1
    for line in dialogue_lines:
        rendered_text = line.split(",,0,0,0,,", 1)[1]
        assert len(rendered_text.split(r"\N")) <= 2


def test_subtitle_cues_must_match_the_canonical_transcript_verbatim():
    matching = [
        media_tools.SubtitleCue(1, 0.0, 1.0, "Build the script.", "narration"),
        media_tools.SubtitleCue(2, 1.0, 2.0, "Generate the assets.", "narration"),
    ]
    paraphrased = [
        media_tools.SubtitleCue(1, 0.0, 1.0, "Write a script.", "narration"),
        media_tools.SubtitleCue(2, 1.0, 2.0, "Create assets.", "narration"),
    ]

    assert media_tools._subtitle_cues_match_transcript(
        matching,
        "Build the script. Generate the assets.",
    )
    assert not media_tools._subtitle_cues_match_transcript(
        paraphrased,
        "Build the script. Generate the assets.",
    )


def test_subtitle_cues_scale_to_the_real_narration_duration():
    cues = [
        media_tools.SubtitleCue(1, 0.0, 5.0, "First line.", "narration"),
        media_tools.SubtitleCue(2, 5.0, 10.0, "Second line.", "narration"),
    ]

    scaled = media_tools._scale_subtitle_cues_to_duration(cues, 8.0)

    assert [(cue.start, cue.end, cue.text) for cue in scaled] == [
        (0.0, 4.0, "First line."),
        (4.0, 8.0, "Second line."),
    ]


def test_subtitle_cues_split_to_at_most_two_rendered_lines():
    cues = [
        media_tools.SubtitleCue(
            1,
            0.0,
            8.0,
            (
                "Start in Workspace Chat where specialist roles coordinate "
                "exploration planning capture production and quality review."
            ),
            "narration",
        )
    ]

    fitted = media_tools._fit_subtitle_cues_to_line_limit(
        cues,
        max_chars_per_line=24,
        max_lines=2,
    )

    assert len(fitted) > 1
    assert fitted[0].start == 0.0
    assert fitted[-1].end == 8.0
    assert all(
        len(media_tools._wrap_subtitle_text(cue.text, 24).splitlines()) <= 2
        for cue in fitted
    )
    assert media_tools._subtitle_cues_match_transcript(
        fitted,
        "Start in Workspace Chat where specialist roles coordinate "
        "exploration planning capture production and quality review.",
    )


@pytest.mark.asyncio
async def test_align_subtitles_handler_rejects_nonverbatim_cues(monkeypatch, tmp_path):
    cues_path = tmp_path / "cues.json"
    transcript_path = tmp_path / "narration.txt"
    cues_path.write_text(
        json.dumps(
            {
                "cues": [
                    {"type": "narration", "start": 0, "end": 2, "text": "Write a script."}
                ]
            }
        ),
        encoding="utf-8",
    )
    transcript_path.write_text("Build the script.", encoding="utf-8")
    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            cues_path="cues.json",
            transcript_path="narration.txt",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["code"] == "subtitle_transcript_mismatch"


@pytest.mark.asyncio
async def test_measured_transcription_resolves_stt_model_and_byok(monkeypatch, tmp_path):
    audio_path = tmp_path / "narration.wav"
    audio_path.write_bytes(b"RIFF-final-narration")
    captured: dict = {}
    expected = SimpleNamespace(
        text="Measured narration.",
        duration_seconds=5.8,
        model="groq/whisper-large-v3",
        segments=[{"start": 0.2, "end": 5.8, "text": "Measured narration."}],
    )

    async def fake_resolve_model(role, **kwargs):
        assert role == "stt"
        assert kwargs == {"user_id": "user-1", "entity_id": "entity-1", "workspace_id": None}
        return "groq/whisper-large-v3"

    async def fake_resolve_metadata(role, **kwargs):
        assert role == "stt"
        assert kwargs == {"user_id": "user-1", "entity_id": "entity-1", "workspace_id": None}
        return {"llm_api_key": "gsk_user_key"}

    async def fake_transcribe(blob, **kwargs):
        captured["blob"] = blob
        captured.update(kwargs)
        return expected

    monkeypatch.setattr(
        "packages.core.services.model_resolver.resolve_model_for_user",
        fake_resolve_model,
    )
    monkeypatch.setattr(
        "packages.core.services.model_resolver.resolve_llm_metadata_for_user",
        fake_resolve_metadata,
    )
    monkeypatch.setattr(
        "packages.core.services.voice.whisper.transcribe_blob",
        fake_transcribe,
    )

    result = await media_tools._transcribe_narration_audio(
        audio_path=str(audio_path),
        user_id="user-1",
        entity_id="entity-1",
        reference_transcript="Measured narration.",
    )

    assert result is expected
    assert captured == {
        "blob": b"RIFF-final-narration",
        "mime": "audio/wav",
        "filename": "narration.wav",
        "user_api_key": "gsk_user_key",
        "resolved_model": "groq/whisper-large-v3",
        "require_timestamps": True,
        "reference_transcript": "Measured narration.",
    }


@pytest.mark.asyncio
async def test_platform_funded_measured_transcription_checks_credit_and_records_usage(
    monkeypatch,
    tmp_path,
):
    audio_path = tmp_path / "narration.wav"
    audio_path.write_bytes(b"RIFF-platform-narration")
    events: list[tuple[str, object]] = []
    expected = SimpleNamespace(
        text="Measured narration.",
        duration_seconds=30.0,
        model="openai/whisper-1",
        segments=[{"start": 0.2, "end": 29.8, "text": "Measured narration."}],
    )

    async def fake_resolve_model(_role, **_kwargs):
        return "openai/whisper-1"

    async def fake_resolve_metadata(_role, **_kwargs):
        return None

    async def fake_credit(entity_id, *, source, workspace_id=None):
        events.append(("credit", {"entity_id": entity_id, "source": source}))

    async def fake_transcribe(_blob, **_kwargs):
        events.append(("transcribe", None))
        return expected

    async def fake_meter_usage(_db, event, *, scope=None, **_kwargs):
        events.append(("usage", (event, scope)))

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def commit(self):
            events.append(("commit", None))

    monkeypatch.setattr(
        "packages.core.services.model_resolver.resolve_model_for_user",
        fake_resolve_model,
    )
    monkeypatch.setattr(
        "packages.core.services.model_resolver.resolve_llm_metadata_for_user",
        fake_resolve_metadata,
    )
    monkeypatch.setattr(
        "packages.core.ai.runtime.runtime_assert_credit_available",
        fake_credit,
    )
    monkeypatch.setattr(
        "packages.core.services.voice.whisper.transcribe_blob",
        fake_transcribe,
    )
    monkeypatch.setattr("packages.core.services.metering.meter_usage", fake_meter_usage)
    monkeypatch.setattr(
        "packages.core.database.async_session",
        lambda: FakeSession(),
    )

    result = await media_tools._transcribe_narration_audio(
        audio_path=str(audio_path),
        user_id="user-1",
        entity_id="entity-1",
        workspace_id="workspace-1",
        agent_id="agent-1",
        conversation_id="conversation-1",
    )

    assert result is expected
    assert [event[0] for event in events] == ["credit", "transcribe", "usage", "commit"]
    assert events[0][1] == {"entity_id": "entity-1", "source": "audio_transcribe"}
    event, scope = events[2][1]
    assert (event.kind, event.model, event.seconds, event.units) == ("whisper", "openai/whisper-1", 30.0, 30)
    assert (event.source, event.byok) == ("audio_transcribe", False)
    assert (scope.entity_id, scope.workspace_id, scope.user_id, scope.agent_id, scope.conversation_id) == (
        "entity-1", "workspace-1", "user-1", "agent-1", "conversation-1",
    )


@pytest.mark.asyncio
async def test_byok_measured_transcription_preserves_base_url_without_platform_billing(
    monkeypatch,
    tmp_path,
):
    audio_path = tmp_path / "narration.wav"
    audio_path.write_bytes(b"RIFF-byok-narration")
    captured: dict = {}
    expected = SimpleNamespace(
        text="Measured narration.",
        duration_seconds=3.0,
        model="openai/whisper-1",
        segments=[{"start": 0.2, "end": 2.8, "text": "Measured narration."}],
    )

    async def fake_resolve_model(_role, **_kwargs):
        return "openai/whisper-1"

    async def fake_resolve_metadata(_role, **_kwargs):
        return {
            "llm_api_key": "sk-custom-endpoint-key",
            "llm_base_url": "https://stt.example.test/v1",
        }

    async def unexpected_credit(*_args, **_kwargs):
        raise AssertionError("BYOK STT must not check platform credit")

    async def fake_transcribe(blob, **kwargs):
        captured["blob"] = blob
        captured.update(kwargs)
        return expected

    monkeypatch.setattr(
        "packages.core.services.model_resolver.resolve_model_for_user",
        fake_resolve_model,
    )
    monkeypatch.setattr(
        "packages.core.services.model_resolver.resolve_llm_metadata_for_user",
        fake_resolve_metadata,
    )
    monkeypatch.setattr(
        "packages.core.ai.runtime.runtime_assert_credit_available",
        unexpected_credit,
    )
    monkeypatch.setattr(
        "packages.core.services.voice.whisper.transcribe_blob",
        fake_transcribe,
    )
    monkeypatch.setattr(
        "packages.core.database.async_session",
        lambda: (_ for _ in ()).throw(AssertionError("BYOK STT must not record platform usage")),
    )

    result = await media_tools._transcribe_narration_audio(
        audio_path=str(audio_path),
        user_id="user-1",
        entity_id="entity-1",
    )

    assert result is expected
    assert captured["user_api_key"] == "sk-custom-endpoint-key"
    assert captured["user_base_url"] == "https://stt.example.test/v1"


@pytest.mark.asyncio
async def test_measured_transcription_rejects_oversized_file_before_read(monkeypatch, tmp_path):
    from packages.core.services.voice.whisper import (
        WHISPER_MAX_UPLOAD_BYTES,
        WhisperUploadTooLargeError,
    )

    audio_path = tmp_path / "narration.wav"
    with audio_path.open("wb") as handle:
        handle.truncate(WHISPER_MAX_UPLOAD_BYTES + 1)

    async def fake_resolve_model(_role, **_kwargs):
        return "openai/whisper-1"

    async def fake_resolve_metadata(_role, **_kwargs):
        return None

    async def unexpected_credit(*_args, **_kwargs):
        raise AssertionError("oversized narration must fail before credit preflight")

    def unexpected_read(_path):
        raise AssertionError("oversized narration must not be loaded into memory")

    monkeypatch.setattr(
        "packages.core.services.model_resolver.resolve_model_for_user",
        fake_resolve_model,
    )
    monkeypatch.setattr(
        "packages.core.services.model_resolver.resolve_llm_metadata_for_user",
        fake_resolve_metadata,
    )
    monkeypatch.setattr(
        "packages.core.ai.runtime.runtime_assert_credit_available",
        unexpected_credit,
    )
    monkeypatch.setattr(Path, "read_bytes", unexpected_read)

    with pytest.raises(WhisperUploadTooLargeError, match="25 MB"):
        await media_tools._transcribe_narration_audio(
            audio_path=str(audio_path),
            user_id="user-1",
            entity_id="entity-1",
        )


@pytest.mark.asyncio
async def test_align_subtitles_handler_uses_measured_semantic_alignment(monkeypatch, tmp_path):
    cues_path = tmp_path / "cues.json"
    timeline_path = tmp_path / "timeline.json"
    transcript_path = tmp_path / "narration.txt"
    audio_path = tmp_path / "narration.wav"
    output_path = tmp_path / "subtitles.ass"
    cues_path.write_text(
        json.dumps(
            {
                "cues": [
                    {
                        "type": "narration",
                        "start": 0,
                        "end": 5,
                        "text": "First line.",
                        "estimated": True,
                    },
                    {
                        "type": "narration",
                        "start": 5,
                        "end": 10,
                        "text": "Second line.",
                        "estimated": True,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    timeline_path.write_text(
        json.dumps(
            {
                "spec": {"width": 1920, "height": 1080},
                "visual_scene_intervals": [
                    {
                        "scene_id": "scene-1",
                        "visual_start_seconds": 0.0,
                        "visual_end_seconds": 2.5,
                        "narration_start_seconds": 0.0,
                        "narration_end_seconds": 2.5,
                    },
                    {
                        "scene_id": "scene-2",
                        "visual_start_seconds": 2.5,
                        "visual_end_seconds": 6.0,
                        "narration_start_seconds": 2.5,
                        "narration_end_seconds": 6.0,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    transcript_path.write_text("First line. Second line.", encoding="utf-8")
    audio_path.write_bytes(b"RIFF-test-audio")
    captured: dict = {}

    async def fake_probe(_ffprobe, path):
        assert path == str(audio_path)
        return {"duration_seconds": 8.0}

    async def fake_audio_transcript_match(**kwargs):
        assert kwargs["entity_id"] == "entity-1"
        assert kwargs["audio_rel_path"] == "narration.wav"
        assert kwargs["transcript"] == "First line. Second line."
        return True

    async def fake_transcribe_narration(**kwargs):
        assert kwargs == {
            "audio_path": str(audio_path),
            "user_id": "user-1",
            "entity_id": "entity-1",
                "workspace_id": None,
                "agent_id": None,
                "conversation_id": None,
                "reference_transcript": "First line. Second line.",
            }
        return SimpleNamespace(
            text="First line. Second line.",
            duration_seconds=6.0,
            model="groq/whisper-large-v3",
            segments=[
                {
                    "start": 0.2,
                    "end": 5.8,
                    "text": "First line. Second line.",
                },
            ],
            words=[
                {"start": 0.2, "end": 1.2, "text": "First"},
                {"start": 1.3, "end": 2.4, "text": "line."},
                {"start": 2.7, "end": 4.0, "text": "Second"},
                {"start": 4.1, "end": 5.8, "text": "line."},
            ],
        )

    async def fake_target(**_kwargs):
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(output_path),
            rel_path="subtitles.ass",
            filename="subtitles.ass",
        )

    def fake_write(_entity_id, rel_path, data, **_kwargs):
        assert rel_path == "subtitles.ass"
        output_path.write_bytes(data)
        return str(output_path)

    async def fake_register(**kwargs):
        captured["generation"] = kwargs["generation"]
        return "doc-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(
        "packages.core.services.entity_fs.write_entity_file_atomic",
        fake_write,
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(
        media_tools,
        "_audio_prompt_matches_transcript",
        fake_audio_transcript_match,
        raising=False,
    )
    monkeypatch.setattr(
        media_tools,
        "_transcribe_narration_audio",
        fake_transcribe_narration,
        raising=False,
    )
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            user_id="user-1",
            timeline_path="timeline.json",
            cues_path="cues.json",
            transcript_path="narration.txt",
            audio_path="narration.wav",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["status"] == "completed"
    assert result["transcript_matches"] is True
    assert result["audio_transcript_matches"] is True
    assert result["audio_duration_seconds"] == 8.0
    assert result["timing_scaled"] is False
    assert result["alignment_metrics"]["similarity"] >= 0.90
    assert result["alignment_metrics"]["coverage"] == 1.0
    assert result["alignment_metrics"]["measured_timestamps"] is True
    assert result["alignment_metrics"]["transcription_model"] == "groq/whisper-large-v3"
    assert result["alignment_metrics"]["timing_sources"] == ["measured_stt_words"]
    assert result["alignment_metrics"]["sentence_timestamps"] == [
        {
            "sentence_index": 1,
            "start": 0.2,
            "end": 2.4,
            "timing_source": "measured_stt_words",
        },
        {
            "sentence_index": 2,
            "start": 2.7,
            "end": 5.8,
            "timing_source": "measured_stt_words",
        },
    ]
    assert result["alignment_metrics"]["scene_coverage"] == {
        "coverage": 1.0,
        "covered_scene_ids": ["scene-1", "scene-2"],
        "missing_scene_ids": [],
        "missing_interval_scene_ids": [],
        "unmapped_scene_ids": [],
    }
    rendered = output_path.read_text(encoding="utf-8")
    assert "Style: Default,Arial,52," in rendered
    assert ",2,0,2,40,40,72,1" in rendered
    assert "Dialogue: 0,0:00:00.20,0:00:02.40" in rendered
    assert "Dialogue: 0,0:00:02.70,0:00:05.80" in rendered
    assert captured["generation"]["transcript_matches"] is True
    assert captured["generation"]["audio_transcript_matches"] is True
    assert captured["generation"]["audio_duration_seconds"] == 8.0
    assert captured["generation"]["alignment_metrics"] == result["alignment_metrics"]


@pytest.mark.asyncio
async def test_measured_alignment_preserves_natural_cues_within_one_sentence(
    monkeypatch,
    tmp_path,
):
    transcript = (
        "End the day with one finished note, one tiny next action, "
        "and one clear surface."
    )
    cue_texts = [
        "End the day with one finished note,",
        "one tiny next action,",
        "and one clear surface.",
    ]
    (tmp_path / "cues.json").write_text(
        json.dumps(
            {
                "cues": [
                    {
                        "type": "narration",
                        "start": index * 2,
                        "end": (index + 1) * 2,
                        "text": text,
                        "estimated": True,
                    }
                    for index, text in enumerate(cue_texts)
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "narration.txt").write_text(transcript, encoding="utf-8")
    (tmp_path / "narration.wav").write_bytes(b"RIFF-test-audio")
    output_path = tmp_path / "subtitles.ass"

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 6.3}

    async def fake_audio_transcript_match(**_kwargs):
        return True

    async def fake_transcribe_narration(**_kwargs):
        return SimpleNamespace(
            text=transcript,
            duration_seconds=5.8,
            model="groq/whisper-large-v3",
            segments=[{"start": 0.4, "end": 5.8, "text": transcript}],
            words=[
                {"start": 0.4, "end": 0.7, "text": "End"},
                {"start": 0.75, "end": 0.9, "text": "the"},
                {"start": 0.95, "end": 1.2, "text": "day"},
                {"start": 1.25, "end": 1.5, "text": "with"},
                {"start": 1.55, "end": 1.75, "text": "one"},
                {"start": 1.8, "end": 2.2, "text": "finished"},
                {"start": 2.25, "end": 2.6, "text": "note,"},
                {"start": 2.9, "end": 3.1, "text": "one"},
                {"start": 3.15, "end": 3.45, "text": "tiny"},
                {"start": 3.5, "end": 3.8, "text": "next"},
                {"start": 3.85, "end": 4.2, "text": "action,"},
                {"start": 4.5, "end": 4.7, "text": "and"},
                {"start": 4.75, "end": 4.95, "text": "one"},
                {"start": 5.0, "end": 5.35, "text": "clear"},
                {"start": 5.4, "end": 5.8, "text": "surface."},
            ],
        )

    async def fake_target(**_kwargs):
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(output_path),
            rel_path="subtitles.ass",
            filename="subtitles.ass",
        )

    def fake_write(_entity_id, _rel_path, data, **_kwargs):
        output_path.write_bytes(data)
        return str(output_path)

    async def fake_register(**_kwargs):
        return "doc-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(
        "packages.core.services.entity_fs.write_entity_file_atomic",
        fake_write,
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(
        media_tools,
        "_audio_prompt_matches_transcript",
        fake_audio_transcript_match,
    )
    monkeypatch.setattr(
        media_tools,
        "_transcribe_narration_audio",
        fake_transcribe_narration,
    )
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            user_id="user-1",
            cues_path="cues.json",
            transcript_path="narration.txt",
            audio_path="narration.wav",
            output_name="subtitles.ass",
            format="ass",
            max_chars_per_line=32,
            max_lines=2,
        )
    )

    assert result["status"] == "completed"
    assert result["cue_count"] == 3
    assert result["alignment_metrics"]["alignment_unit"] == "subtitle_cue"
    assert result["alignment_metrics"]["timing_sources"] == ["measured_stt_words"]
    rendered = output_path.read_text(encoding="utf-8")
    assert "Dialogue: 0,0:00:00.40,0:00:02.60" in rendered
    assert "Dialogue: 0,0:00:02.90,0:00:04.20" in rendered
    assert "Dialogue: 0,0:00:04.50,0:00:05.80" in rendered
    assert all(text in rendered.replace(r"\N", " ") for text in cue_texts)


@pytest.mark.asyncio
async def test_measured_alignment_requires_timestamp_capable_stt(monkeypatch, tmp_path):
    (tmp_path / "cues.json").write_text(
        json.dumps(
            {"cues": [{"type": "narration", "start": 0, "end": 4, "text": "Exact line."}]}
        ),
        encoding="utf-8",
    )
    (tmp_path / "narration.txt").write_text("Exact line.", encoding="utf-8")
    (tmp_path / "narration.wav").write_bytes(b"RIFF-test-audio")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 4.0}

    async def fake_audio_transcript_match(**_kwargs):
        return True

    async def fake_transcribe_narration(**_kwargs):
        from packages.core.services.voice.whisper import WhisperTimestampError

        raise WhisperTimestampError(
            "Measured subtitle alignment requires a timestamp-capable STT model; "
            "openai/gpt-4o-audio-preview returns no segments."
        )

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", fake_audio_transcript_match)
    monkeypatch.setattr(
        media_tools,
        "_transcribe_narration_audio",
        fake_transcribe_narration,
        raising=False,
    )

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            user_id="user-1",
            cues_path="cues.json",
            transcript_path="narration.txt",
            audio_path="narration.wav",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["status"] == "blocked"
    assert result["code"] == "subtitle_timestamp_capable_stt_required"
    assert "timestamp-capable STT" in result["error"]


@pytest.mark.asyncio
async def test_measured_alignment_blocks_multi_sentence_segment_without_word_timestamps(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "cues.json").write_text(
        json.dumps(
            {
                "cues": [
                    {"type": "narration", "start": 0, "end": 2, "text": "First line."},
                    {"type": "narration", "start": 2, "end": 4, "text": "Second line."},
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "narration.txt").write_text("First line. Second line.", encoding="utf-8")
    (tmp_path / "narration.wav").write_bytes(b"RIFF-test-audio")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 4.0}

    async def fake_audio_transcript_match(**_kwargs):
        return True

    word_requests = []

    async def fake_transcribe_narration(**kwargs):
        word_requests.append(kwargs.get("word_timestamps", False))
        return SimpleNamespace(
            text="First line. Second line.",
            duration_seconds=4.0,
            model="openai/whisper-1",
            segments=[
                {
                    "start": 0.2,
                    "end": 3.8,
                    "text": "First line. Second line.",
                }
            ],
            words=None,
        )

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", fake_audio_transcript_match)
    monkeypatch.setattr(
        media_tools,
        "_transcribe_narration_audio",
        fake_transcribe_narration,
    )

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            user_id="user-1",
            cues_path="cues.json",
            transcript_path="narration.txt",
            audio_path="narration.wav",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["status"] == "blocked"
    assert result["code"] == "subtitle_word_timestamps_required"
    assert result["transcription_model"] == "openai/whisper-1"
    assert "word-level timestamps" in result["error"]
    assert word_requests == [False, True]


@pytest.mark.asyncio
async def test_measured_alignment_asks_for_words_when_a_segment_holds_two_sentences(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "cues.json").write_text(
        json.dumps(
            {
                "cues": [
                    {"type": "narration", "start": 0, "end": 2, "text": "First line."},
                    {"type": "narration", "start": 2, "end": 4, "text": "Second line."},
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "narration.txt").write_text("First line. Second line.", encoding="utf-8")
    (tmp_path / "narration.wav").write_bytes(b"RIFF-test-audio")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 4.0}

    async def fake_audio_transcript_match(**_kwargs):
        return True

    word_requests = []

    async def fake_transcribe_narration(**kwargs):
        # Like the Vercel route: segments by default, words only when asked;
        # whisper-1 can time a word with zero length.
        word_requests.append(kwargs.get("word_timestamps", False))
        words = [
            {"start": 0.2, "end": 0.7, "text": "First"},
            {"start": 1.6, "end": 1.6, "text": "line."},
            {"start": 2.1, "end": 2.8, "text": "Second"},
            {"start": 2.8, "end": 3.8, "text": "line."},
        ]
        return SimpleNamespace(
            text="First line. Second line.",
            duration_seconds=4.0,
            model="openai/whisper-1",
            segments=words if kwargs.get("word_timestamps") else [
                {"start": 0.2, "end": 3.8, "text": "First line. Second line."}
            ],
            words=words if kwargs.get("word_timestamps") else None,
        )

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", fake_audio_transcript_match)
    monkeypatch.setattr(media_tools, "_transcribe_narration_audio", fake_transcribe_narration)
    output_path = tmp_path / "subtitles.ass"

    async def fake_target(**_kwargs):
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(output_path),
            rel_path="subtitles.ass",
            filename="subtitles.ass",
        )

    def fake_write(_entity_id, _rel_path, data, **_kwargs):
        output_path.write_bytes(data)
        return str(output_path)

    async def fake_register(**_kwargs):
        return "doc-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr("packages.core.services.entity_fs.write_entity_file_atomic", fake_write)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            user_id="user-1",
            cues_path="cues.json",
            transcript_path="narration.txt",
            audio_path="narration.wav",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["status"] == "completed", result
    assert word_requests == [False, True]
    assert result["alignment_metrics"]["timing_sources"] == ["measured_stt_words"]
    rendered = output_path.read_text(encoding="utf-8")
    assert "Dialogue: 0,0:00:00.20,0:00:01.60" in rendered
    assert "Dialogue: 0,0:00:02.10,0:00:03.80" in rendered


@pytest.mark.asyncio
async def test_measured_alignment_rejects_oversized_audio_with_actionable_code(
    monkeypatch,
    tmp_path,
):
    from packages.core.services.voice.whisper import (
        WHISPER_MAX_UPLOAD_BYTES,
        WhisperUploadTooLargeError,
    )

    (tmp_path / "cues.json").write_text(
        json.dumps(
            {"cues": [{"type": "narration", "start": 0, "end": 4, "text": "Exact line."}]}
        ),
        encoding="utf-8",
    )
    (tmp_path / "narration.txt").write_text("Exact line.", encoding="utf-8")
    (tmp_path / "narration.wav").write_bytes(b"RIFF-test-audio")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 4.0}

    async def fake_audio_transcript_match(**_kwargs):
        return True

    async def fake_transcribe_narration(**_kwargs):
        raise WhisperUploadTooLargeError(
            "Narration audio exceeds the 25 MB STT upload limit."
        )

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", fake_audio_transcript_match)
    monkeypatch.setattr(
        media_tools,
        "_transcribe_narration_audio",
        fake_transcribe_narration,
    )

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            user_id="user-1",
            cues_path="cues.json",
            transcript_path="narration.txt",
            audio_path="narration.wav",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["status"] == "blocked"
    assert result["code"] == "subtitle_audio_too_large"
    assert result["max_upload_bytes"] == WHISPER_MAX_UPLOAD_BYTES
    assert "25 MB" in result["error"]


@pytest.mark.asyncio
async def test_align_subtitles_audio_requires_canonical_transcript_before_media_access(
    monkeypatch,
):
    def unexpected_entity_root(_entity_id):
        raise AssertionError("audio without transcript must fail before media access")

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        unexpected_entity_root,
    )

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            user_id="user-1",
            cues_path="cues.json",
            audio_path="narration.wav",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["status"] == "error"
    assert result["code"] == "subtitle_transcript_required"
    assert "transcript_path" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "segments",
    [
        [{"start": 0.2, "end": 1.8, "text": "Delete the account."}],
        [
            {
                "start": float(index),
                "end": float(index + 1),
                "text": f"Canonical sentence {index + 1}.",
            }
            for index in range(18)
        ],
    ],
)
async def test_semantic_alignment_handler_rejects_low_similarity_or_coverage_below_95(
    monkeypatch,
    tmp_path,
    segments,
):
    sentence_count = 1 if len(segments) == 1 else 20
    transcript = " ".join(
        f"Canonical sentence {index}." for index in range(1, sentence_count + 1)
    )
    cues = [
        {
            "type": "narration",
            "start": index - 1,
            "end": index,
            "text": f"Canonical sentence {index}.",
            "estimated": True,
        }
        for index in range(1, sentence_count + 1)
    ]
    (tmp_path / "cues.json").write_text(json.dumps({"cues": cues}), encoding="utf-8")
    (tmp_path / "narration.txt").write_text(transcript, encoding="utf-8")
    (tmp_path / "narration.wav").write_bytes(b"RIFF-test-audio")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": float(sentence_count)}

    async def fake_audio_transcript_match(**_kwargs):
        return True

    async def fake_transcribe_narration(**_kwargs):
        return SimpleNamespace(
            text=" ".join(str(segment["text"]) for segment in segments),
            duration_seconds=float(sentence_count),
            model="groq/whisper-large-v3",
            segments=segments,
        )

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", fake_audio_transcript_match)
    monkeypatch.setattr(
        media_tools,
        "_transcribe_narration_audio",
        fake_transcribe_narration,
        raising=False,
    )

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            user_id="user-1",
            cues_path="cues.json",
            transcript_path="narration.txt",
            audio_path="narration.wav",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["status"] == "blocked"
    assert result["code"] == "subtitle_semantic_alignment_failed"
    assert result["alignment_metrics"]["coverage"] < 0.95
    assert result["alignment_metrics"]["missing_sentence_indexes"]


@pytest.mark.asyncio
async def test_semantic_alignment_blocks_with_missing_scene_ids(monkeypatch, tmp_path):
    payload = {
        "scenes": [
            {"scene_id": "scene-1", "start": 0.0, "end": 3.0},
            {"scene_id": "scene-2", "start": 6.0, "end": 8.0},
        ],
        "cues": [
            {
                "scene_id": "scene-1",
                "type": "narration",
                "start": 0,
                "end": 3,
                "text": "First line.",
            },
            {
                "scene_id": "scene-2",
                "type": "narration",
                "start": 3,
                "end": 6,
                "text": "Second line.",
            },
        ],
    }
    (tmp_path / "cues.json").write_text(json.dumps(payload), encoding="utf-8")
    (tmp_path / "narration.txt").write_text("First line. Second line.", encoding="utf-8")
    (tmp_path / "narration.wav").write_bytes(b"RIFF-test-audio")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 8.0}

    async def fake_audio_transcript_match(**_kwargs):
        return True

    async def fake_transcribe_narration(**_kwargs):
        return SimpleNamespace(
            text="First line. Second line.",
            duration_seconds=5.8,
            model="groq/whisper-large-v3",
            segments=[
                {"start": 0.2, "end": 2.4, "text": "First line."},
                {"start": 2.7, "end": 5.8, "text": "Second line."},
            ],
        )

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", fake_audio_transcript_match)
    monkeypatch.setattr(
        media_tools,
        "_transcribe_narration_audio",
        fake_transcribe_narration,
        raising=False,
    )

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            user_id="user-1",
            cues_path="cues.json",
            transcript_path="narration.txt",
            audio_path="narration.wav",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["status"] == "blocked"
    assert result["code"] == "subtitle_scene_alignment_incomplete"
    assert result["missing_scene_ids"] == ["scene-2"]
    assert "scene-2" in result["error"]


@pytest.mark.asyncio
async def test_semantic_alignment_blocks_actionably_when_scene_interval_is_missing(
    monkeypatch,
    tmp_path,
):
    payload = {
        "scenes": [
            {"scene_id": "scene-no-range", "narration_text": "First line."},
        ],
        "cues": [
            {
                "scene_id": "scene-no-range",
                "type": "narration",
                "start": 0,
                "end": 2,
                "text": "First line.",
                "estimated": False,
                "measured": True,
                "timing_source": "measured_stt_segments",
            },
        ],
    }
    (tmp_path / "cues.json").write_text(json.dumps(payload), encoding="utf-8")
    (tmp_path / "narration.txt").write_text("First line.", encoding="utf-8")
    (tmp_path / "narration.wav").write_bytes(b"RIFF-test-audio")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 2.0}

    async def fake_audio_transcript_match(**_kwargs):
        return True

    async def fake_transcribe_narration(**_kwargs):
        return SimpleNamespace(
            text="First line.",
            duration_seconds=1.2,
            model="groq/whisper-large-v3",
            segments=[{"start": 0.2, "end": 1.2, "text": "First line."}],
        )

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", fake_audio_transcript_match)
    monkeypatch.setattr(
        media_tools,
        "_transcribe_narration_audio",
        fake_transcribe_narration,
    )

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            user_id="user-1",
            cues_path="cues.json",
            transcript_path="narration.txt",
            audio_path="narration.wav",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["status"] == "blocked"
    assert result["code"] == "subtitle_scene_interval_missing"
    assert result["missing_interval_scene_ids"] == ["scene-no-range"]
    assert "stable start/end interval" in result["error"]


@pytest.mark.asyncio
async def test_measured_existing_cues_are_preserved_without_retranscription(monkeypatch, tmp_path):
    (tmp_path / "cues.json").write_text(
        json.dumps(
            {
                "cues": [
                    {
                        "scene_id": "scene-1",
                        "type": "narration",
                        "start": 0.2,
                        "end": 2.4,
                        "text": "First line.",
                        "estimated": False,
                        "timing_source": "measured_stt_segments",
                    },
                    {
                        "scene_id": "scene-2",
                        "type": "narration",
                        "start": 2.7,
                        "end": 5.8,
                        "text": "Second line.",
                        "estimated": False,
                        "timing_source": "measured_stt_segments",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "narration.txt").write_text("First line. Second line.", encoding="utf-8")
    (tmp_path / "narration.wav").write_bytes(b"RIFF-test-audio")
    output_path = tmp_path / "subtitles.ass"

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 6.0}

    async def fake_audio_transcript_match(**_kwargs):
        return True

    async def unexpected_transcription(**_kwargs):
        raise AssertionError("already measured cues must not be retranscribed")

    async def fake_target(**_kwargs):
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(output_path),
            rel_path="subtitles.ass",
            filename="subtitles.ass",
        )

    def fake_write(_entity_id, _rel_path, data, **_kwargs):
        output_path.write_bytes(data)
        return str(output_path)

    async def fake_register(**_kwargs):
        return "doc-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(
        "packages.core.services.entity_fs.write_entity_file_atomic",
        fake_write,
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(media_tools, "_audio_prompt_matches_transcript", fake_audio_transcript_match)
    monkeypatch.setattr(
        media_tools,
        "_transcribe_narration_audio",
        unexpected_transcription,
    )
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            user_id="user-1",
            cues_path="cues.json",
            transcript_path="narration.txt",
            audio_path="narration.wav",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["status"] == "completed"
    assert result["alignment_metrics"]["measured_timestamps"] is True
    assert result["alignment_metrics"]["transcription_model"] == "existing_measured_cues"
    rendered = output_path.read_text(encoding="utf-8")
    assert "Dialogue: 0,0:00:00.20,0:00:02.40" in rendered
    assert "Dialogue: 0,0:00:02.70,0:00:05.80" in rendered


def test_semantic_alignment_schema_describes_measured_timing() -> None:
    schema = media_tools.ALIGN_SUBTITLES_SCHEMA["function"]
    audio_description = schema["parameters"]["properties"]["audio_path"]["description"]

    assert "measured" in schema["description"]
    assert "semantic" in schema["description"]
    assert "measured" in audio_description
    assert "semantic" in audio_description
    assert "fit cues" not in audio_description.lower()


@pytest.mark.asyncio
async def test_align_subtitles_handler_rejects_audio_generated_from_other_text(
    monkeypatch,
    tmp_path,
):
    (tmp_path / "cues.json").write_text(
        json.dumps(
            {
                "cues": [
                    {"type": "narration", "start": 0, "end": 2, "text": "Exact line."}
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "narration.txt").write_text("Exact line.", encoding="utf-8")
    (tmp_path / "narration.wav").write_bytes(b"RIFF-test-audio")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 2.0}

    async def fake_audio_transcript_match(**_kwargs):
        return False

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(
        media_tools,
        "_audio_prompt_matches_transcript",
        fake_audio_transcript_match,
        raising=False,
    )

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            cues_path="cues.json",
            transcript_path="narration.txt",
            audio_path="narration.wav",
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["code"] == "subtitle_audio_transcript_mismatch"


@pytest.mark.asyncio
async def test_align_subtitles_handler_rejects_unverified_audio_when_required(
    monkeypatch,
    tmp_path,
):
    cues_path = tmp_path / "cues.json"
    transcript_path = tmp_path / "narration.txt"
    audio_path = tmp_path / "narration.wav"
    output_path = tmp_path / "subtitles.ass"
    cues_path.write_text(
        json.dumps(
            {
                "cues": [
                    {"type": "narration", "start": 0, "end": 2, "text": "Exact line."}
                ]
            }
        ),
        encoding="utf-8",
    )
    transcript_path.write_text("Exact line.", encoding="utf-8")
    audio_path.write_bytes(b"RIFF-test-audio")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 2.0}

    async def unknown_audio_transcript_match(**_kwargs):
        return None

    async def fake_target(**_kwargs):
        return SimpleNamespace(
            abs_dir=str(tmp_path),
            abs_path=str(output_path),
            rel_path="subtitles.ass",
            filename="subtitles.ass",
        )

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)
    monkeypatch.setattr(
        media_tools,
        "_audio_prompt_matches_transcript",
        unknown_audio_transcript_match,
        raising=False,
    )
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)

    result = json.loads(
        await media_tools._align_subtitles_handler(
            entity_id="entity-1",
            cues_path="cues.json",
            transcript_path="narration.txt",
            audio_path="narration.wav",
            require_audio_transcript_match=True,
            output_name="subtitles.ass",
            format="ass",
        )
    )

    assert result["code"] == "subtitle_audio_transcript_unverified"


def test_align_subtitles_schema_exposes_optional_strict_audio_provenance() -> None:
    props = media_tools.ALIGN_SUBTITLES_SCHEMA["function"]["parameters"]["properties"]
    assert props["require_audio_transcript_match"] == {
        "type": "boolean",
        "default": False,
        "description": (
            "Fail when narration generation metadata cannot prove that its prompt "
            "matches transcript_path."
        ),
    }

def test_wait_media_jobs_default_poll_interval_is_responsive():
    props = media_tools.WAIT_MEDIA_JOBS_SCHEMA["function"]["parameters"]["properties"]
    prop = props["poll_interval_seconds"]
    assert media_tools.DEFAULT_POLL_INTERVAL_SECONDS == 5.0
    assert prop["default"] == 5
    assert "default" not in props["timeout_seconds"]


def test_wait_media_jobs_default_timeout_is_adaptive():
    jobs = [
        SimpleNamespace(params={"duration": 6, "resolution": "720p"}, duration_seconds=6),
        SimpleNamespace(params={"duration": 15, "resolution": "1080p"}, duration_seconds=15),
    ]

    assert media_tools._default_wait_timeout_seconds(jobs) == media_tools.MAX_WAIT_SECONDS


def test_merge_videos_defaults_to_discarding_source_audio():
    props = media_tools.MERGE_VIDEOS_SCHEMA["function"]["parameters"]["properties"]

    assert props["include_source_audio"]["default"] is False
    assert "provider" in props["include_source_audio"]["description"]
    assert "video_paths" in props


def test_compose_video_timeline_defaults_to_optional_audio():
    props = media_tools.COMPOSE_VIDEO_TIMELINE_SCHEMA["function"]["parameters"]["properties"]

    assert props["require_audio"]["type"] == "boolean"
    assert props["require_audio"]["default"] is False


def test_workspace_media_reference_is_scoped_to_physical_artifact_root():
    workspace_base = "Workspaces/_by_id/folder-123"

    assert media_tools._workspace_media_reference(
        "Product Videos/project-1/audio/narration.wav",
        entity_id="entity-1",
        workspace_base_dir=workspace_base,
    ) == (
        "Workspaces/_by_id/folder-123/"
        "Product Videos/project-1/audio/narration.wav"
    )
    assert media_tools._workspace_media_reference(
        "/api/v1/fs/entity-1/Workspaces/_by_id/folder-123/"
        "Product%20Videos/project-1/audio/narration.wav",
        entity_id="entity-1",
        workspace_base_dir=workspace_base,
    ) == (
        "Workspaces/_by_id/folder-123/"
        "Product Videos/project-1/audio/narration.wav"
    )


@pytest.mark.asyncio
async def test_video_document_from_another_workspace_is_rejected(tmp_path):
    other_path = "Workspaces/_by_id/folder-other/Recordings/scene.webm"
    source = tmp_path / other_path
    source.parent.mkdir(parents=True)
    source.write_bytes(b"video")
    document = SimpleNamespace(
        id="document-other",
        name="scene.webm",
        fs_path=other_path,
        file_type="webm",
        mime_type="video/webm",
        metadata_={"origin": {"workspace_id": "workspace-other"}},
    )

    with pytest.raises(ValueError, match="does not belong to Workspace workspace-current"):
        await media_tools._video_input_from_document(
            str(tmp_path),
            document,
            workspace_id="workspace-current",
            workspace_base_dir="Workspaces/_by_id/folder-current",
        )


@pytest.mark.asyncio
async def test_workflow_run_can_use_a_video_saved_at_its_workspace_home(tmp_path):
    home_path = "Workspaces/_by_id/folder-current/Product Videos/p-1/captures/recordings/rs-001.webm"
    source = tmp_path / home_path
    source.parent.mkdir(parents=True)
    source.write_bytes(b"video")
    document = SimpleNamespace(
        id="document-home",
        name="rs-001.webm",
        fs_path=home_path,
        file_type="webm",
        mime_type="video/webm",
        metadata_={"origin": {"tool_name": "mcp__chrome__stop_tab_recording"}},
    )

    video = await media_tools._video_input_from_document(
        str(tmp_path),
        document,
        workspace_id="workspace-current",
        workspace_base_dir="Workspaces/_by_id/folder-current/workflow/run-1",
    )

    assert video.document_id == "document-home"
    with pytest.raises(ValueError, match="does not belong to Workspace workspace-current"):
        await media_tools._video_input_from_document(
            str(tmp_path),
            SimpleNamespace(**{**vars(document), "fs_path": home_path.replace("folder-current", "folder-other")}),
            workspace_id="workspace-current",
            workspace_base_dir="Workspaces/_by_id/folder-current/workflow/run-1",
        )


@pytest.mark.asyncio
async def test_normalize_audio_scopes_workspace_relative_input_path(monkeypatch, tmp_path):
    workspace_base = "Workspaces/_by_id/folder-123"
    logical_input = "Product Videos/project-1/audio/narration.wav"
    physical_input = tmp_path / workspace_base / logical_input
    physical_input.parent.mkdir(parents=True)
    physical_input.write_bytes(b"RIFF-test-audio")
    captured: dict = {}

    async def fake_workspace_base_dir(**kwargs):
        assert kwargs == {
            "entity_id": "entity-1",
            "workspace_id": "workspace-1",
            "task_id": None,
        }
        return workspace_base

    async def fake_run_process(args, **_kwargs):
        captured["input_path"] = args[args.index("-i") + 1]
        output_path = Path(args[-1])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"RIFF-normalized-audio")
        return "", ""

    async def fake_register_file_artifact(**_kwargs):
        return "document-1"

    async def fake_probe_media(_ffprobe, _path):
        return {"duration_seconds": 3.0, "has_audio": True}

    async def fake_narrator_profile(**_kwargs):
        return None

    async def fake_bind_artifact_to_workspace(**_kwargs):
        return None

    def fake_commit(_entity_id, rel_path, source_path, **_kwargs):
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(source_path).read_bytes())
        return str(target)

    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(
        "packages.core.services.generated_media_naming.resolve_workspace_artifact_base_dir",
        fake_workspace_base_dir,
    )
    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)
    monkeypatch.setattr(media_tools, "runtime_copy_entity_file_atomic", fake_commit)
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe_media)
    monkeypatch.setattr(
        media_tools,
        "_audio_narrator_profile",
        fake_narrator_profile,
    )
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register_file_artifact)
    monkeypatch.setattr(
        media_tools,
        "_bind_artifact_to_workspace",
        fake_bind_artifact_to_workspace,
    )

    result = json.loads(await media_tools._normalize_audio_loudness_handler(
        entity_id="entity-1",
        user_id="user-1",
        workspace_id="workspace-1",
        input_path=logical_input,
        output_name="Product Videos/project-1/audio/narration-normalized.wav",
    ))

    assert result["status"] == "completed"
    assert result["fs_path"] == (
        "Workspaces/_by_id/folder-123/"
        "Product Videos/project-1/audio/narration-normalized.wav"
    )
    assert captured["input_path"] == str(physical_input)


@pytest.mark.asyncio
async def test_normalize_audio_takes_a_video_track_and_trims_it(monkeypatch, tmp_path):
    """A presenter clip's own voice: extract the track, cut it after the last
    word, normalize. The tool used to refuse every video input."""
    clip = tmp_path / "videos/ep-05-p1.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"mp4")
    calls: list[list[str]] = []
    probe = {"duration_seconds": 15.0, "has_audio": True}

    async def fake_run_process(args, **_kwargs):
        calls.append(args)
        Path(args[-1]).write_bytes(b"RIFF-normalized-audio")
        return "", ""

    async def fake_probe_media(_ffprobe, _path):
        return dict(probe)

    async def none(**_kwargs):
        return None

    async def fake_register_file_artifact(**kwargs):
        calls.append(["generation", kwargs["generation"]])
        return "document-1"

    def fake_commit(_entity_id, rel_path, source_path, **_kwargs):
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(source_path).read_bytes())
        return str(target)

    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _e: str(tmp_path))
    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)
    monkeypatch.setattr(media_tools, "runtime_copy_entity_file_atomic", fake_commit)
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe_media)
    monkeypatch.setattr(media_tools, "_audio_narrator_profile", none)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register_file_artifact)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", none)

    async def run(**kwargs):
        return json.loads(await media_tools._normalize_audio_loudness_handler(
            entity_id="entity-1", user_id="user-1", input_path="videos/ep-05-p1.mp4",
            output_name="audio/ep-05-p1-voice.wav", **kwargs,
        ))

    result = await run(start_seconds=0.2, end_seconds=6.85)
    assert result["status"] == "completed", result
    args = calls[0]
    assert args[args.index("-i") + 1] == str(clip)
    assert args[args.index("-ss") + 1] == "0.200" and args[args.index("-to") + 1] == "6.850"
    assert args.index("-i") < args.index("-ss") and "-vn" in args
    generation = calls[1][1]
    assert generation["source_duration_seconds"] == 6.65
    assert (generation["start_seconds"], generation["end_seconds"]) == (0.2, 6.85)

    assert (await run(start_seconds=5, end_seconds=4))["status"] != "completed"
    probe["has_audio"] = False
    assert "no audio track" in json.dumps(await run())


@pytest.mark.asyncio
async def test_normalize_task_narration_preserves_voice_folder_and_profile(monkeypatch, tmp_path):
    source = tmp_path / "audio" / "puck" / "segment-01.wav"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"RIFF-source-audio")
    profile = {
        "version": 1,
        "provider": "google",
        "model": "google/gemini-3.1-flash-tts-preview",
        "voice": "Puck",
        "voice_instructions": "Warm, deliberate delivery.",
    }
    captured: dict = {}

    async def fake_profile(*, audio_rel_path, **_kwargs):
        assert audio_rel_path == "audio/puck/segment-01.wav"
        return profile

    async def fake_workspace_base_dir(**_kwargs):
        return ""

    async def fake_target(*, output_name, **_kwargs):
        captured["output_name"] = output_name
        target = tmp_path / output_name
        return SimpleNamespace(
            abs_dir=str(target.parent),
            abs_path=str(target),
            rel_path=output_name,
            filename=target.name,
        )

    async def fake_run_process(args, **_kwargs):
        captured["run_count"] = captured.get("run_count", 0) + 1
        captured["ffmpeg_args"] = args
        output_path = Path(args[-1])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"RIFF-normalized-audio")
        return "", ""

    async def fake_probe_media(_ffprobe, _path):
        return {
            "duration_seconds": captured.get("source_duration", 6.0),
            "has_audio": True,
        }

    async def fake_register_file_artifact(**kwargs):
        captured["generation"] = kwargs["generation"]
        return "document-1"

    async def fake_bind_artifact_to_workspace(**_kwargs):
        return None

    def fake_commit(_entity_id, rel_path, source_path, **_kwargs):
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(source_path).read_bytes())
        return str(target)

    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", fake_workspace_base_dir)
    monkeypatch.setattr(media_tools, "_audio_narrator_profile", fake_profile)
    monkeypatch.setattr(media_tools, "_audio_narrator_provenance", _with_reference(fake_profile))
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)
    monkeypatch.setattr(media_tools, "runtime_copy_entity_file_atomic", fake_commit)
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe_media)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register_file_artifact)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind_artifact_to_workspace)

    result = json.loads(
        await media_tools._normalize_audio_loudness_handler(
            entity_id="entity-1",
            user_id="user-1",
            input_path="audio/puck/segment-01.wav",
            output_name="normalized-segment-01.wav",
            target_duration_seconds=4.5,
        )
    )

    assert result["status"] == "completed"
    assert result["fs_path"] == "normalized-segment-01.wav"
    assert captured["output_name"] == "normalized-segment-01.wav"
    assert captured["generation"]["voice"] == "Puck"
    assert captured["generation"]["narration_profile"] == profile
    assert captured["generation"]["target_duration_seconds"] == 4.5
    assert captured["generation"]["tempo_factor"] == pytest.approx(4 / 3)
    audio_filter = captured["ffmpeg_args"][captured["ffmpeg_args"].index("-af") + 1]
    assert "atempo=1.333333" in audio_filter
    assert "loudnorm=" in audio_filter

    source_total = 4.2 + 2.36
    natural_occupancy_min = source_total / (
        5 * media_tools.NARRATION_MAX_TEMPO_FACTOR
    )
    shared_tempo_factor = source_total / (5 * natural_occupancy_min)
    assert shared_tempo_factor > media_tools.NARRATION_MAX_TEMPO_FACTOR
    captured["source_duration"] = 2.36
    boundary = json.loads(
        await media_tools._normalize_audio_loudness_handler(
            entity_id="entity-1",
            user_id="user-1",
            input_path="audio/puck/segment-01.wav",
            output_name="boundary-segment-01.wav",
            target_duration_seconds=2.36 / shared_tempo_factor,
        )
    )
    assert boundary["status"] == "completed"
    assert boundary["tempo_factor"] == media_tools.NARRATION_MAX_TEMPO_FACTOR

    captured["source_duration"] = 6.0
    blocked = json.loads(
        await media_tools._normalize_audio_loudness_handler(
            entity_id="entity-1",
            user_id="user-1",
            input_path="audio/puck/segment-01.wav",
            output_name="normalized-segment-01.wav",
            target_duration_seconds=1.0,
        )
    )
    assert blocked["status"] == "blocked"
    assert blocked["code"] == "narration_tempo_out_of_range"
    assert blocked["tempo_factor"] == 6.0
    assert captured["run_count"] == 2


@pytest.mark.asyncio
async def test_normalize_clip_replaces_provider_audio_with_silence_by_default(monkeypatch):
    captured: dict = {}

    async def fake_run_process(args, *, timeout_seconds):
        captured["args"] = args
        captured["timeout_seconds"] = timeout_seconds
        return "", ""

    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)

    await media_tools._normalize_clip(
        ffmpeg="/usr/bin/ffmpeg",
        input_path="/tmp/source.mp4",
        output_path="/tmp/out.mp4",
        width=1920,
        height=1080,
        fps=30,
        crf=18,
        preset="veryfast",
        duration_seconds=5.0,
        has_audio=True,
        include_source_audio=False,
    )

    args = captured["args"]
    assert "anullsrc=channel_layout=stereo:sample_rate=48000" in args
    assert args[args.index("-map") + 1] == "0:v:0"
    assert "0:a:0" not in args
    assert args[args.index("-t", args.index("-c:a")) + 1] == "5.000"


@pytest.mark.asyncio
async def test_normalize_clip_can_preserve_source_audio_when_requested(monkeypatch):
    captured: dict = {}

    async def fake_run_process(args, *, timeout_seconds):
        captured["args"] = args
        captured["timeout_seconds"] = timeout_seconds
        return "", ""

    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)

    await media_tools._normalize_clip(
        ffmpeg="/usr/bin/ffmpeg",
        input_path="/tmp/source.mp4",
        output_path="/tmp/out.mp4",
        width=1920,
        height=1080,
        fps=30,
        crf=18,
        preset="veryfast",
        duration_seconds=5.0,
        has_audio=True,
        include_source_audio=True,
    )

    args = captured["args"]
    assert "0:a:0" in args
    assert "anullsrc=channel_layout=stereo:sample_rate=48000" not in args
    assert args[args.index("-t", args.index("-c:a")) + 1] == "5.000"
    assert "-shortest" not in args
    assert "apad=whole_dur=5.000" in args[args.index("-filter:a") + 1]


def test_target_dimensions_are_even_and_ratio_aware():
    assert media_tools._target_dimensions("1080p", "16:9") == (1920, 1080)
    assert media_tools._target_dimensions("1080p", "9:16") == (1080, 1920)
    assert media_tools._target_dimensions("720p", "1:1") == (720, 720)
    assert media_tools._target_dimensions("480p", "4:3") == (640, 480)


def test_path_reference_parses_fs_urls():
    assert (
        media_tools._rel_path_from_reference(
            "/api/v1/fs/entity123/打工猫AI漫剧/clips/scene-01.mp4",
            "entity123",
        )
        == "打工猫AI漫剧/clips/scene-01.mp4"
    )


def test_video_document_detection_uses_mime_type_file_type_or_path():
    assert media_tools._is_video_document(SimpleNamespace(mime_type="video/mp4", file_type="", fs_path=""))
    assert media_tools._is_video_document(SimpleNamespace(mime_type="", file_type="webm", fs_path=""))
    assert media_tools._is_video_document(SimpleNamespace(mime_type="", file_type="", fs_path="clips/a.mov"))
    assert not media_tools._is_video_document(SimpleNamespace(mime_type="image/png", file_type="png", fs_path="a.png"))


def test_merge_videos_rejects_still_image_inputs_by_extension():
    assert media_tools._assert_video_path("/tmp/title.mp4") is None
    with pytest.raises(ValueError, match="Unsupported video extension"):
        media_tools._assert_video_path("/tmp/标题卡.png")
    assert media_tools._assert_image_path("/tmp/标题卡.png") is None


def test_merge_videos_schema_supports_ordered_trimmed_speed_clips():
    properties = media_tools.MERGE_VIDEOS_SCHEMA["function"]["parameters"]["properties"]
    clip = properties["clips"]["items"]

    assert {
        "document_id",
        "job_id",
        "path",
        "start_seconds",
        "end_seconds",
        "speed",
        "label",
    }.issubset(clip["properties"])


def test_merge_video_clip_window_applies_trim_and_speed():
    assert media_tools._resolve_clip_window(
        source_duration=30.0,
        start_seconds=5.0,
        end_seconds=17.0,
        speed=3.0,
    ) == (5.0, 17.0, 4.0)

    with pytest.raises(ValueError, match="starts after the source ends"):
        media_tools._resolve_clip_window(
            source_duration=10.0,
            start_seconds=10.0,
            end_seconds=None,
            speed=1.0,
        )
    # A window that runs past its source must fail, not silently shorten the clip.
    with pytest.raises(ValueError, match="beyond its source"):
        media_tools._resolve_clip_window(
            source_duration=4.042,
            start_seconds=3.866,
            end_seconds=7.674,
            speed=1.0,
        )


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")
@pytest.mark.parametrize("source_rate", [30, 24, 25])
@pytest.mark.asyncio
async def test_merge_videos_renders_the_planned_frame_count_for_whole_frame_shots(monkeypatch, tmp_path, source_rate):
    """Shots whose planned lengths are not whole frames each lost a frame to flooring, so a 30 s
    storyboard rendered 898 frames (29.98 s) and failed its exact-length contract. The merged picture
    must carry the frames of its planned total, whatever the source frame rate."""
    from packages.core.services import entity_fs
    from packages.core.ai.runtime import media_outputs

    fps = 30
    planned = [3.37, 4.82, 2.91, 6.44, 5.46, 7.0]
    source = tmp_path / "source.mp4"
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={source_rate}:duration=60",
        "-f", "lavfi", "-i", "sine=duration=60", "-shortest", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source),
    ], check=True)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    merged_copy = tmp_path / "merged-copy.mp4"

    async def fake_base_dir(**_kwargs):
        return str(out_dir)

    async def fake_commit(**kwargs):
        shutil.copyfile(kwargs["source_path"], merged_copy)
        return "merged-document"

    monkeypatch.setattr(entity_fs, "get_entity_root", lambda entity_id: str(tmp_path))
    monkeypatch.setattr(media_outputs, "runtime_generated_media_target", lambda **_kwargs: SimpleNamespace(
        abs_dir=str(out_dir), abs_path=str(out_dir / "merged.mp4"), rel_path="merged.mp4", filename="merged.mp4",
    ))
    monkeypatch.setattr(media_tools, "_commit_merged_video_output", fake_commit)
    monkeypatch.setattr(
        "packages.core.services.generated_media_naming.resolve_workspace_artifact_base_dir", fake_base_dir,
    )

    inputs = []
    start = 0.0
    for duration in planned:
        inputs.append(media_tools.VideoInput(
            source_type="document", source_id=None, rel_path="source.mp4", abs_path=str(source),
            start_seconds=start, end_seconds=start + duration,
        ))
        start += duration
    await media_tools._merge_video_files(
        ffmpeg=shutil.which("ffmpeg"), ffprobe=shutil.which("ffprobe"), entity_id="entity", output_name="merged",
        workspace_id=None, inputs=inputs, width=320, height=180, fps=fps, crf=18, preset="veryfast",
        include_source_audio=False, user_id="user", agent_id=None, conversation_id=None,
        resolution="180p", aspect_ratio="16:9",
    )

    frames = subprocess.run([
        "ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
        "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(merged_copy),
    ], capture_output=True, text=True, check=True).stdout.strip()
    assert int(frames) == round(sum(planned) * fps)


def _true_peak_dbfs(path: Path) -> float:
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    peaks = re.findall(r"Peak:\s+(-?[\d.]+) dBFS", result.stderr)
    return float(peaks[-1])


def _stub_compose_storage(monkeypatch, tmp_path):
    from packages.core.ai.runtime import file_actions, media_outputs
    from packages.core.services import entity_fs

    out_dir = tmp_path / "out"
    out_dir.mkdir(exist_ok=True)
    result = tmp_path / "composed.mp4"

    async def fake_base_dir(**_kwargs):
        return str(out_dir)

    class NoGuard:
        @staticmethod
        def create(*_args, **_kwargs):
            return lambda *_a, **_k: None

    monkeypatch.setattr(entity_fs, "get_entity_root", lambda entity_id: str(tmp_path))
    monkeypatch.setattr(
        "packages.core.services.generated_media_naming.resolve_workspace_artifact_base_dir", fake_base_dir,
    )
    monkeypatch.setattr(file_actions, "RuntimeFileCommitGuardFactory", NoGuard)
    monkeypatch.setattr(media_outputs, "runtime_generated_media_target", lambda **_kwargs: SimpleNamespace(
        abs_dir=str(out_dir), abs_path=str(out_dir / "composed.mp4"), rel_path="composed.mp4", filename="composed.mp4",
    ))

    def fake_copy(_entity_id, _rel_path, source_path, **_kwargs):
        shutil.copyfile(source_path, result)

    monkeypatch.setattr(media_tools, "runtime_copy_entity_file_atomic", fake_copy)
    return result


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")
@pytest.mark.asyncio
async def test_composed_picture_keeps_the_timeline_frames_when_the_master_is_short(monkeypatch, tmp_path):
    """A clean master with 894 frames under a 30 s timeline was padded by its container duration, which
    added one frame, so the composed picture had 895 frames. The composed picture must carry the
    timeline's frames, padded from the master's own frame count."""
    fps = 30
    master = tmp_path / "master.mp4"
    # Production shape: 894 video frames (29.8 s) under a 29.977 s container, from the audio of the merged shots.
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={fps}:duration=29.8",
        "-f", "lavfi", "-i", "sine=duration=29.977", "-t", "29.977",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(master),
    ], check=True)
    audio = tmp_path / "track.wav"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=30", str(audio)], check=True)
    composed = _stub_compose_storage(monkeypatch, tmp_path)
    track = media_tools.TimelineAudioTrack(
        track_id="song", track_type="music", rel_path="track.wav", abs_path=str(audio), start=0.0, end=30.0,
        volume_db=0.0, loop=False, fade_in=0.0, fade_out=0.0, duration=30.0,
    )
    master_info = await media_tools._probe_media(shutil.which("ffprobe"), str(master))
    await media_tools._compose_video_file(
        ffmpeg=shutil.which("ffmpeg"), entity_id="entity", output_name="composed", workspace_id=None,
        clean_video_abs=str(master), subtitle_abs="", subtitle_style={}, audio_tracks=[track],
        include_source_audio=False, ducking_config={}, loudness_config={"enabled": False},
        crf=18, preset="veryfast", total_duration=30.0,
        clean_video_duration=float(master_info["duration_seconds"]),
    )
    frames = subprocess.run([
        "ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
        "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(composed),
    ], capture_output=True, text=True, check=True).stdout.strip()
    assert int(frames) == round(30.0 * fps)


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")
@pytest.mark.asyncio
async def test_composed_audio_stays_under_the_true_peak_ceiling_when_the_source_is_hot(monkeypatch, tmp_path):
    """A source excerpt already at full scale, mixed with +4 dB, clipped in the composed track and measured
    +1.4 dBTP in the final video, which failed content review. The composed mix must stay under the ceiling."""
    master = tmp_path / "master.mp4"
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=30",
        "-pix_fmt", "yuv420p", str(master),
    ], check=True)
    hot = tmp_path / "hot.wav"
    # A full-scale tone: the sine source is about -18 dBFS, so +18 dB brings it to 0 dBFS.
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=30", "-af", "volume=8", str(hot),
    ], check=True)
    composed = _stub_compose_storage(monkeypatch, tmp_path)
    track = media_tools.TimelineAudioTrack(
        track_id="song", track_type="music", rel_path="hot.wav", abs_path=str(hot), start=0.0, end=30.0,
        volume_db=4.0, loop=False, fade_in=0.0, fade_out=0.0, duration=30.0,
    )
    await media_tools._compose_video_file(
        ffmpeg=shutil.which("ffmpeg"), entity_id="entity", output_name="composed", workspace_id=None,
        clean_video_abs=str(master), subtitle_abs="", subtitle_style={}, audio_tracks=[track],
        include_source_audio=False, ducking_config={}, loudness_config={"enabled": False},
        crf=18, preset="veryfast", total_duration=30.0, clean_video_duration=30.0,
    )
    assert _true_peak_dbfs(composed) <= -1.0


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")
@pytest.mark.parametrize("source_rate", [30, 24, 25])
@pytest.mark.asyncio
async def test_merge_videos_renders_the_planned_frame_count_for_whole_frame_shots(monkeypatch, tmp_path, source_rate):
    """Shots whose planned lengths are not whole frames each lost a frame to flooring, so a 30 s
    storyboard rendered 898 frames (29.98 s) and failed its exact-length contract. The merged picture
    must carry the frames of its planned total, whatever the source frame rate."""
    from packages.core.services import entity_fs
    from packages.core.ai.runtime import media_outputs

    fps = 30
    planned = [3.37, 4.82, 2.91, 6.44, 5.46, 7.0]
    source = tmp_path / "source.mp4"
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={source_rate}:duration=60",
        "-f", "lavfi", "-i", "sine=duration=60", "-shortest", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source),
    ], check=True)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    merged_copy = tmp_path / "merged-copy.mp4"

    async def fake_base_dir(**_kwargs):
        return str(out_dir)

    async def fake_commit(**kwargs):
        shutil.copyfile(kwargs["source_path"], merged_copy)
        return "merged-document"

    monkeypatch.setattr(entity_fs, "get_entity_root", lambda entity_id: str(tmp_path))
    monkeypatch.setattr(media_outputs, "runtime_generated_media_target", lambda **_kwargs: SimpleNamespace(
        abs_dir=str(out_dir), abs_path=str(out_dir / "merged.mp4"), rel_path="merged.mp4", filename="merged.mp4",
    ))
    monkeypatch.setattr(media_tools, "_commit_merged_video_output", fake_commit)
    monkeypatch.setattr(
        "packages.core.services.generated_media_naming.resolve_workspace_artifact_base_dir", fake_base_dir,
    )

    inputs = []
    start = 0.0
    for duration in planned:
        inputs.append(media_tools.VideoInput(
            source_type="document", source_id=None, rel_path="source.mp4", abs_path=str(source),
            start_seconds=start, end_seconds=start + duration,
        ))
        start += duration
    await media_tools._merge_video_files(
        ffmpeg=shutil.which("ffmpeg"), ffprobe=shutil.which("ffprobe"), entity_id="entity", output_name="merged",
        workspace_id=None, inputs=inputs, width=320, height=180, fps=fps, crf=18, preset="veryfast",
        include_source_audio=False, user_id="user", agent_id=None, conversation_id=None,
        resolution="180p", aspect_ratio="16:9",
    )

    frames = subprocess.run([
        "ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
        "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(merged_copy),
    ], capture_output=True, text=True, check=True).stdout.strip()
    assert int(frames) == round(sum(planned) * fps)


@pytest.mark.asyncio
async def test_workspace_media_artifact_uses_workspace_folder_projection(monkeypatch):
    captured: dict = {}

    async def fake_workspace_folder(**kwargs):
        captured["workspace_folder"] = kwargs
        return "workspace-project-folder"

    async def unexpected_global_folder(*_args, **_kwargs):
        raise AssertionError("Workspace media must not create a root Knowledge folder")

    async def fake_upsert(_db, _entity_id, **kwargs):
        captured["upsert"] = kwargs
        return SimpleNamespace(
            id="doc-1",
            source="ai_generated",
            created_by="user-1",
            metadata_={},
        )

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def execute(self, _query):
            # This is a new artifact, so no existing document owns its folder.
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        async def commit(self):
            return None

    monkeypatch.setattr(
        "packages.core.services.workspace_artifacts.ensure_workspace_document_folder",
        fake_workspace_folder,
    )
    monkeypatch.setattr(
        "packages.core.services.knowledge_sync.ensure_folder_path",
        unexpected_global_folder,
    )
    monkeypatch.setattr(
        "packages.core.services.document_service.upsert_document_by_fs_path",
        fake_upsert,
    )
    async def fake_infer_workspace(**_kwargs):
        return "workspace-1"

    monkeypatch.setattr(
        "packages.core.services.workspace_artifacts.infer_workspace_id_from_storage_path",
        fake_infer_workspace,
    )
    monkeypatch.setattr(
        "packages.core.database.async_session",
        lambda: FakeSession(),
    )

    document_id = await media_tools._register_file_artifact(
        entity_id="entity-1",
        user_id="user-1",
        filename="final.mp4",
        rel_path="Workspaces/_by_id/root-folder/project-1/final/final.mp4",
        file_size=123,
        file_type="mp4",
        mime_type="video/mp4",
        workspace_id="workspace-1",
        task_id="task-1",
        agent_id="agent-1",
        conversation_id="conversation-1",
        tool_name="compose_video_timeline",
        artifact_role="final",
        generation={"operation": "compose_video_timeline"},
    )

    assert document_id == "doc-1"
    assert captured["workspace_folder"] == {
        "entity_id": "entity-1",
        "workspace_id": "workspace-1",
        "rel_path": "Workspaces/_by_id/root-folder/project-1/final/final.mp4",
    }
    assert captured["upsert"]["folder_id"] == "workspace-project-folder"
    assert captured["upsert"]["visibility"] == "workspace"


def test_timeline_music_and_ambience_require_explicit_end():
    with pytest.raises(ValueError, match="end is required for music"):
        media_tools._timeline_track_end(
            {"type": "music", "start": 1.0},
            1.0,
            4.0,
            1,
        )
    with pytest.raises(ValueError, match="end is required for ambience"):
        media_tools._timeline_track_end(
            {"type": "ambience", "start": 1.0},
            1.0,
            4.0,
            2,
        )


def test_timeline_short_effect_can_derive_end_from_probe_duration():
    assert (
        media_tools._timeline_track_end(
            {"type": "sfx", "start": 2.0, "end_source": "probe_duration"},
            2.0,
            0.75,
            1,
        )
        == 2.75
    )


def test_timeline_short_effect_requires_end_or_explicit_probe_duration():
    with pytest.raises(ValueError, match="end or end_source"):
        media_tools._timeline_track_end(
            {"type": "sfx", "start": 2.0},
            2.0,
            0.75,
            1,
        )


def test_subtitle_style_is_rendered_for_ffmpeg_filter():
    value = media_tools._subtitles_filter_value(
        "/tmp/final.srt",
        {
            "font_name": "Inter",
            "font_size": 44,
            "primary_color": "#FFEEDD",
            "outline_color": "#101820",
            "alignment": 2,
            "margin_v": 72,
            "bold": True,
        },
    )

    assert "force_style=" in value
    assert "Fontname=Inter" in value
    assert "Fontsize=44" in value
    assert "PrimaryColour=&H00DDEEFF" in value
    assert "OutlineColour=&H00201810" in value
    assert "Bold=-1" in value


def test_srt_subtitle_style_uses_output_frame_pixels() -> None:
    style = {"font_size": 22, "margin_v": 46, "outline": 2, "alignment": 2}
    srt_filter = media_tools._subtitles_filter_value(
        "/tmp/captions.srt", style, canvas_height=1280,
    )
    ass_filter = media_tools._subtitles_filter_value(
        "/tmp/captions.ass", style, canvas_height=1280,
    )

    assert "Fontsize=5" in srt_filter
    assert "MarginV=10" in srt_filter
    assert "Outline=1" in srt_filter
    assert "Fontsize=22" in ass_filter
    assert "MarginV=46" in ass_filter


def test_ass_ffmpeg_filter_preserves_embedded_style_without_compose_override():
    style = media_tools._compose_subtitle_style(
        subtitle_path="/tmp/final.ass",
        width=1920,
        height=1080,
        timeline={},
        explicit_override=None,
    )
    value = media_tools._subtitles_filter_value("/tmp/final.ass", style)

    assert style == {}
    assert "force_style=" not in value


def test_ass_ffmpeg_filter_preserves_explicit_timeline_style_override():
    style = media_tools._compose_subtitle_style(
        subtitle_path="/tmp/final.ass",
        width=1920,
        height=1080,
        timeline={"subtitles": {"style": {"font_size": 26, "margin_v": 52}}},
        explicit_override=None,
    )
    value = media_tools._subtitles_filter_value("/tmp/final.ass", style)

    assert style == {"font_size": 26, "margin_v": 52}
    assert "Fontsize=26" in value
    assert "MarginV=52" in value


def test_ass_ffmpeg_filter_direct_override_takes_precedence_over_timeline_style():
    style = media_tools._compose_subtitle_style(
        subtitle_path="/tmp/final.ass",
        width=1920,
        height=1080,
        timeline={"subtitles": {"style": {"font_size": 99, "margin_v": 99}}},
        explicit_override={"font_size": 32},
    )
    value = media_tools._subtitles_filter_value("/tmp/final.ass", style)

    assert style == {"font_size": 32, "margin_v": 99}
    assert "Fontsize=32" in value
    assert "MarginV=99" in value


def test_srt_ffmpeg_filter_receives_deterministic_default_style():
    style = media_tools._compose_subtitle_style(
        subtitle_path="/tmp/final.srt",
        width=1920,
        height=1080,
        timeline={},
        explicit_override=None,
    )
    value = media_tools._subtitles_filter_value("/tmp/final.srt", style)

    assert style == {
        "font_size": 52,
        "margin_v": 72,
        "outline": 2,
        "shadow": 0,
        "alignment": 2,
        "max_lines": 2,
    }
    assert "force_style=" in value
    assert "Fontsize=52" in value
    assert "MarginV=72" in value


def test_subtitle_style_values_cannot_add_an_ffmpeg_filter():
    """A style value sits inside a quoted filter argument and must not close it."""
    injected = "&H00FFFFFF',drawtext=textfile=/etc/passwd:fontcolor='white"

    value = media_tools._subtitles_filter_value(
        "/tmp/final.srt",
        {"primary_color": injected, "font_name": "Arial',movie=/etc/passwd,'", "outline_color": "#112233"},
    )

    assert "drawtext" not in value and "movie" not in value
    assert value.count("'") == 4  # the quoted path and the quoted force_style, nothing else
    assert "OutlineColour=&H00332211" in value
    with pytest.raises(ValueError):
        media_tools._subtitles_filter_value("/tmp/it's.srt", {})


def test_render_subtitles_outputs_srt_and_ass():
    cues = [
        media_tools.SubtitleCue(
            index=1,
            start=1.2,
            end=3.45,
            text="Hello from the aligned subtitle system",
            cue_type="dialogue",
        )
    ]

    srt = media_tools._render_subtitles(cues, subtitle_format="srt", max_chars_per_line=18, style={})
    ass = media_tools._render_subtitles(
        cues,
        subtitle_format="ass",
        max_chars_per_line=18,
        style={"font_name": "Inter", "font_size": 40},
    )

    assert "00:00:01,200 -->" in srt
    assert "--> 00:00:03,450" in srt
    assert "Hello from the" in srt
    assert "[V4+ Styles]" in ass
    assert "Style: Default,Inter,40" in ass
    assert r"Hello from the\Naligned subtitle" in ass


def test_render_ass_subtitles_preserves_requested_delivery_style_and_line_length():
    cues = [
        media_tools.SubtitleCue(
            index=1,
            start=0,
            end=3,
            text=(
                "This subtitle sentence is deliberately long enough to wrap across multiple "
                "lines without exceeding the requested character limit"
            ),
            cue_type="dialogue",
        )
    ]

    ass = media_tools._render_subtitles(
        cues,
        subtitle_format="ass",
        max_chars_per_line=42,
        style={
            "font_size": 42,
            "outline": 2,
            "shadow": 0,
            "alignment": 2,
            "margin_v": 80,
        },
    )

    assert "PlayResX: 1920" in ass
    assert "PlayResY: 1080" in ass
    assert "Style: Default,Arial,42," in ass
    assert ",2,0,2,40,40,80,1" in ass

    dialogue_text = ass.split(",,0,0,0,,", 1)[1].splitlines()[0]
    wrapped_lines = dialogue_text.split(r"\N")
    assert len(wrapped_lines) > 1
    assert max(map(len, wrapped_lines)) <= 42


@pytest.mark.parametrize(
    "text",
    [
        "这是一段没有空格的中文字幕用于验证每一行都会严格遵守四十二个字符的最大长度限制并继续正确换行",
        "https://example.com/assets/a-very-long-unbroken-release-token-abcdefghijklmnopqrstuvwxyz0123456789",
    ],
)
def test_wrap_subtitle_text_hard_wraps_unspaced_text(text):
    wrapped = media_tools._wrap_subtitle_text(text, 42)

    assert len(wrapped.splitlines()) > 1
    assert max(map(len, wrapped.splitlines())) <= 42
    assert wrapped.replace("\n", "") == text


def test_render_ass_subtitles_hard_wraps_unspaced_text_to_requested_length():
    cue = media_tools.SubtitleCue(
        index=1,
        start=0,
        end=3,
        text="无空格中文字幕需要在渲染后的ASS字幕中严格限制每一行长度不能超过四十二个字符否则会溢出画面边界",
        cue_type="dialogue",
    )

    ass = media_tools._render_subtitles(
        [cue],
        subtitle_format="ass",
        max_chars_per_line=42,
        style={},
    )

    dialogue_text = ass.split(",,0,0,0,,", 1)[1].splitlines()[0]
    assert max(map(len, dialogue_text.split(r"\N"))) <= 42


def test_ducking_filter_targets_music_under_dialogue():
    music = media_tools.TimelineAudioTrack(
        track_id="m1",
        track_type="music",
        rel_path="audio/music.mp3",
        abs_path="/tmp/music.mp3",
        start=0.0,
        end=12.0,
        volume_db=-18,
        loop=True,
        fade_in=0,
        fade_out=0,
        duration=12.0,
    )
    dialogue = media_tools.TimelineAudioTrack(
        track_id="d1",
        track_type="dialogue",
        rel_path="audio/dialogue.mp3",
        abs_path="/tmp/dialogue.mp3",
        start=4.0,
        end=6.0,
        volume_db=0,
        loop=False,
        fade_in=0,
        fade_out=0,
        duration=2.0,
    )
    config = media_tools._timeline_ducking_config(
        {"mix": {"ducking": {"enabled": True, "amount_db": -12, "padding": 0.25}}},
        None,
    )

    intervals = media_tools._ducking_intervals([music, dialogue], config)
    duck_filter = media_tools._ducking_volume_filter(music, intervals, config)

    assert intervals == [(4.0, 6.0)]
    assert "between(t\\,3.750\\,6.250)" in duck_filter
    assert "0.251189" in duck_filter
    assert media_tools._ducking_volume_filter(dialogue, intervals, config) == ""


def test_loudnorm_filter_uses_broadcast_defaults_and_clamps():
    config = media_tools._timeline_loudness_config(
        {"mix": {"loudness_normalization": {"enabled": True, "target_lufs": -99, "true_peak": 4}}},
        None,
    )

    assert config["target_lufs"] == -24.0
    assert config["true_peak"] == 0.0
    assert media_tools._loudnorm_filter(config) == "loudnorm=I=-24.0:TP=0.0:LRA=11.0:print_format=summary"


@pytest.mark.asyncio
async def test_two_pass_loudnorm_uses_measured_values_and_preserves_video(tmp_path, monkeypatch):
    source = tmp_path / "final.mp4"
    source.write_bytes(b"mixed")
    calls: list[list[str]] = []
    peak_measurements = iter((-0.6, -1.2))

    async def fake_run_process(args, *, timeout_seconds):
        calls.append(args)
        filter_value = args[args.index("-af") + 1] if "-af" in args else ""
        if filter_value.startswith("loudnorm=") and "print_format=json" in filter_value:
            return "", '''
            {
                "input_i" : "-12.60",
                "input_tp" : "-0.40",
                "input_lra" : "1.10",
                "input_thresh" : "-22.80",
                "target_offset" : "-1.30"
            }
            '''
        if filter_value.startswith("ebur128="):
            peak = next(peak_measurements)
            return "", f"Summary:\n I: -14.0 LUFS\n LRA: 1.1 LU\n Peak: {peak:.1f} dBFS\n"
        Path(args[-1]).write_bytes(b"normalized")
        return "", ""

    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)
    await media_tools._apply_two_pass_loudnorm(
        ffmpeg="/usr/bin/ffmpeg",
        input_path=str(source),
        config={"enabled": True, "target_lufs": -14, "true_peak": -1, "lra": 11},
        total_duration=5.0,
    )

    assert source.read_bytes() == b"normalized"
    correction = calls[1][calls[1].index("-af") + 1]
    assert "measured_I=-12.600" in correction
    assert "measured_TP=-0.400" in correction
    assert "offset=-1.300" in correction
    assert "linear=true" in correction
    assert calls[1][calls[1].index("-c:v") + 1] == "copy"
    assert calls[1][calls[1].index("-t") + 1] == "5.000"
    safety_filter = calls[3][calls[3].index("-af") + 1]
    assert safety_filter == "alimiter=limit=0.841395:level=false:latency=false"
    assert calls[3][calls[3].index("-c:v") + 1] == "copy"
    assert len(calls) == 5


@pytest.mark.asyncio
async def test_two_pass_loudnorm_skips_safety_encode_when_encoded_peak_passes(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "final.mp4"
    source.write_bytes(b"mixed")
    calls: list[list[str]] = []

    async def fake_run_process(args, *, timeout_seconds):
        calls.append(args)
        filter_value = args[args.index("-af") + 1] if "-af" in args else ""
        if filter_value.startswith("loudnorm=") and "print_format=json" in filter_value:
            return "", '''
            {
                "input_i" : "-12.60",
                "input_tp" : "-0.40",
                "input_lra" : "1.10",
                "input_thresh" : "-22.80",
                "target_offset" : "-1.30"
            }
            '''
        if filter_value.startswith("ebur128="):
            return "", "Summary:\n I: -14.0 LUFS\n LRA: 1.1 LU\n Peak: -1.1 dBFS\n"
        Path(args[-1]).write_bytes(b"normalized")
        return "", ""

    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)
    await media_tools._apply_two_pass_loudnorm(
        ffmpeg="/usr/bin/ffmpeg",
        input_path=str(source),
        config={"enabled": True, "target_lufs": -14, "true_peak": -1, "lra": 11},
        total_duration=5.0,
    )

    assert source.read_bytes() == b"normalized"
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_encoded_true_peak_correction_limits_peaks_without_attenuating_the_mix(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "final.mp4"
    source.write_bytes(b"mixed")
    calls: list[list[str]] = []

    async def fake_run_process(args, *, timeout_seconds):
        calls.append(args)
        filter_value = args[args.index("-af") + 1] if "-af" in args else ""
        if filter_value.startswith("ebur128="):
            uncompensated_limiter_was_applied = any(
                "-af" in call
                and call[call.index("-af") + 1].startswith("alimiter=")
                and "latency=false" in call[call.index("-af") + 1]
                for call in calls[:-1]
            )
            peak = -1.2 if uncompensated_limiter_was_applied else -0.2
            return "", f"Summary:\n Peak: {peak:.1f} dBFS\n"
        Path(args[-1]).write_bytes(b"corrected")
        return "", ""

    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)

    await media_tools._enforce_encoded_true_peak(
        ffmpeg="/usr/bin/ffmpeg",
        input_path=str(source),
        target_true_peak=-1.0,
        total_duration=5.0,
    )

    correction_filter = calls[1][calls[1].index("-af") + 1]
    assert correction_filter.startswith("alimiter=")
    assert "level=false" in correction_filter
    assert "latency=false" in correction_filter
    assert len(calls) == 3
    assert source.read_bytes() == b"corrected"


@pytest.mark.asyncio
async def test_encoded_true_peak_correction_lowers_ceiling_when_first_limiter_misses(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "final.mp4"
    source.write_bytes(b"mixed")
    calls: list[list[str]] = []
    peak_measurements = iter((-0.9, -0.9, -1.2))

    async def fake_run_process(args, *, timeout_seconds):
        calls.append(args)
        filter_value = args[args.index("-af") + 1] if "-af" in args else ""
        if filter_value.startswith("ebur128="):
            peak = next(peak_measurements)
            return "", f"Summary:\n Peak: {peak:.1f} dBFS\n"
        Path(args[-1]).write_bytes(b"corrected")
        return "", ""

    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)

    await media_tools._enforce_encoded_true_peak(
        ffmpeg="/usr/bin/ffmpeg",
        input_path=str(source),
        target_true_peak=-1.0,
        total_duration=5.0,
    )

    correction_filters = [
        call[call.index("-af") + 1]
        for call in calls
        if "-af" in call
        and not call[call.index("-af") + 1].startswith("ebur128=")
    ]
    assert correction_filters == [
        "alimiter=limit=0.870964:level=false:latency=false",
        "alimiter=limit=0.851138:level=false:latency=false",
    ]
    assert source.read_bytes() == b"corrected"


@pytest.mark.asyncio
async def test_encoded_true_peak_correction_reserves_headroom_for_aac_reencode(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "final.mp4"
    source.write_bytes(b"mixed")
    calls: list[list[str]] = []

    async def fake_run_process(args, *, timeout_seconds):
        calls.append(args)
        filter_value = args[args.index("-af") + 1] if "-af" in args else ""
        if filter_value.startswith("ebur128="):
            limiter_filters = [
                call[call.index("-af") + 1]
                for call in calls[:-1]
                if "-af" in call
                and call[call.index("-af") + 1].startswith("alimiter=")
            ]
            peak = -1.1 if limiter_filters else -0.9
            return "", f"Summary:\n Peak: {peak:.1f} dBFS\n"
        Path(args[-1]).write_bytes(b"corrected")
        return "", ""

    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)

    await media_tools._enforce_encoded_true_peak(
        ffmpeg="/usr/bin/ffmpeg",
        input_path=str(source),
        target_true_peak=-1.0,
        total_duration=5.0,
    )

    correction_filter = calls[1][calls[1].index("-af") + 1]
    assert correction_filter == (
        "alimiter=limit=0.870964:level=false:latency=false"
    )
    assert source.read_bytes() == b"corrected"


@pytest.mark.asyncio
async def test_encoded_true_peak_correction_remeasures_after_aac_overshoot(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "final.mp4"
    source.write_bytes(b"mixed")
    calls: list[list[str]] = []
    peak_measurements = iter((-0.9, -0.9, -0.0, -1.5))

    async def fake_run_process(args, *, timeout_seconds):
        calls.append(args)
        filter_value = args[args.index("-af") + 1] if "-af" in args else ""
        if filter_value.startswith("ebur128="):
            peak = next(peak_measurements)
            return "", f"Summary:\n Peak: {peak:.1f} dBFS\n"
        Path(args[-1]).write_bytes(b"corrected")
        return "", ""

    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)

    await media_tools._enforce_encoded_true_peak(
        ffmpeg="/usr/bin/ffmpeg",
        input_path=str(source),
        target_true_peak=-1.0,
        total_duration=5.0,
    )

    correction_filters = [
        call[call.index("-af") + 1]
        for call in calls
        if "-af" in call
        and not call[call.index("-af") + 1].startswith("ebur128=")
    ]
    assert correction_filters == [
        "alimiter=limit=0.870964:level=false:latency=false",
        "alimiter=limit=0.851138:level=false:latency=false",
        "alimiter=limit=0.749894:level=false:latency=false",
    ]
    assert source.read_bytes() == b"corrected"


@pytest.mark.asyncio
@pytest.mark.parametrize("source_start", [0.0, 3.25])
async def test_compose_video_filter_attaches_audio_input_without_empty_filter(tmp_path, monkeypatch, source_start):
    captured: dict = {}

    async def fake_run_process(args, *, timeout_seconds):
        if "-filter_complex" not in args:
            # The final mix's peak check probes the render; it is not the render.
            return "", ""
        captured["args"] = args
        captured["timeout_seconds"] = timeout_seconds
        output = Path(args[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"video")
        return "", ""

    def fake_commit(_entity_id, rel_path, source_path, **_kwargs):
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(source_path).read_bytes())
        return str(target)

    async def fake_workspace_base_dir(**_kwargs):
        return ""

    from packages.core.services.generated_media_naming import GeneratedMediaTarget

    def fake_target(**_kwargs):
        return GeneratedMediaTarget(
            filename="mixed.mp4",
            rel_dir="final",
            rel_path="final/mixed.mp4",
            abs_dir=str(tmp_path / "final"),
            abs_path=str(tmp_path / "final" / "mixed.mp4"),
        )

    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)
    monkeypatch.setattr(media_tools, "runtime_copy_entity_file_atomic", fake_commit)
    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path))
    monkeypatch.setattr(
        "packages.core.services.generated_media_naming.resolve_workspace_artifact_base_dir",
        fake_workspace_base_dir,
    )
    monkeypatch.setattr("packages.core.services.generated_media_naming.build_generated_media_target", fake_target)

    track = media_tools.TimelineAudioTrack(
        track_id="n1",
        track_type="narration",
        rel_path="audio/narration.wav",
        abs_path=str(tmp_path / "audio" / "narration.wav"),
        start=1.0,
        end=3.0,
        volume_db=0,
        loop=False,
        fade_in=0,
        fade_out=0,
        duration=2.0,
        source_start=source_start,
    )

    await media_tools._compose_video_file(
        ffmpeg="/usr/bin/ffmpeg",
        entity_id="entity123",
        output_name="final/mixed.mp4",
        workspace_id=None,
        clean_video_abs=str(tmp_path / "clean.mp4"),
        subtitle_abs="",
        subtitle_style={},
        audio_tracks=[track],
        include_source_audio=False,
        ducking_config={"enabled": False},
        loudness_config={"enabled": False},
        crf=18,
        preset="veryfast",
        total_duration=5.0,
    )

    filter_complex = captured["args"][captured["args"].index("-filter_complex") + 1]
    assert "[1:a:0]aresample=48000" in filter_complex
    assert "[1:a:0],aresample" not in filter_complex
    # An excerpt is seeked on its input, not decoded from the start and trimmed after.
    assert "atrim=0:2.000" in filter_complex
    assert "atrim=3.250" not in filter_complex
    song_input = captured["args"].index(str(tmp_path / "audio" / "narration.wav"))
    if source_start:
        assert captured["args"][song_input - 3:song_input] == ["-ss", "3.250", "-i"]
    else:
        assert "-ss" not in captured["args"]
    assert captured["args"][captured["args"].index("-t") + 1] == "5.000"


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")
@pytest.mark.asyncio
async def test_composed_excerpt_from_late_in_a_song_stays_aligned(tmp_path, monkeypatch):
    """A music video laying 15 s of a song from 155 s timed out in compose: the song was decoded
    from its start and trimmed after. It is now seeked on input, and must stay exactly aligned:
    a beep 12.5 s into the song sounds 0.5 s into an excerpt that starts at 12 s."""
    from packages.core.services.generated_media_naming import GeneratedMediaTarget

    song = tmp_path / "song.wav"
    picture = tmp_path / "picture.mp4"
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
        "aevalsrc='if(between(t,12.5,12.6),0.8*sin(2*PI*1000*t),0)':s=48000:d=20", "-ac", "2", str(song),
    ], check=True)
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=black:size=160x90:rate=30:duration=2",
        "-pix_fmt", "yuv420p", str(picture),
    ], check=True)

    def fake_commit(_entity_id, rel_path, source_path, **_kwargs):
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(source_path).read_bytes())
        return str(target)

    async def fake_workspace_base_dir(**_kwargs):
        return ""

    monkeypatch.setattr(media_tools, "runtime_copy_entity_file_atomic", fake_commit)
    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path))
    monkeypatch.setattr(
        "packages.core.services.generated_media_naming.resolve_workspace_artifact_base_dir", fake_workspace_base_dir,
    )
    monkeypatch.setattr("packages.core.services.generated_media_naming.build_generated_media_target", lambda **_: (
        GeneratedMediaTarget(filename="mixed.mp4", rel_dir="final", rel_path="final/mixed.mp4",
                             abs_dir=str(tmp_path / "final"), abs_path=str(tmp_path / "final" / "mixed.mp4"))
    ))
    track = media_tools.TimelineAudioTrack(
        track_id="song", track_type="music", rel_path="song.wav", abs_path=str(song), start=0.0, end=2.0,
        volume_db=0, loop=False, fade_in=0, fade_out=0, duration=2.0, source_start=12.0,
    )
    await media_tools._compose_video_file(
        ffmpeg=shutil.which("ffmpeg"), entity_id="entity", output_name="final/mixed.mp4", workspace_id=None,
        clean_video_abs=str(picture), subtitle_abs="", subtitle_style={}, audio_tracks=[track],
        include_source_audio=False, ducking_config={"enabled": False}, loudness_config={"enabled": False},
        crf=23, preset="ultrafast", total_duration=2.0,
    )

    pcm = subprocess.run([
        "ffmpeg", "-loglevel", "error", "-i", str(tmp_path / "final" / "mixed.mp4"),
        "-ac", "1", "-ar", "48000", "-f", "s16le", "-",
    ], capture_output=True, check=True).stdout
    import array

    samples = array.array("h", pcm)
    onset = next(index for index, value in enumerate(samples) if abs(value) > 3000) / 48000
    assert abs(onset - 0.5) < 0.03


@pytest.mark.asyncio
async def test_timeline_tracks_alias_is_treated_as_audio_tracks(tmp_path, monkeypatch):
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    (audio_dir / "ambience.wav").write_bytes(b"fake")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 5.0, "has_audio": True}

    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)

    tracks = await media_tools._resolve_timeline_audio_tracks(
        ffprobe="/usr/bin/ffprobe",
        entity_root=str(tmp_path),
        entity_id="entity123",
        timeline={
            "tracks": [
                {
                    "id": "visual-01",
                    "type": "video",
                    "path": "clips/clip-01.mp4",
                    "start": 0,
                    "end": 5,
                },
                {
                    "id": "amb-01",
                    "type": "ambience",
                    "path": "audio/ambience.wav",
                    "start": 0,
                    "end": 5,
                    "volume_db": -18,
                },
            ]
        },
        enabled=True,
    )

    assert len(tracks) == 1
    assert tracks[0].track_id == "amb-01"
    assert tracks[0].rel_path == "audio/ambience.wav"
    assert tracks[0].volume_db == -18


@pytest.mark.asyncio
async def test_timeline_audio_track_without_audio_stream_is_unusable(tmp_path, monkeypatch):
    source = tmp_path / "video-only.webm"
    source.write_bytes(b"fake")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 5.0, "has_audio": False}

    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)

    with pytest.raises(ValueError, match="does not contain an audio stream"):
        await media_tools._resolve_timeline_audio_tracks(
            ffprobe="/usr/bin/ffprobe",
            entity_root=str(tmp_path),
            entity_id="entity123",
            timeline={
                "audio_tracks": [
                    {
                        "id": "bad-webm",
                        "type": "narration",
                        "path": "video-only.webm",
                        "start": 0,
                        "end": 5,
                    }
                ]
            },
            enabled=True,
        )


@pytest.mark.asyncio
async def test_timeline_audio_track_accepts_an_interview_video_with_audio(tmp_path, monkeypatch):
    source = tmp_path / "interview-original-sound.mp4"
    source.write_bytes(b"fake")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 42.0, "has_audio": True}

    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)

    tracks = await media_tools._resolve_timeline_audio_tracks(
        ffprobe="/usr/bin/ffprobe",
        entity_root=str(tmp_path),
        entity_id="entity123",
        timeline={"audio_tracks": [{
            "id": "interview-original-sound",
            "type": "dialogue",
            "path": "interview-original-sound.mp4",
            "start": 0,
            "end": 30,
            "source_start": 8,
        }]},
        enabled=True,
    )

    assert [(track.rel_path, track.source_start, track.duration) for track in tracks] == [
        ("interview-original-sound.mp4", 8.0, 30.0),
    ]


@pytest.mark.asyncio
async def test_timeline_audio_track_rejects_unknown_source_extension(tmp_path, monkeypatch):
    source = tmp_path / "interview-notes.txt"
    source.write_text("not a media source", encoding="utf-8")

    async def unexpected_probe(*_args):
        raise AssertionError("unsupported source must be rejected before probing")

    monkeypatch.setattr(media_tools, "_probe_media", unexpected_probe)

    with pytest.raises(ValueError, match="Unsupported timeline audio source extension"):
        await media_tools._resolve_timeline_audio_tracks(
            ffprobe="/usr/bin/ffprobe",
            entity_root=str(tmp_path),
            entity_id="entity123",
            timeline={"audio_tracks": [{
                "id": "notes",
                "type": "dialogue",
                "path": "interview-notes.txt",
                "start": 0,
                "end": 2,
            }]},
            enabled=True,
        )


@pytest.mark.asyncio
async def test_timeline_audio_track_rejects_unsupported_source_field(tmp_path):
    with pytest.raises(ValueError, match="path or fs_path is required"):
        await media_tools._resolve_timeline_audio_tracks(
            ffprobe="/usr/bin/ffprobe",
            entity_root=str(tmp_path),
            entity_id="entity123",
            timeline={
                "audio_tracks": [
                    {"id": "voice", "type": "dialogue", "source": "audio/voice.wav", "start": 0, "duration": 2}
                ]
            },
            enabled=True,
        )


@pytest.mark.asyncio
async def test_compose_video_timeline_registers_include_source_audio(tmp_path, monkeypatch):
    captured: dict = {}
    clean = tmp_path / "clean.mp4"
    clean.write_bytes(b"clean")
    timeline = tmp_path / "timeline.json"
    timeline.write_text(
        json.dumps(
            {
                "delivery": {"clean_picture_master": "clean.mp4"},
                "spec": {"resolution": "1080p", "aspect_ratio": "16:9", "fps": 30},
                "audio_tracks": [],
            }
        ),
        encoding="utf-8",
    )
    final = tmp_path / "final" / "mixed.mp4"

    async def fake_probe_media(_ffprobe, _path):
        return {"duration_seconds": 5.0, "has_audio": True, "width": 1280, "height": 720}

    async def fake_compose_video_file(**kwargs):
        captured["subtitle_style"] = kwargs["subtitle_style"]
        captured["ducking_config"] = kwargs["ducking_config"]
        captured["loudness_config"] = kwargs["loudness_config"]
        final.parent.mkdir(parents=True, exist_ok=True)
        final.write_bytes(b"mixed")
        return str(final), "final/mixed.mp4", "mixed.mp4"

    async def fake_register_merged_video(**kwargs):
        captured.update(kwargs)
        return "doc_123"

    async def fake_create_video_editor_recipe_sidecar(**kwargs):
        captured["sidecar_final_document_id"] = kwargs["final_document_id"]
        captured["sidecar_final_rel_path"] = kwargs["final_rel_path"]
        captured["render_settings"] = kwargs["render_settings"]
        return {
            "document_id": "recipe_123",
            "fs_path": "final/mixed.video-edit.json",
            "kind": "manor.video_edit_recipe",
        }

    async def fake_attach_video_editor_recipe_to_video(**kwargs):
        captured["attached_final_document_id"] = kwargs["final_document_id"]
        captured["attached_recipe_document_id"] = kwargs["editor_recipe"]["document_id"]

    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path))
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe_media)
    monkeypatch.setattr(media_tools, "_compose_video_file", fake_compose_video_file)
    monkeypatch.setattr(media_tools, "_register_merged_video", fake_register_merged_video)
    monkeypatch.setattr(media_tools, "_create_video_editor_recipe_sidecar", fake_create_video_editor_recipe_sidecar)
    monkeypatch.setattr(media_tools, "_attach_video_editor_recipe_to_video", fake_attach_video_editor_recipe_to_video)

    result = json.loads(
        await media_tools._compose_video_timeline_handler(
            entity_id="entity123",
            user_id="user123",
            timeline_path="timeline.json",
            output_name="final/mixed.mp4",
            include_source_audio=True,
        )
    )

    assert result["status"] == "completed"
    assert result["audio_tracks"] == []
    assert result["include_source_audio"] is True
    assert captured["include_source_audio"] is True
    assert captured["subtitle_style"] == {
        "font_size": 35,
        "margin_v": 48,
        "outline": 1,
        "shadow": 0,
        "alignment": 2,
        "max_lines": 2,
    }
    assert captured["operation"] == "compose_video_timeline"
    assert result["editor_recipe_document_id"] == "recipe_123"
    assert result["editor_recipe_path"] == "final/mixed.video-edit.json"
    assert captured["sidecar_final_document_id"] == "doc_123"
    assert captured["sidecar_final_rel_path"] == "final/mixed.mp4"
    assert captured["attached_final_document_id"] == "doc_123"
    assert captured["attached_recipe_document_id"] == "recipe_123"
    assert captured["render_settings"] == {
        "burn_subtitles": False,
        "subtitle_style": captured["subtitle_style"],
        "ducking": captured["ducking_config"],
        "loudness_normalization": captured["loudness_config"],
    }


@pytest.mark.asyncio
async def test_compose_video_timeline_extends_picture_to_narration_duration(
    tmp_path, monkeypatch
):
    captured: dict = {}
    clean = tmp_path / "clean.mp4"
    clean.write_bytes(b"clean")
    narration = tmp_path / "narration.wav"
    narration.write_bytes(b"audio")
    timeline = tmp_path / "timeline.json"
    timeline.write_text(
        json.dumps(
            {
                "delivery": {"clean_picture_master": "clean.mp4"},
                "audio_tracks": [
                    {
                        "id": "narration",
                        "type": "narration",
                        "path": "narration.wav",
                        "start": 0,
                        "end_source": "probe_duration",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    final = tmp_path / "final" / "mixed.mp4"

    async def fake_probe_media(_ffprobe, path):
        if path == str(clean):
            return {"duration_seconds": 5.0, "has_audio": False}
        assert path == str(narration)
        return {"duration_seconds": 8.0, "has_audio": True}

    async def fake_compose_video_file(**kwargs):
        captured.update(kwargs)
        final.parent.mkdir(parents=True, exist_ok=True)
        final.write_bytes(b"mixed")
        return str(final), "final/mixed.mp4", "mixed.mp4"

    async def fake_register_merged_video(**_kwargs):
        return "doc_123"

    async def fake_create_video_editor_recipe_sidecar(**_kwargs):
        return {"document_id": "recipe_123", "fs_path": "final/mixed.video-edit.json"}

    async def fake_attach_video_editor_recipe_to_video(**_kwargs):
        return None

    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path)
    )
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe_media)
    monkeypatch.setattr(media_tools, "_compose_video_file", fake_compose_video_file)
    monkeypatch.setattr(media_tools, "_register_merged_video", fake_register_merged_video)
    monkeypatch.setattr(
        media_tools,
        "_create_video_editor_recipe_sidecar",
        fake_create_video_editor_recipe_sidecar,
    )
    monkeypatch.setattr(
        media_tools,
        "_attach_video_editor_recipe_to_video",
        fake_attach_video_editor_recipe_to_video,
    )

    result = json.loads(
        await media_tools._compose_video_timeline_handler(
            entity_id="entity123",
            user_id="user123",
            timeline_path="timeline.json",
            output_name="final/mixed.mp4",
            require_audio=True,
        )
    )

    assert result["status"] == "completed"
    assert result["duration_seconds"] == 8.0
    assert captured["clean_video_duration"] == 5.0
    assert captured["total_duration"] == 8.0


@pytest.mark.asyncio
async def test_compose_video_timeline_rejects_missing_required_audio_before_composition(
    tmp_path, monkeypatch
):
    clean = tmp_path / "clean.mp4"
    clean.write_bytes(b"clean")
    timeline = tmp_path / "timeline.json"
    timeline.write_text(
        json.dumps(
            {
                "delivery": {"clean_picture_master": "clean.mp4"},
                "audio_tracks": [],
            }
        ),
        encoding="utf-8",
    )
    final = tmp_path / "final" / "mixed.mp4"
    compose_called = False

    async def fake_probe_media(_ffprobe, _path):
        return {"duration_seconds": 5.0, "has_audio": False}

    async def fake_compose_video_file(**_kwargs):
        nonlocal compose_called
        compose_called = True
        raise AssertionError("composition must not run without required timeline audio")

    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path))
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe_media)
    monkeypatch.setattr(media_tools, "_compose_video_file", fake_compose_video_file)

    result = json.loads(
        await media_tools._compose_video_timeline_handler(
            entity_id="entity123",
            timeline_path="timeline.json",
            output_name="final/mixed.mp4",
            require_audio=True,
        )
    )

    assert result["status"] == "error"
    assert result["code"] == "audio_track_missing"
    assert compose_called is False
    assert not final.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_case",
    ["missing_file", "unsupported_extension", "invalid_timing", "no_audio_stream"],
)
@pytest.mark.parametrize(
    ("require_audio", "expected_code"),
    [(True, "audio_track_missing"), (False, "compose_failed")],
)
async def test_compose_video_timeline_maps_audio_resolution_failures_by_mode(
    tmp_path, monkeypatch, failure_case, require_audio, expected_code
):
    clean = tmp_path / "clean.mp4"
    clean.write_bytes(b"clean")
    source_name = {
        "missing_file": "missing.wav",
        "unsupported_extension": "audio.txt",
        "invalid_timing": "audio.wav",
        "no_audio_stream": "video-only.webm",
    }[failure_case]
    source = tmp_path / source_name
    if failure_case != "missing_file":
        source.write_bytes(b"fake")

    timeline = tmp_path / "timeline.json"
    timeline.write_text(
        json.dumps(
            {
                "delivery": {"clean_picture_master": "clean.mp4"},
                "audio_tracks": [
                    {
                        "id": "track-1",
                        "type": "narration",
                        "path": source_name,
                        "start": 5 if failure_case == "invalid_timing" else 0,
                        "end": 4 if failure_case == "invalid_timing" else 5,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    final = tmp_path / "final" / "mixed.mp4"
    compose_called = False
    register_called = False

    async def fake_probe_media(_ffprobe, path):
        return {
            "duration_seconds": 5.0,
            "has_audio": not path.endswith("video-only.webm"),
        }

    async def fake_compose_video_file(**_kwargs):
        nonlocal compose_called
        compose_called = True
        raise AssertionError("composition must not run after audio resolution failure")

    async def fake_register_merged_video(**_kwargs):
        nonlocal register_called
        register_called = True
        raise AssertionError("registration must not run after audio resolution failure")

    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path))
    monkeypatch.setattr(media_tools, "_probe_media", fake_probe_media)
    monkeypatch.setattr(media_tools, "_compose_video_file", fake_compose_video_file)
    monkeypatch.setattr(media_tools, "_register_merged_video", fake_register_merged_video)

    result = json.loads(
        await media_tools._compose_video_timeline_handler(
            entity_id="entity123",
            timeline_path="timeline.json",
            output_name="final/mixed.mp4",
            require_audio=require_audio,
        )
    )

    assert result["status"] == "error"
    assert result["code"] == expected_code
    assert compose_called is False
    assert register_called is False
    assert not final.exists()


@pytest.mark.parametrize("ducking_enabled", [False, True])
def test_video_editor_recipe_payload_preserves_ai_composition_layers(ducking_enabled):
    render_settings = {
        "burn_subtitles": True,
        "subtitle_style": {"font_name": "Arial", "font_size": 44, "margin_v": 180},
        "ducking": {"enabled": ducking_enabled, "target_types": ["ambience"]},
        "loudness_normalization": {"enabled": False},
    }
    payload = media_tools._build_video_editor_recipe_payload(
        entity_id="entity123",
        timeline={
            "duration": 8,
            "spec": {"resolution": "1080p", "aspect_ratio": "9:16"},
            "clips": [
                {
                    "id": "shot-01",
                    "title": "Hero reveal",
                    "path": "project/clips/shot-01.mp4",
                    "start": 0,
                    "end": 3.5,
                    "camera": "slow push-in",
                    "action": "The desktop robot wakes and turns toward camera.",
                    "dialogue": "Good morning.",
                    "video_prompt": "Approved reference-driven motion prompt.",
                },
                {
                    "id": "shot-02",
                    "title": "Product orbit",
                    "path": "project/clips/shot-02.mp4",
                    "start": 3.5,
                    "end": 8,
                    "camera": "macro orbit",
                    "action": "The robot follows the user's hand gesture.",
                },
            ],
            "audio_tracks": [
                {
                    "id": "dlg-001",
                    "type": "dialogue",
                    "path": "project/audio/dialogue/dlg-001.wav",
                    "start": 1,
                    "end": 2.2,
                    "character": "Robot",
                    "text": "Good morning.",
                    "voice_direction": "warm, concise",
                    "volume_db": -4,
                },
                {
                    "id": "amb-001",
                    "type": "ambience",
                    "path": "project/audio/ambience/desk-room.wav",
                    "start": 0,
                    "end": 8,
                    "prompt": "quiet premium desk room tone",
                    "volume_db": -22,
                    "loop": True,
                },
            ],
            "subtitle_cues": [
                {
                    "id": "dlg-001",
                    "type": "dialogue",
                    "speaker": "Robot",
                    "text": "Good morning.",
                    "start": 1,
                    "end": 2.2,
                }
            ],
        },
        timeline_path="project/06-Timeline.json",
        clean_video_path="project/final/clean-picture-master.mp4",
        final_document_id="final_doc",
        final_filename="final-subtitled.mp4",
        final_rel_path="project/final/final-subtitled.mp4",
        final_file_size=1234,
        total_duration=8,
        media_info={"width": 1080, "height": 1920, "has_audio": True},
        audio_tracks=[
            media_tools.TimelineAudioTrack(
                track_id="dlg-001",
                track_type="dialogue",
                rel_path="project/audio/dialogue/dlg-001.wav",
                abs_path="/tmp/dlg-001.wav",
                start=1,
                end=2.2,
                volume_db=-4,
                loop=False,
                fade_in=0,
                fade_out=0,
                duration=1.2,
            ),
            media_tools.TimelineAudioTrack(
                track_id="amb-001",
                track_type="ambience",
                rel_path="project/audio/ambience/desk-room.wav",
                abs_path="/tmp/desk-room.wav",
                start=0,
                end=8,
                volume_db=-22,
                loop=True,
                fade_in=0.5,
                fade_out=0.5,
                duration=8,
            ),
        ],
        subtitle_path="project/subtitles/final.srt",
        subtitle_abs_path="",
        documents_by_path={
            "project/clips/shot-01.mp4": {
                "document_id": "clip_doc_1",
                "name": "shot-01.mp4",
                "mime_type": "video/mp4",
            },
            "project/clips/shot-02.mp4": {
                "document_id": "clip_doc_2",
                "name": "shot-02.mp4",
                "mime_type": "video/mp4",
            },
            "project/audio/dialogue/dlg-001.wav": {
                "document_id": "audio_doc_1",
                "name": "dlg-001.wav",
                "mime_type": "audio/wav",
            },
            "project/audio/ambience/desk-room.wav": {
                "document_id": "audio_doc_2",
                "name": "desk-room.wav",
                "mime_type": "audio/wav",
            },
        },
        crf=18,
        preset="veryfast",
        include_source_audio=False,
        render_settings=render_settings,
    )

    assert payload["kind"] == "manor.video_edit_recipe"
    assert payload["source_document"]["id"] == "final_doc"
    assert payload["source_document"]["fs_path"] == "project/final/final-subtitled.mp4"
    assert payload["canvas"] == {"width": 1080, "height": 1920}
    assert payload["timeline"]["duration"] == 8
    assert payload["timeline"]["clips"][0]["assetDocumentId"] == "clip_doc_1"
    assert payload["timeline"]["clips"][0]["sourceEnd"] == 3.5
    assert all(clip["muted"] for clip in payload["timeline"]["clips"])
    assert payload["timeline"]["shots"][0]["camera"] == "slow push-in"
    assert payload["timeline"]["captions"][0]["text"] == "Good morning."
    assert payload["timeline"]["audio_cues"][0]["assetDocumentId"] == "audio_doc_1"
    assert payload["timeline"]["audio_cues"][1]["type"] == "ambience"
    assert payload["timeline"]["audio_cues"][0]["duckUnderDialogue"] is False
    assert payload["timeline"]["audio_cues"][1]["duckUnderDialogue"] is ducking_enabled
    assert payload["generation"]["render_settings"] == render_settings
    assert payload["ai_composition"]["clip_count"] == 2
    assert "source_timeline" in payload


def test_video_editor_recipe_preserves_trimmed_asset_duration_and_canvas_size():
    clips = media_tools._editor_recipe_clips(
        entity_id="entity123",
        timeline={
            "clips": [
                {
                    "shot_id": "tea-detail",
                    "path": "project/tea-detail.mp4",
                    "start": 16.7,
                    "end": 18.7,
                    "sourceStart": 0.7,
                    "sourceDuration": 2.0,
                }
            ]
        },
        duration=30,
        documents_by_path={
            "project/tea-detail.mp4": {
                "document_id": "tea_detail_doc",
                "name": "tea-detail.mp4",
            }
        },
    )

    assert clips[0]["sourceStart"] == 0.7
    assert clips[0]["sourceEnd"] == 2.7
    assert clips[0]["assetDuration"] >= clips[0]["sourceEnd"]
    assert clips[0]["muted"] is False
    assert media_tools._editor_canvas_size(
        {"width": 720, "height": 1280, "aspect_ratio": "9:16"},
        {"duration_seconds": 30, "has_audio": True},
    ) == (720, 1280)


def test_video_editor_recipe_preserves_timeline_caption_layout():
    captions = media_tools._editor_recipe_captions(
        timeline={
            "captions": [
                {
                    "id": "brand",
                    "type": "narration",
                    "style": "subtitle",
                    "text": "OLOSO · 智能茶饮\n为每一桌添上新鲜灵感。",
                    "start": 0,
                    "end": 5,
                    "x": 50,
                    "y": 94,
                    "size": 30,
                    "color": "#d9ff54",
                    "backgroundOpacity": 0,
                    "maxWidth": 90,
                }
            ]
        },
        subtitle_path="",
        subtitle_abs_path="",
        audio_tracks=[],
        duration=5,
    )

    assert len(captions) == 1
    assert captions[0]["text"] == "OLOSO · 智能茶饮\n为每一桌添上新鲜灵感。"
    assert captions[0]["style"] == "subtitle"
    assert captions[0]["y"] == 94
    assert captions[0]["backgroundOpacity"] == 0
    assert captions[0]["maxWidth"] == 90


@pytest.mark.asyncio
async def test_collect_subtitle_cues_derives_end_from_audio_duration(tmp_path, monkeypatch):
    audio = tmp_path / "line-01.mp3"
    audio.write_bytes(b"fake")

    async def fake_probe(_ffprobe, _path):
        return {"duration_seconds": 2.4}

    monkeypatch.setattr(media_tools, "_probe_media", fake_probe)

    cues = await media_tools._collect_subtitle_cues(
        ffprobe="/usr/bin/ffprobe",
        entity_root=str(tmp_path),
        entity_id="entity123",
        timeline={
            "audio_tracks": [
                {
                    "type": "dialogue",
                    "path": "line-01.mp3",
                    "start": 5,
                    "text": "Derived from audio duration",
                }
            ]
        },
        cue_payloads=[],
        track_types={"dialogue"},
    )

    assert len(cues) == 1
    assert cues[0].start == 5
    assert cues[0].end == 7.4
    assert cues[0].estimated is False


@pytest.mark.asyncio
async def test_wait_media_jobs_requires_job_ids():
    payload = json.loads(await media_tools._wait_media_jobs_handler(entity_id="entity123"))
    assert payload["status"] == "error"
    assert "job_ids" in payload["error"]


@pytest.mark.asyncio
async def test_wait_media_jobs_timeout_is_recoverable_pending(monkeypatch):
    job = SimpleNamespace(
        id="job_pending",
        kind="video",
        status="processing",
        params={"duration": 6, "resolution": "720p"},
        duration_seconds=6,
    )

    async def fake_load_media_jobs(_entity_id, _ids):
        return [job], []

    async def fake_jobs_to_payload(_entity_id, _jobs):
        return [
            {
                "job_id": "job_pending",
                "kind": "video",
                "status": "processing",
            }
        ]

    monkeypatch.setattr(media_tools, "_load_media_jobs", fake_load_media_jobs)
    monkeypatch.setattr(media_tools, "_jobs_to_payload", fake_jobs_to_payload)

    payload = json.loads(
        await media_tools._wait_media_jobs_handler(
            entity_id="entity123",
            job_ids=["job_pending"],
            timeout_seconds=0,
        )
    )

    assert payload["status"] == "pending"
    assert payload["timed_out"] is True
    assert payload["pending_job_ids"] == ["job_pending"]


@pytest.mark.asyncio
async def test_wait_media_jobs_missing_id_does_not_fail_active_jobs(monkeypatch):
    job = SimpleNamespace(
        id="job_processing",
        kind="video",
        status="processing",
        params={"duration": 6, "resolution": "720p"},
        duration_seconds=6,
    )

    async def fake_load_media_jobs(_entity_id, _ids):
        return [job], ["job_missing"]

    async def fake_jobs_to_payload(_entity_id, _jobs):
        return [
            {
                "job_id": "job_processing",
                "kind": "video",
                "status": "processing",
            }
        ]

    monkeypatch.setattr(media_tools, "_load_media_jobs", fake_load_media_jobs)
    monkeypatch.setattr(media_tools, "_jobs_to_payload", fake_jobs_to_payload)

    payload = json.loads(
        await media_tools._wait_media_jobs_handler(
            entity_id="entity123",
            job_ids=["job_processing", "job_missing"],
            timeout_seconds=0,
        )
    )

    assert payload["status"] == "pending"
    assert payload["missing_job_ids"] == ["job_missing"]
    assert payload["pending_job_ids"] == ["job_processing"]


@pytest.mark.asyncio
async def test_wait_media_jobs_missing_id_does_not_hide_completed_jobs(monkeypatch):
    job = SimpleNamespace(
        id="job_completed",
        kind="video",
        status="completed",
        params={"duration": 6, "resolution": "720p"},
        duration_seconds=6,
    )

    async def fake_load_media_jobs(_entity_id, _ids):
        return [job], ["job_missing"]

    async def fake_jobs_to_payload(_entity_id, _jobs):
        return [
            {
                "job_id": "job_completed",
                "kind": "video",
                "status": "completed",
            }
        ]

    monkeypatch.setattr(media_tools, "_load_media_jobs", fake_load_media_jobs)
    monkeypatch.setattr(media_tools, "_jobs_to_payload", fake_jobs_to_payload)

    payload = json.loads(
        await media_tools._wait_media_jobs_handler(
            entity_id="entity123",
            job_ids=["job_completed", "job_missing"],
        )
    )

    assert payload["status"] == "completed"
    assert payload["missing_job_ids"] == ["job_missing"]
    assert payload["completed_count"] == 1
    assert payload["total_count"] == 2


@pytest.mark.asyncio
async def test_merge_videos_requires_ffmpeg(monkeypatch):
    monkeypatch.setattr(media_tools.shutil, "which", lambda _name: None)

    payload = json.loads(
        await media_tools._merge_videos_handler(
            entity_id="entity123",
            paths=["project/clips/scene-01.mp4", "project/clips/scene-02.mp4"],
            output_name="project/final/full.mp4",
        )
    )

    assert payload["status"] == "error"
    assert payload["code"] == "ffmpeg_missing"


@pytest.mark.asyncio
async def test_probe_media_uses_packet_timestamps_when_container_duration_is_missing(monkeypatch):
    calls: list[list[str]] = []

    async def fake_run_process(args, **_kwargs):
        calls.append(args)
        if "format=duration" in args:
            return json.dumps({"streams": [{"codec_type": "video"}], "format": {}}), ""
        return "17.984000,0.001000\n18.018000,0.001000\n", ""

    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)

    result = await media_tools._probe_media("/usr/bin/ffprobe", "/tmp/chrome-recording.webm")

    assert result == {"duration_seconds": pytest.approx(18.019), "has_audio": False}
    assert len(calls) == 2
    assert "packet=pts_time,duration_time" in calls[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("pass_fds", [(), (3,)])
async def test_probe_media_report_normalizes_container_video_and_audio(monkeypatch, pass_fds):
    async def fake_run_process(args, **_kwargs):
        assert _kwargs.get("pass_fds", ()) == pass_fds
        assert ("-protocol_whitelist" in args) == bool(pass_fds)
        assert "stream=index,codec_type,codec_name,width,height,pix_fmt,r_frame_rate,avg_frame_rate,display_aspect_ratio,sample_rate,channels,channel_layout,duration" in args
        return json.dumps({
            "format": {
                "duration": "90.125",
                "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
                "bit_rate": "4200000",
                "size": "47328750",
            },
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "pix_fmt": "yuv420p",
                    "r_frame_rate": "60000/1001",
                    "avg_frame_rate": "60000/1001",
                    "display_aspect_ratio": "16:9",
                    "duration": "90.125",
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "sample_rate": "48000",
                    "channels": 2,
                    "channel_layout": "stereo",
                    "duration": "90.101",
                },
            ],
        }), ""

    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)

    report = await media_tools._probe_media_report("/usr/bin/ffprobe", "/tmp/final.mp4", pass_fds=pass_fds)

    assert report == {
        "decodable": True,
        "duration_seconds": 90.125,
        "format_names": ["mov", "mp4", "m4a", "3gp", "3g2", "mj2"],
        "bit_rate": 4200000,
        "size_bytes": 47328750,
        "has_video": True,
        "has_audio": True,
        "video_stream": {
            "index": 0,
            "codec": "h264",
            "width": 1920,
            "height": 1080,
            "pixel_format": "yuv420p",
            "frame_rate": pytest.approx(59.94006),
            "average_frame_rate": pytest.approx(59.94006),
            "display_aspect_ratio": "16:9",
            "duration_seconds": 90.125,
        },
        "audio_stream": {
            "index": 1,
            "codec": "aac",
            "sample_rate": 48000,
            "channels": 2,
            "channel_layout": "stereo",
            "duration_seconds": 90.101,
        },
        "streams": [
            {"index": 0, "codec_type": "video", "codec": "h264"},
            {"index": 1, "codec_type": "audio", "codec": "aac"},
        ],
    }


@pytest.mark.asyncio
async def test_probe_media_report_rejects_invalid_json_and_missing_media_streams(monkeypatch):
    async def invalid_json(*_args, **_kwargs):
        return "not-json", ""

    monkeypatch.setattr(media_tools, "_run_process", invalid_json)
    with pytest.raises(RuntimeError, match="invalid JSON"):
        await media_tools._probe_media_report("/usr/bin/ffprobe", "/tmp/broken.mp4")

    async def no_media(*_args, **_kwargs):
        return json.dumps({"format": {"duration": "1"}, "streams": []}), ""

    monkeypatch.setattr(media_tools, "_run_process", no_media)
    with pytest.raises(RuntimeError, match="no audio or video streams"):
        await media_tools._probe_media_report("/usr/bin/ffprobe", "/tmp/empty.bin")


@pytest.mark.asyncio
async def test_probe_media_handler_resolves_entity_file(monkeypatch, tmp_path):
    source = tmp_path / "project" / "final.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"media")

    async def fake_report(ffprobe, path):
        assert ffprobe == "/usr/bin/ffprobe"
        assert path == str(source)
        return {"decodable": True, "duration_seconds": 3.0, "has_video": True, "has_audio": True}

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", fake_report)

    result = json.loads(await media_tools._probe_media_handler(
        entity_id="entity-1",
        input_path="project/final.mp4",
    ))

    assert result["status"] == "completed"
    assert result["fs_path"] == "project/final.mp4"
    assert result["report"]["decodable"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {},
    {"input_path": "audio.wav", "document_id": "document-1"},
])
async def test_probe_media_handler_requires_exactly_one_source(arguments):
    result = json.loads(await media_tools._probe_media_handler(
        entity_id="entity-1",
        **arguments,
    ))

    assert result["status"] == "error"
    assert result["error"].startswith("Both" if arguments else "Neither")


@pytest.mark.asyncio
async def test_probe_media_runtime_actor_must_have_source_read_access(
    monkeypatch,
    tmp_path,
):
    source = tmp_path / "private" / "final.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"media")

    async def deny_read(**kwargs):
        assert kwargs["entity_id"] == "entity-1"
        assert kwargs["user_id"] == "user-1"
        assert kwargs["workspace_id"] == "workspace-1"
        assert kwargs["paths"] == ["private/final.mp4"]
        return json.dumps({"error": "file_permission_denied"})

    async def forbidden_report(*_args, **_kwargs):
        raise AssertionError("unauthorized media bytes reached ffprobe")

    async def fake_workspace_base_dir(**_kwargs):
        return ""

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        media_tools,
        "_workspace_media_base_dir",
        fake_workspace_base_dir,
    )
    monkeypatch.setattr(media_tools, "runtime_guard_file_read_access", deny_read)
    monkeypatch.setattr(media_tools, "_probe_media_report", forbidden_report)

    result = json.loads(await media_tools._probe_media_handler(
        entity_id="entity-1",
        input_path="private/final.mp4",
        workspace_id="workspace-1",
        _user_id_from_context="user-1",
    ))

    assert result["status"] == "error"
    assert "access denied" in result["error"].lower()


@pytest.mark.asyncio
async def test_nested_media_handler_cannot_drop_runtime_source_acl(
    monkeypatch,
    tmp_path,
):
    source = tmp_path / "private" / "nested.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"media")
    guarded_paths = []

    async def deny_read(**kwargs):
        guarded_paths.extend(kwargs["paths"])
        return json.dumps({"error": "file_permission_denied"})

    @media_tools._with_media_file_access
    async def inner(*, entity_id: str = "", **_kwargs):
        return await media_tools._resolve_entity_file(
            str(tmp_path),
            "private/nested.mp4",
        )

    @media_tools._with_media_file_access
    async def outer(*, entity_id: str = "", **_kwargs):
        return await inner(entity_id=entity_id)

    monkeypatch.setattr(media_tools, "runtime_guard_file_read_access", deny_read)

    with pytest.raises(ValueError, match="access denied"):
        await outer(
            entity_id="entity-1",
            _user_id_from_context="user-1",
        )

    assert guarded_paths == ["private/nested.mp4"]


@pytest.mark.asyncio
async def test_still_to_video_renders_and_registers_h264_scene(monkeypatch, tmp_path):
    source = tmp_path / "project" / "still.png"
    output = tmp_path / "project" / "scene.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"\x89PNG\r\n\x1a\n")
    captured = {}

    async def fake_target(**kwargs):
        assert kwargs["output_name"] == "project/scene.mp4"
        return SimpleNamespace(
            abs_dir=str(output.parent),
            abs_path=str(output),
            rel_path="project/scene.mp4",
            filename="scene.mp4",
        )

    async def fake_run_process(args, **_kwargs):
        captured["args"] = args
        rendered = Path(args[-1])
        rendered.parent.mkdir(parents=True, exist_ok=True)
        rendered.write_bytes(b"video")
        return "", ""

    def fake_commit(_entity_id, rel_path, source_path, **_kwargs):
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(source_path).read_bytes())
        return str(target)

    async def fake_register(**kwargs):
        captured["generation"] = kwargs["generation"]
        assert kwargs["artifact_role"] == "video"
        return "doc-scene"

    async def fake_bind(**kwargs):
        captured["bound_document_id"] = kwargs["document_id"]

    async def fake_workspace_media_base_dir(**_kwargs):
        return ""

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(
        media_tools,
        "_workspace_media_base_dir",
        fake_workspace_media_base_dir,
    )
    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)
    monkeypatch.setattr(media_tools, "runtime_copy_entity_file_atomic", fake_commit)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(await media_tools._still_to_video_handler(
        entity_id="entity-1",
        user_id="user-1",
        workspace_id="workspace-1",
        input_path="project/still.png",
        output_name="project/scene.mp4",
        duration_seconds=4.5,
        resolution="1080p",
        aspect_ratio="16:9",
        fps=30,
        _workflow_run_id_from_context="run-1",
        _workflow_scene_id_from_context="S11",
    ))

    args = captured["args"]
    # A Workflow's clip names its run and unit on its receipt, so the run counts it as made.
    assert captured["generation"]["workflow_run_id"] == "run-1"
    assert captured["generation"]["unit_id"] == "S11"
    assert args[:5] == ["/usr/bin/ffmpeg", "-y", "-loop", "1", "-i"]
    assert "scale=1920:1080:force_original_aspect_ratio=decrease" in args[args.index("-vf") + 1]
    assert args[args.index("-t") + 1] == "4.500"
    assert args[args.index("-r") + 1] == "30"
    assert args[args.index("-c:v") + 1] == "libx264"
    assert args[args.index("-pix_fmt") + 1] == "yuv420p"
    assert args[args.index("-movflags") + 1] == "+faststart"
    assert result["status"] == "completed"
    assert result["document_id"] == "doc-scene"
    assert result["fs_path"] == "project/scene.mp4"
    assert result["width"] == 1920
    assert result["height"] == 1080
    assert captured["generation"]["duration_seconds"] == 4.5
    assert captured["bound_document_id"] == "doc-scene"


def _ffmpeg_burns_text() -> bool:
    """Whether the ffmpeg on PATH can burn subtitles (libass), tried on one tiny frame."""
    import tempfile

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        return False
    with tempfile.TemporaryDirectory() as folder:
        subtitles = Path(folder) / "probe.srt"
        subtitles.write_text("1\n00:00:00,000 --> 00:00:01,000\nx\n", encoding="utf-8")
        try:
            probe = subprocess.run(
                [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:d=0.1", "-vf", f"subtitles={subtitles}",
                 "-f", "null", "-"], capture_output=True, check=False)
        except OSError:
            # A broken binary on PATH (wrong CPU architecture) is missing capability, not a collection error.
            return False
        return probe.returncode == 0


@pytest.mark.asyncio
@pytest.mark.skipif(not _ffmpeg_burns_text(), reason="needs ffmpeg with libass")
async def test_still_to_video_renders_a_titled_intro_that_moves_in(monkeypatch, tmp_path):
    """A series intro: the key visual, moving in slowly, with the series title fading in."""
    from PIL import Image

    source = tmp_path / "project" / "key-art.png"
    source.parent.mkdir(parents=True)
    Image.new("RGB", (640, 640), (180, 150, 110)).save(source)
    captured: dict = {}

    async def fake_target(**_kwargs):
        return SimpleNamespace(abs_dir=str(tmp_path / "out"), abs_path=str(tmp_path / "out" / "intro.mp4"),
                               rel_path="out/intro.mp4", filename="intro.mp4")

    def fake_commit(_entity_id, rel_path, source_path, **_kwargs):
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(source_path).read_bytes())

    async def fake_register(**kwargs):
        captured["generation"] = kwargs["generation"]
        return "doc-intro"

    async def no_base(**_kwargs):
        return ""

    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path))
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", no_base)
    monkeypatch.setattr(media_tools, "runtime_copy_entity_file_atomic", fake_commit)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", AsyncMock())

    result = json.loads(await media_tools._still_to_video_handler(
        entity_id="entity-1", user_id="user-1", workspace_id="workspace-1", input_path="project/key-art.png",
        output_name="out/intro.mp4", duration_seconds=2, resolution="480p", aspect_ratio="9:16",
        motion="push_in", title="鬼吹灯 · 寻龙诀", fade_seconds=0.4,
    ))

    assert result["status"] == "completed", result
    report = await media_tools._probe_media_report(shutil.which("ffprobe"), str(tmp_path / "out" / "intro.mp4"))
    assert abs(report["duration_seconds"] - 2.0) < 0.15
    assert (report["video_stream"]["width"], report["video_stream"]["height"]) == (480, 854)
    assert {key: captured["generation"][key] for key in ("motion", "title", "fade_seconds")} == {
        "motion": "push_in", "title": "鬼吹灯 · 寻龙诀", "fade_seconds": 0.4}
    assert "鬼吹灯 · 寻龙诀" in media_tools._still_title_ass("鬼吹灯 · 寻龙诀", 2, width=480, height=854)


@pytest.mark.asyncio
async def test_still_to_video_rejects_non_image_input(monkeypatch, tmp_path):
    source = tmp_path / "project" / "notes.txt"
    source.parent.mkdir(parents=True)
    source.write_text("not an image", encoding="utf-8")
    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")

    result = json.loads(await media_tools._still_to_video_handler(
        entity_id="entity-1",
        input_path="project/notes.txt",
        output_name="project/scene.mp4",
    ))

    assert result["status"] == "error"
    assert result["code"] == "still_to_video_failed"
    assert "Unsupported image extension" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("recording", [
    {"duration_ms": 3000},
    {"duration_ms": 3000, "demo_events": []},
])
async def test_apply_demo_effects_without_an_action_log_renders_nothing(db_session, monkeypatch, recording):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    import packages.core.database as database
    from packages.core.media import demo_render
    from packages.core.models.base import generate_ulid
    from packages.core.models.document import Document
    from packages.core.models.user import Entity

    entity = Entity(id=generate_ulid(), name="Demo entity", slug=f"demo-{generate_ulid().lower()}")
    db_session.add(entity)
    await db_session.flush()
    document = Document(
        id=generate_ulid(), entity_id=entity.id, name="signup.webm", fs_path="recordings/signup.webm",
        file_size=10, file_type="webm", mime_type="video/webm", source="chrome_recording",
        metadata_={"recording": recording},
    )
    db_session.add(document)
    await db_session.commit()
    monkeypatch.setattr(database, "async_session", async_sessionmaker(db_session.bind, expire_on_commit=False))

    def must_not_run(*_args, **_kwargs):
        raise AssertionError("a recording without an action log must not be rendered or registered")

    monkeypatch.setattr(demo_render, "render_demo_clip", must_not_run)
    monkeypatch.setattr(media_tools, "_register_file_artifact", must_not_run)

    result = json.loads(await media_tools._apply_demo_effects_handler(
        entity_id=entity.id, user_id="user-1", document_id=document.id,
    ))

    assert result["status"] == "skipped"
    assert result["reason"] == "no_action_log"


@pytest.mark.asyncio
@pytest.mark.media_integration
async def test_apply_demo_effects_renders_the_recording_it_is_given_and_registers_the_clip(
    db_session, monkeypatch, tmp_path,
):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    import packages.core.database as database
    from packages.core.config import get_settings
    from packages.core.models.base import generate_ulid
    from packages.core.models.document import Document
    from packages.core.models.user import Entity, User, UserMembership

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg and ffprobe are required for the demo effects lane")
    settings = get_settings()
    monkeypatch.setattr(settings, "MANOR_FS_ENABLED", True)
    monkeypatch.setattr(settings, "MANOR_FS_ROOT", str(tmp_path))
    monkeypatch.setattr(database, "async_session", async_sessionmaker(db_session.bind, expire_on_commit=False))

    entity = Entity(id=generate_ulid(), name="Demo entity", slug=f"demo-{generate_ulid().lower()}")
    owner = User(
        id=generate_ulid(), entity_id=entity.id, email=f"demo-owner-{generate_ulid()}@test.example",
        password_hash="unused", role="member", status="active",
    )
    db_session.add_all([entity, owner])
    await db_session.flush()
    db_session.add(UserMembership(user_id=owner.id, entity_id=entity.id, role="member", status="active", is_primary=True))
    source_path = "recordings/signup.mp4"
    source = tmp_path / entity.id / source_path
    source.parent.mkdir(parents=True)
    subprocess.run([
        ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=30:duration=3",
        "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source),
    ], check=True, capture_output=True)
    recording = Document(
        id=generate_ulid(), entity_id=entity.id, name="signup.mp4", fs_path=source_path,
        file_size=source.stat().st_size, file_type="mp4", mime_type="video/mp4", source="chrome_recording",
        visibility="private", owner_id=owner.id,
        metadata_={"recording": {"duration_ms": 3000, "demo_events": [
            {"t_ms": 300, "kind": "click", "rect": {"x": 100, "y": 80, "w": 120, "h": 40}, "label": "Save"},
            {"t_ms": 2700, "kind": "type", "rect": {"x": 400, "y": 300, "w": 300, "h": 30}},
        ]}},
    )
    db_session.add(recording)
    await db_session.commit()

    registered: dict = {}

    async def fake_register(**kwargs):
        registered.update(kwargs)
        return "doc-demo-effects"

    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", AsyncMock())

    result = json.loads(await media_tools._apply_demo_effects_handler(
        entity_id=entity.id, user_id=owner.id, document_id=recording.id,
        output_name="product-video/production/scenes/RS-001-demo",
    ))

    assert result["status"] == "completed", result
    assert result["document_id"] == "doc-demo-effects"
    # The shared media naming lowercases generated file names.
    assert result["fs_path"] == "product-video/production/scenes/rs-001-demo.mp4"
    assert registered["generation"]["source_document_id"] == recording.id
    assert result["plan"]["sfx_cues"] == {"click": 1, "key": 1}
    assert result["plan"]["callouts"] == 1
    rendered = await media_tools._probe_media_report(ffprobe, str(tmp_path / entity.id / result["fs_path"]))
    assert (rendered["video_stream"]["width"], rendered["video_stream"]["height"]) == (1920, 1080)
    assert abs(rendered["duration_seconds"] - result["plan"]["output_duration_ms"] / 1000) < 0.15
    assert rendered["has_audio"] is True


def test_frame_sample_times_merge_explicit_boundaries_intervals_and_end_frame():
    samples = media_tools._frame_sample_times(
        duration_seconds=20,
        timestamps=[3, 3.0004, 25, -1],
        scene_boundaries=[7],
        interval_seconds=5,
        max_samples=24,
    )

    assert samples == [0.0, 3.0, 5.0, 7.0, 10.0, 15.0, 19.9]


def test_frame_sample_times_keep_requested_moments_when_capped():
    # A single closing frame (a clip hand-off) must not come back as frame 0.
    assert media_tools._frame_sample_times(
        duration_seconds=10, timestamps=[9.9], scene_boundaries=[], interval_seconds=10, max_samples=1,
    ) == [9.9]
    samples = media_tools._frame_sample_times(
        duration_seconds=100, timestamps=[42, 77], scene_boundaries=[], interval_seconds=5, max_samples=4,
    )
    assert len(samples) == 4 and {42.0, 77.0} <= set(samples) and samples == sorted(samples)
    # A 30 fps clip's requested closing frame must not be clamped 100 ms early.
    assert media_tools._frame_sample_times(
        duration_seconds=27.3, timestamps=[818 / 30], scene_boundaries=[],
        interval_seconds=10, max_samples=1, frame_rate=30,
    ) == [27.266666]
    assert media_tools._frame_sample_times(
        duration_seconds=5, timestamps=[4.999], scene_boundaries=[],
        interval_seconds=10, max_samples=1, frame_rate=24,
    ) == [4.958333]
    # 2026-11-12 prod: a shot's last frame asked for as 5.167 s (30 fps, cut at
    # 5.2 s) came back as the next shot's first frame. A requested moment is
    # the frame on screen then; the cut itself still returns the new shot.
    assert media_tools._frame_sample_times(
        duration_seconds=36, timestamps=[5.167, 5.2, 5.19999], scene_boundaries=[],
        interval_seconds=3600, max_samples=2, frame_rate=30,
    ) == [5.166666, 5.2]


def test_frame_sample_times_preserve_first_last_and_cap():
    samples = media_tools._frame_sample_times(
        duration_seconds=100,
        timestamps=[],
        scene_boundaries=[],
        interval_seconds=5,
        max_samples=4,
    )

    assert len(samples) == 4
    assert samples[0] == 0.0
    assert samples[-1] == 99.9
    assert samples == sorted(samples)


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_upload", [False, True])
async def test_render_frame_samples_registers_ordered_durable_frames(monkeypatch, tmp_path, chat_upload):
    source_rel = "uploads/chat/0123456789abcdef.mp4" if chat_upload else "project/final.mp4"
    source = tmp_path / source_rel
    source.parent.mkdir(parents=True)
    source.write_bytes(b"video")
    rendered_args = []
    registered = []
    bound = []

    async def fake_probe(ffprobe, path):
        assert ffprobe == "/usr/bin/ffprobe"
        assert path == str(source)
        return {
            "decodable": True,
            "duration_seconds": 10.0,
            "has_video": True,
            "has_audio": True,
            "video_stream": {"duration_seconds": 9.5, "frame_rate": 30},
        }

    async def fake_target(**kwargs):
        rel_path = kwargs["output_name"]
        abs_path = tmp_path / rel_path
        return SimpleNamespace(
            abs_dir=str(abs_path.parent),
            abs_path=str(abs_path),
            rel_path=rel_path,
            filename=abs_path.name,
        )

    async def fake_run_process(args, **_kwargs):
        rendered_args.append(args)
        output = Path(args[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"png")
        return "", ""

    async def fake_register(**kwargs):
        registered.append(kwargs)
        return f"doc-{len(registered)}"

    async def fake_bind(**kwargs):
        bound.append(kwargs["document_id"])

    def fake_commit(_entity_id, rel_path, source_path, **_kwargs):
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(source_path).read_bytes())
        return str(target)

    async def fake_workspace_media_base_dir(**_kwargs):
        return ""

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", fake_probe)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(
        media_tools,
        "_workspace_media_base_dir",
        fake_workspace_media_base_dir,
    )
    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)
    monkeypatch.setattr(media_tools, "runtime_copy_entity_file_atomic", fake_commit)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)
    if chat_upload:
        async def allow_upload(**_kwargs):
            return False
        monkeypatch.setattr(media_tools, "runtime_guard_file_read_access", allow_upload)

    result = json.loads(await media_tools._render_frame_samples_handler(
        entity_id="entity-1",
        user_id="user-1",
        workspace_id="workspace-1",
        input_path=(f"/api/v1/fs/entity-1/{source_rel}" if chat_upload else source_rel),
        output_dir=("uploads/chat/video_frame_samples" if chat_upload else "project/qa/frames"),
        timestamps=[2, 9.45],
        interval_seconds=5,
        max_samples=4,
    ))

    assert result["status"] == "completed"
    assert result["input_path"] == source_rel
    assert result["sample_count"] == 4
    if chat_upload:
        assert all(
            frame["fs_path"].startswith("Video-Analysis/0123456789abcdef/frames/")
            for frame in result["frames"]
        )
    # 9.45 s at 30 fps is the frame shown from 9.4333 s, reported at its own time.
    assert [frame["timestamp_seconds"] for frame in result["frames"]] == [0.0, 2.0, 5.0, 9.433333]
    assert [frame["document_id"] for frame in result["frames"]] == [
        "doc-1",
        "doc-2",
        "doc-3",
        "doc-4",
    ]
    assert bound == ["doc-1", "doc-2", "doc-3", "doc-4"]
    assert len(rendered_args) == 4
    for index, args in enumerate(rendered_args):
        assert args[0] == "/usr/bin/ffmpeg"
        assert args[args.index("-ss") + 1] == f"{result['frames'][index]['timestamp_seconds']:.6f}"
        assert args[args.index("-frames:v") + 1] == "1"
        assert registered[index]["artifact_role"] == "qa_evidence"
        assert registered[index]["generation"]["timestamp_seconds"] == result["frames"][index]["timestamp_seconds"]


@pytest.mark.asyncio
async def test_render_frame_samples_keeps_completed_frame_when_later_decode_fails(monkeypatch, tmp_path):
    source = tmp_path / "project/final.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"video")
    registered = []

    async def probe(_ffprobe, _path):
        return {
            "duration_seconds": 2.0, "has_video": True,
            "video_stream": {"duration_seconds": 2.0, "frame_rate": 24},
        }

    async def target(**kwargs):
        path = tmp_path / kwargs["output_name"]
        return SimpleNamespace(
            abs_dir=str(path.parent), abs_path=str(path), rel_path=kwargs["output_name"], filename=path.name,
        )

    async def run(args, **_kwargs):
        if float(args[args.index("-ss") + 1]) == 1.0:
            raise RuntimeError("second frame decode failed")
        Path(args[-1]).write_bytes(b"png")
        return "", ""

    async def register(**kwargs):
        registered.append(kwargs)
        return "frame-document"

    def copy(_entity_id, rel_path, source_path, **_kwargs):
        path = tmp_path / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(Path(source_path).read_bytes())

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", probe)
    monkeypatch.setattr(media_tools, "_build_media_target", target)
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", lambda **_kwargs: asyncio.sleep(0, result=""))
    monkeypatch.setattr(media_tools, "_run_process", run)
    monkeypatch.setattr(media_tools, "runtime_copy_entity_file_atomic", copy)
    monkeypatch.setattr(media_tools, "_register_file_artifact", register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", lambda **_kwargs: asyncio.sleep(0))

    result = json.loads(await media_tools._render_frame_samples_handler(
        entity_id="entity-1", user_id="user-1", workspace_id="workspace-1",
        input_path="project/final.mp4", output_dir="project/qa/frames",
        timestamps=[0, 1], max_samples=2,
    ))

    assert result["status"] == "error"
    assert len(result["completed_frames"]) == 1
    assert result["completed_frames"][0].items() >= {
        "index": 1, "timestamp_seconds": 0.0, "document_id": "frame-document",
        "name": "frame-001-000000000ms.png", "fs_path": "project/qa/frames/frame-001-000000000ms.png",
        "result_url": "/api/v1/fs/entity-1/project/qa/frames/frame-001-000000000ms.png",
        "file_size": 3,
    }.items()
    assert result["completed_frames"][0]["file"]["document_id"] == "frame-document"
    assert registered[0]["generation"]["sample_index"] == 1
    assert (tmp_path / "project/qa/frames/frame-001-000000000ms.png").read_bytes() == b"png"


@pytest.mark.asyncio
async def test_render_frame_samples_reads_workspace_document_snapshot_before_artifact_registration(
    monkeypatch, tmp_path,
):
    from packages.core.services import workspace_document_media

    inspection_complete = False
    registrations = []
    snapshot_bytes = tmp_path / "lesson-video.mp4"
    snapshot_bytes.write_bytes(b"video")

    async def inspect(reference, **kwargs):
        nonlocal inspection_complete
        assert reference == {"source_kind": "workspace_document", "document_id": "lesson-video"}
        assert kwargs["expected_source_sha256"] == "a" * 64
        with snapshot_bytes.open("rb") as handle:
            details = await kwargs["inspect_snapshot"](f"/dev/fd/{handle.fileno()}")
        inspection_complete = True
        return {
            "source_kind": "workspace_document", "document_id": "lesson-video",
            "rel_path": "Courses/week-1.mp4", "source_sha256": "a" * 64,
            "size_bytes": 123, **details,
        }

    async def probe(_ffprobe, path, **kwargs):
        assert path.startswith("/dev/fd/")
        assert Path(path).read_bytes() == b"video"
        assert kwargs["pass_fds"] == (int(Path(path).name),)
        return {
            "duration_seconds": 2.0, "has_video": True,
            "video_stream": {"duration_seconds": 2.0, "frame_rate": 24},
        }

    async def run(args, **kwargs):
        assert kwargs["pass_fds"] == (int(Path(args[args.index("-i") + 1]).name),)
        assert "-protocol_whitelist" in args
        Path(args[-1]).write_bytes(b"png")
        return "", ""

    async def target(**kwargs):
        path = tmp_path / kwargs["output_name"]
        return SimpleNamespace(
            abs_dir=str(path.parent), abs_path=str(path), rel_path=kwargs["output_name"], filename=path.name,
        )

    def copy(_entity_id, rel_path, source_path, **_kwargs):
        path = tmp_path / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(Path(source_path).read_bytes())

    async def register(**kwargs):
        assert inspection_complete
        registrations.append(kwargs)
        return "frame-document"

    monkeypatch.setattr(workspace_document_media, "inspect_workspace_document_media", inspect)
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", probe)
    monkeypatch.setattr(media_tools, "_run_process", run)
    monkeypatch.setattr(media_tools, "_build_media_target", target)
    monkeypatch.setattr(media_tools, "runtime_copy_entity_file_atomic", copy)
    monkeypatch.setattr(media_tools, "_register_file_artifact", register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", lambda **_kwargs: asyncio.sleep(0))

    result = json.loads(await media_tools._render_frame_samples_handler(
        entity_id="entity-1", user_id="user-1", document_id="lesson-video",
        expected_source_sha256="A" * 64, output_dir="Course QA/frames", timestamps=[0], max_samples=1,
    ))

    assert result["status"] == "completed"
    assert result["source_document_id"] == "lesson-video"
    assert result["source_sha256"] == "a" * 64
    assert registrations[0]["generation"]["source_document_id"] == "lesson-video"
    assert registrations[0]["generation"]["source_sha256"] == "a" * 64


@pytest.mark.asyncio
@pytest.mark.media_integration
async def test_workspace_document_media_tools_read_scheduled_course_video_and_keep_acl_bound(
    db_session, monkeypatch, tmp_path,
):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    import packages.core.database as database
    from packages.core.config import get_settings
    from packages.core.models.base import generate_ulid
    from packages.core.models.document import Document
    from packages.core.models.user import Entity, User, UserMembership
    from packages.core.models.workspace import Workspace, WorkspaceStaff
    from packages.core.services.ai_file_permissions import guard_ai_file_read_access
    from packages.core.services.entity_fs import entity_filesystem_mutation_lock
    from packages.core.services.workspace_artifacts import ensure_workspace_artifact_folder

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg and ffprobe are required for the media integration lane")
    try:
        subprocess.run([ffmpeg, "-version"], check=True, capture_output=True)
    except OSError:
        pytest.skip("the installed ffmpeg is not executable on this host")

    settings = get_settings()
    monkeypatch.setattr(settings, "MANOR_FS_ENABLED", True)
    monkeypatch.setattr(settings, "MANOR_FS_ROOT", str(tmp_path))
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", factory)

    entity = Entity(id=generate_ulid(), name="Course media entity", slug=f"course-media-{generate_ulid().lower()}")
    actor = User(
        id=generate_ulid(), entity_id=entity.id, email=f"course-owner-{generate_ulid()}@test.example",
        password_hash="unused", role="member", status="active",
    )
    outsider = User(
        id=generate_ulid(), entity_id=entity.id, email=f"course-outsider-{generate_ulid()}@test.example",
        password_hash="unused", role="member", status="active",
    )
    workspace = Workspace(id=generate_ulid(), entity_id=entity.id, name="Course recording QA", status="active")
    db_session.add_all([entity, actor, outsider, workspace])
    await db_session.flush()
    db_session.add_all([
        UserMembership(user_id=actor.id, entity_id=entity.id, role="member", status="active", is_primary=True),
        UserMembership(user_id=outsider.id, entity_id=entity.id, role="member", status="active", is_primary=True),
        WorkspaceStaff(workspace_id=workspace.id, user_id=actor.id, role="contributor", status="active"),
    ])
    await ensure_workspace_artifact_folder(db_session, workspace)
    source_path = "Course recordings/week-01-native-master.mp4"
    source = tmp_path / entity.id / source_path
    source.parent.mkdir(parents=True)
    subprocess.run([
        ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=24:duration=2",
        "-f", "lavfi", "-i", "sine=frequency=431:sample_rate=48000:duration=2",
        "-shortest", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-c:a", "aac", str(source),
    ], check=True, capture_output=True)
    source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    source_document = Document(
        id=generate_ulid(), entity_id=entity.id, name=source.name, fs_path=source_path,
        file_size=source.stat().st_size, file_type="mp4", mime_type="video/mp4", source="upload",
        visibility="workspace", owner_id=actor.id, metadata_={"origin": {"workspace_id": workspace.id}},
    )
    db_session.add(source_document)
    await db_session.commit()

    original_run_process = media_tools._run_process
    mutation_lock_observed = False
    media_command_count = 0

    async def run_process_while_observing_lock(*args, **kwargs):
        nonlocal media_command_count, mutation_lock_observed
        media_command_count += 1
        if not mutation_lock_observed:
            async with entity_filesystem_mutation_lock(str(tmp_path / entity.id), timeout_seconds=0):
                mutation_lock_observed = True
        # Frame sampling performs ffprobe plus one decode first. The next command is
        # audio analysis after its source has already been staged from the snapshot.
        if media_command_count == 3:
            source.write_bytes(source.read_bytes() + b"\x00")
        return await original_run_process(*args, **kwargs)

    monkeypatch.setattr(media_tools, "_run_process", run_process_while_observing_lock)

    frames = json.loads(await media_tools._render_frame_samples_handler(
        entity_id=entity.id, user_id=actor.id, workspace_id=workspace.id,
        document_id=source_document.id, expected_source_sha256=source_digest,
        output_dir="Course QA/frames", timestamps=[0], max_samples=1,
    ))
    analysis = json.loads(await media_tools._analyze_audio_handler(
        entity_id=entity.id, user_id=actor.id, workspace_id=workspace.id,
        document_id=source_document.id, expected_source_sha256=source_digest,
    ))

    assert frames["status"] == "completed"
    assert frames["source_document_id"] == source_document.id
    assert frames["source_sha256"] == source_digest
    assert mutation_lock_observed
    assert analysis["status"] == "completed"
    assert analysis["source_document_id"] == source_document.id
    assert analysis["source_sha256"] == source_digest
    assert hashlib.sha256(source.read_bytes()).hexdigest() != source_digest
    frame_document = await db_session.scalar(select(Document).where(Document.id == frames["frames"][0]["document_id"]))
    assert frame_document is not None
    assert frame_document.metadata_["generation"]["source_document_id"] == source_document.id
    assert await guard_ai_file_read_access(
        entity_id=entity.id, user_id=actor.id, workspace_id=workspace.id,
        tool_name="read_file", paths=[frame_document.fs_path],
    ) is None

    denied = json.loads(await media_tools._analyze_audio_handler(
        entity_id=entity.id, user_id=outsider.id, workspace_id=workspace.id,
        document_id=source_document.id,
    ))
    assert denied["code"] == "analyze_audio_failed"
    assert "no longer readable" in denied["error"]

    stale = json.loads(await media_tools._analyze_audio_handler(
        entity_id=entity.id, user_id=actor.id, workspace_id=workspace.id,
        document_id=source_document.id, expected_source_sha256=source_digest,
    ))
    assert stale["code"] == "analyze_audio_failed"
    assert "changed" in stale["error"]


@pytest.mark.asyncio
async def test_video_analysis_source_requires_exact_chat_upload_access(monkeypatch, tmp_path):
    rel_path = "uploads/chat/0123456789abcdef.mp4"
    source = tmp_path / rel_path
    source.parent.mkdir(parents=True)
    source.write_bytes(b"video")
    allowed = False
    checked = []

    async def guard(**kwargs):
        checked.append(kwargs["paths"])
        return not allowed

    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _id: str(tmp_path))
    monkeypatch.setattr(media_tools, "runtime_guard_file_read_access", guard)

    with pytest.raises(ValueError, match="access denied"):
        await media_tools._resolve_video_analysis_source(
            entity_id="entity-1", input_path=f"/api/v1/fs/entity-1/{rel_path}",
            workspace_id=None,
        )
    allowed = True
    assert await media_tools._resolve_video_analysis_source(
        entity_id="entity-1", input_path=f"/api/v1/fs/entity-1/{rel_path}",
        workspace_id=None,
    ) == (rel_path, str(source), True)
    assert checked == [[rel_path], [rel_path]]


@pytest.mark.asyncio
async def test_workspace_media_source_outside_workspace_folder_stays_readable(monkeypatch, tmp_path):
    # Regression: an entity-level upload was relocated under the running
    # Workflow's folder, so frame sampling reported it missing.
    workspace_base = "Workspaces/_by_id/folder-1/runs/run-1"
    entity_upload = tmp_path / "native-master.mp4"
    entity_upload.write_bytes(b"entity video")
    denied: list[list[str]] = []

    async def workspace_base_dir(**_kwargs):
        return workspace_base

    async def guard(**kwargs):
        denied.append(kwargs["paths"])
        return json.dumps({"error": "file_permission_denied"})

    async def document_path(_entity_id, _root, value):
        assert value == "/viewer/doc-1"
        return "native-master.mp4", None

    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _id: str(tmp_path))
    monkeypatch.setattr(media_tools, "_workspace_media_base_dir", workspace_base_dir)
    monkeypatch.setattr(media_tools, "runtime_guard_file_read_access", guard)
    monkeypatch.setattr("packages.core.ai.tools.file_tools._file_reference_path", document_path)

    async def resolve(input_path):
        return await media_tools._resolve_video_analysis_source(
            entity_id="entity-1", input_path=input_path, workspace_id="workspace-1",
        )

    for reference in ("native-master.mp4", "/api/v1/fs/entity-1/native-master.mp4", "/viewer/doc-1"):
        assert await resolve(reference) == ("native-master.mp4", str(entity_upload), False)

    # The Workspace's own file keeps priority for a logical name; an explicit
    # Document address still names the Document's bytes.
    scoped_rel = media_tools._workspace_media_reference(
        "native-master.mp4", entity_id="entity-1", workspace_base_dir=workspace_base,
    )
    scoped = tmp_path / scoped_rel
    scoped.parent.mkdir(parents=True)
    scoped.write_bytes(b"workspace video")
    assert await resolve("native-master.mp4") == (scoped_rel, str(scoped), False)
    assert await resolve("/viewer/doc-1") == ("native-master.mp4", str(entity_upload), False)

    # The fallback is subject to the same runtime read ACL.
    token = media_tools._CURRENT_MEDIA_FILE_ACCESS.set(media_tools._MediaFileAccessContext(
        entity_id="entity-1", user_id="user-1", workspace_id="workspace-1",
        conversation_id=None, runtime_envelope=None, tool_name="render_frame_samples",
        enforce_acl=True,
    ))
    try:
        with pytest.raises(ValueError, match="access denied"):
            await resolve("/viewer/doc-1")
    finally:
        media_tools._CURRENT_MEDIA_FILE_ACCESS.reset(token)
    assert denied == [["native-master.mp4"]]


@pytest.mark.asyncio
async def test_transcribe_video_extracts_audio_and_offsets_measured_segments(monkeypatch, tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    commands = []

    async def resolve(**_kwargs):
        return "Videos/source.mp4", str(source), False

    async def probe(_ffprobe, _path):
        return {"has_video": True, "has_audio": True, "duration_seconds": 120.0}

    async def run(args, **_kwargs):
        commands.append(args)
        Path(args[-1]).write_bytes(b"mp3")
        return "", ""

    async def transcribe(**kwargs):
        assert Path(kwargs["audio_path"]).read_bytes() == b"mp3"
        # Timestamps are asked for, anchored to the scripted line.
        assert kwargs["require_timestamps"] is True
        assert kwargs["reference_transcript"] == "Hello"
        return SimpleNamespace(
            text="Hello", model="openai/whisper-1",
            segments=[{"start": 1.0, "end": 2.0, "text": "Hello"}],
        )

    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_resolve_video_analysis_source", resolve)
    monkeypatch.setattr(media_tools, "_probe_media_report", probe)
    monkeypatch.setattr(media_tools, "_run_process", run)
    monkeypatch.setattr(media_tools, "_transcribe_narration_audio", transcribe)

    result = json.loads(await media_tools._transcribe_video_handler(
        entity_id="entity-1", user_id="user-1", input_path="Videos/source.mp4",
        start_seconds=30, end_seconds=60, reference_transcript=" Hello ",
    ))
    assert result["status"] == "completed"
    assert result["segments"] == [{"start": 31.0, "end": 32.0, "text": "Hello"}]
    assert commands[0][commands[0].index("-ss") + 1] == "30.000"
    assert commands[0][commands[0].index("-t") + 1] == "30.000"


@pytest.mark.asyncio
async def test_transcribe_video_returns_text_when_stt_has_no_timestamps(monkeypatch, tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")

    async def resolve(**_kwargs):
        return "Videos/source.mp4", str(source), False

    async def probe(_ffprobe, _path):
        return {"has_video": True, "has_audio": True, "duration_seconds": 6.0}

    async def run(args, **_kwargs):
        Path(args[-1]).write_bytes(b"mp3")
        return "", ""

    from packages.core.services.voice.whisper import WhisperTimestampError

    calls = []

    async def transcribe(**kwargs):
        calls.append(kwargs["require_timestamps"])
        if kwargs["require_timestamps"]:
            raise WhisperTimestampError("no timestamp-capable route")
        return SimpleNamespace(text="The secret word is comet.", model="chat-audio", segments=None)

    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_resolve_video_analysis_source", resolve)
    monkeypatch.setattr(media_tools, "_probe_media_report", probe)
    monkeypatch.setattr(media_tools, "_run_process", run)
    monkeypatch.setattr(media_tools, "_transcribe_narration_audio", transcribe)

    result = json.loads(await media_tools._transcribe_video_handler(
        entity_id="entity-1", user_id="user-1", input_path="Videos/source.mp4",
    ))
    assert result["status"] == "completed"
    assert result["text"] == "The secret word is comet."
    assert result["segments"] == []
    assert result["timestamps_available"] is False
    assert calls == [True, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("timed_route", [True, False])
async def test_transcribe_audio_asks_a_timestamp_model_before_text_only(monkeypatch, timed_route):
    from contextlib import asynccontextmanager

    from packages.core import database
    from packages.core.ai.tools import extended_tools
    from packages.core.services import model_resolver
    from packages.core.services.voice import whisper

    async def load(_path, _entity_id):
        return "song.mp3", b"mp3", "audio/mpeg"

    @asynccontextmanager
    async def session():
        yield None

    async def chat_audio_model(*_args, **_kwargs):
        return "openai/gpt-4o-audio-preview"

    async def no_byok(*_args, **_kwargs):
        return {}

    calls = []

    async def transcribe(_blob, **kwargs):
        calls.append((kwargs["resolved_model"], kwargs.get("require_timestamps", False)))
        if kwargs.get("require_timestamps"):
            if not timed_route:
                raise whisper.WhisperTimestampError("no timestamp-capable route")
            return SimpleNamespace(text="We light the night", duration_seconds=3.0, model="whisper-1",
                                   segments=[{"start": 0.5, "end": 2.5, "text": "We light the night"}])
        return SimpleNamespace(text="We light the night", duration_seconds=3.0, model="chat-audio", segments=[])

    monkeypatch.setattr(extended_tools, "_load_audio_reference_bytes", load)
    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(model_resolver, "resolve_model_for_user", chat_audio_model)
    monkeypatch.setattr(model_resolver, "resolve_llm_metadata_for_user", no_byok)
    monkeypatch.setattr(whisper, "transcribe_blob", transcribe)

    result = json.loads(await extended_tools._transcribe_audio_handler(
        entity_id="entity-1", user_id="user-1", audio_path="Music/song.mp3",
    ))

    assert result["text"] == "We light the night"
    assert result["timestamps_available"] is timed_route
    if timed_route:
        assert result["segments"] == [{"start": 0.5, "end": 2.5, "text": "We light the night"}]
        assert calls == [("openai/whisper-1", True)]
    else:
        assert result["segments"] == []
        assert calls == [("openai/whisper-1", True), ("openai/gpt-4o-audio-preview", False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("own_key", [None, "sk-own-key"], ids=["platform", "byok"])
async def test_transcribe_audio_bills_a_platform_call_and_only_logs_a_byok_call(monkeypatch, own_key):
    # A lyric step's speech-to-text was never recorded: a platform call is charged, a BYOK call is logged at no charge.
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from packages.core import database
    from packages.core.ai import runtime
    from packages.core.ai.tools import extended_tools
    from packages.core.services import metering, model_resolver
    from packages.core.services.voice import whisper

    async def load(_path, _entity_id):
        return "song.mp3", b"mp3", "audio/mpeg"

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(commit=lambda: None)

    async def commit(*_args, **_kwargs):
        return None

    async def model(*_args, **_kwargs):
        return "openai/whisper-1"

    async def metadata(*_args, **_kwargs):
        return {"llm_api_key": own_key} if own_key else {}

    async def transcribe(_blob, **_kwargs):
        return SimpleNamespace(text="We light the night", duration_seconds=30.0, model="openai/whisper-1",
                               segments=[{"start": 0.5, "end": 2.5, "text": "We light the night"}])

    gate, records = [], []

    async def credit_gate(*_args, **kwargs):
        gate.append(kwargs["source"])

    async def record(_db, event, *, scope=None, **_kwargs):
        records.append((event, scope))

    monkeypatch.setattr(extended_tools, "_load_audio_reference_bytes", load)
    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(model_resolver, "resolve_model_for_user", model)
    monkeypatch.setattr(model_resolver, "resolve_llm_metadata_for_user", metadata)
    monkeypatch.setattr(whisper, "transcribe_blob", transcribe)
    monkeypatch.setattr(runtime, "runtime_assert_credit_available", credit_gate)
    monkeypatch.setattr(metering, "meter_usage", record)

    result = json.loads(await extended_tools._transcribe_audio_handler(
        entity_id="entity-1", user_id="user-1", audio_path="Music/song.mp3",
    ))

    assert result["text"] == "We light the night"
    [(event, scope)] = records
    assert event.kind == "whisper" and event.units == 30 and event.seconds == 30.0
    assert event.byok is (own_key is not None)
    assert (scope.entity_id, scope.user_id) == ("entity-1", "user-1")
    if own_key is None:
        assert gate == [event.source]
    else:
        assert gate == []


def _heard(start, text, step=0.4):
    return [{"start": start + index * step, "end": start + index * step + 0.3, "word": word}
            for index, word in enumerate(text.split())]


async def _transcribe_known_words(monkeypatch, attempts, key="sk-own", **args):
    from contextlib import asynccontextmanager

    from packages.core import database
    from packages.core.ai.tools import extended_tools
    from packages.core.services import model_resolver
    from packages.core.services.voice import whisper

    async def load(_path, _entity_id):
        return "song.mp3", b"mp3", "audio/mpeg"

    @asynccontextmanager
    async def session():
        yield None

    async def model(*_args, **_kwargs):
        return "openai/whisper-1"

    async def own_key(*_args, **_kwargs):
        return {"llm_api_key": key} if key else {}

    async def speech_audio(blob, **_kwargs):
        return blob

    sent = []

    async def transcribe(_blob, **kwargs):
        sent.append(kwargs)
        return attempts[len(sent) - 1]

    from packages.core.services import audio_conversion

    monkeypatch.setattr(extended_tools, "_load_audio_reference_bytes", load)
    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(model_resolver, "resolve_model_for_user", model)
    monkeypatch.setattr(model_resolver, "resolve_llm_metadata_for_user", own_key)
    monkeypatch.setattr(audio_conversion, "speech_audio_bytes", speech_audio)
    monkeypatch.setattr(whisper, "transcribe_blob", transcribe)
    result = json.loads(await extended_tools._transcribe_audio_handler(
        entity_id="entity-1", user_id="user-1", audio_path="Music/song.mp3", **args,
    ))
    return result, sent


@pytest.mark.asyncio
async def test_transcribe_audio_times_pasted_lyrics_the_recognizer_heard_and_never_guesses(monkeypatch):
    # Prod 2026-11-14: a 30 s excerpt's transcription heard only a subtitle credit, and the pasted
    # lyrics were dropped. The known words are heard again with them as the hint; only what the
    # recognizer is confident of times a line, and a line nobody heard gets no time.
    lyrics = "[Chorus]\nOne more bite! One more fight!\nTaste that fire, come alive!\nHuman Error, that's my code!"
    credit = [{"start": 28.0, "end": 30.0, "text": "Subtitles by the Amara.org community",
               "no_speech_prob": 0.9, "avg_logprob": -1.4}]
    hinted = [
        {"start": 2.0, "end": 6.5, "text": "One more bite one more fight taste that fire come alive",
         "no_speech_prob": 0.05, "avg_logprob": -0.3},
        # The decoder repeating its hint over the instrumental tail: not heard speech.
        {"start": 20.0, "end": 23.0, "text": "Human error that's my code", "no_speech_prob": 0.8, "avg_logprob": -1.2},
    ]
    made_up = SimpleNamespace(text="Subtitles by the Amara.org community", duration_seconds=40.0, model="whisper-1",
                              segments=credit, words=_heard(28.0, "subtitles by the amara org community"))
    result, sent = await _transcribe_known_words(monkeypatch, [
        made_up, made_up, made_up,
        SimpleNamespace(text="", duration_seconds=40.0, model="whisper-1", segments=hinted,
                        words=_heard(2.0, "one more bite one more fight taste that fire come alive")
                        + _heard(20.0, "human error that's my code")),
    ], reference_text=lyrics, start_seconds=232.335, end_seconds=277.335)

    # Heard three times plainly, then once with the known words as the hint; word timing is never asked for.
    assert [call.get("prompt") for call in sent] == [None, None, None, (
        "One more bite! One more fight! Taste that fire, come alive! Human Error, that's my code!")]
    assert not any(call.get("word_timestamps") for call in sent)
    assert [(line["text"], line["start"]) for line in result["reference_lines"]] == [
        ("One more bite! One more fight!", 234.335), ("Taste that fire, come alive!", 236.735)]
    assert result["reference_alignment"]["lines_heard"] == 2
    assert result["reference_alignment"]["lines_known"] == 3
    assert [attempt["hinted"] for attempt in result["reference_alignment"]["attempts"]] == [False, False, False, True]


@pytest.mark.asyncio
async def test_transcribe_audio_hears_a_song_again_when_it_made_the_words_up(monkeypatch):
    # Measured on the Vercel whisper route: the same excerpt came back once as every sung line and once as
    # "Please subscribe". A hearing that matches none of the known words is heard again, without a hint.
    lyrics = "Scattered dreams, fires in the dark\nToo many stars still need a spark"
    result, sent = await _transcribe_known_words(monkeypatch, [
        SimpleNamespace(text="Please subscribe", duration_seconds=30.0, model="openai/whisper-1",
                        segments=[{"start": 0.0, "end": 30.0, "text": "If You Enjoy It, Please Subscribe"}]),
        SimpleNamespace(text="", duration_seconds=30.0, model="openai/whisper-1", segments=[
            {"start": 10.2, "end": 12.1, "text": "Scattered dreams, fires in the dark"},
            {"start": 12.1, "end": 14.0, "text": "Too many starts, still need a spark"}]),
    ], reference_text=lyrics)

    assert len(sent) == 2 and not any(call.get("prompt") for call in sent)
    assert [(line["start"], line["end"], line["timing_source"]) for line in result["reference_lines"]] == [
        (10.2, 12.1, "measured_stt_segments"), (12.1, 14.0, "measured_stt_segments")]
    assert result["segments"][0]["text"] == "Scattered dreams, fires in the dark"


@pytest.mark.asyncio
async def test_transcribe_audio_without_credit_stops_before_any_call(monkeypatch):
    # The credit preflight is the caller's to handle, not a transcription error returned as text.
    from packages.core.ai import runtime

    class NoCredit(Exception):
        pass

    async def refuse(*_args, **_kwargs):
        raise NoCredit("insufficient credits")

    monkeypatch.setattr(runtime, "runtime_assert_credit_available", refuse)
    with pytest.raises(NoCredit):
        await _transcribe_known_words(monkeypatch, [], key=None, reference_text="We light the night")


@pytest.mark.asyncio
async def test_transcribe_audio_aligns_a_known_script_once_when_it_is_heard(monkeypatch):
    # A narration excerpt cut from a longer voiceover: the script's lines heard in it keep the script's words.
    script = "Welcome to the kitchen.\nToday we bake bread.\nFirst, warm the water.\nThen add the yeast."
    result, sent = await _transcribe_known_words(monkeypatch, [
        SimpleNamespace(text="today we bake bread first warm the water", duration_seconds=8.0, model="whisper-1",
                        segments=[{"start": 0.5, "end": 6.0, "text": "today we bake bread first warm the water"}],
                        words=_heard(0.5, "today we bake bred first warm the water")),
    ], reference_text=script)

    assert len(sent) == 1 and "prompt" not in sent[0]
    assert [line["text"] for line in result["reference_lines"]] == ["Today we bake bread.", "First, warm the water."]
    assert result["reference_lines"][0]["heard_words"] == 3


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
@pytest.mark.asyncio
@pytest.mark.media_integration
@pytest.mark.parametrize("window", [None, (120.0, 140.0)], ids=["over-the-limit", "excerpt"])
async def test_transcribe_audio_sends_a_studio_song_as_compact_speech_audio(monkeypatch, tmp_path, window):
    """A music video's lyric step sent a 39 MB studio WAV whole and the STT upload limit (25 MB)
    refused it, so the cut shipped without lyrics. A large file, or the excerpt asked for, is
    sent as compact speech audio, and its segment times stay in the song's own time."""
    from contextlib import asynccontextmanager

    from packages.core import database
    from packages.core.ai.tools import extended_tools
    from packages.core.services import model_resolver
    from packages.core.services.voice import whisper

    song = tmp_path / "song.wav"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=150",
                    "-ac", "2", "-c:a", "pcm_s16le", str(song)], check=True)
    assert song.stat().st_size > whisper.WHISPER_MAX_UPLOAD_BYTES

    async def load(_path, _entity_id):
        return "song.wav", song.read_bytes(), "audio/wav"

    @asynccontextmanager
    async def session():
        yield None

    async def model(*_args, **_kwargs):
        return "openai/whisper-1"

    async def no_byok(*_args, **_kwargs):
        return {}

    sent = {}

    async def transcribe(blob, **kwargs):
        sent.update(size=len(blob), mime=kwargs["mime"], filename=kwargs["filename"])
        decoded = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", "16000", "pipe:1"],
            input=blob, capture_output=True, check=True,
        ).stdout
        sent["duration_seconds"] = len(decoded) / (16000 * 2)
        return SimpleNamespace(text="We light the night", duration_seconds=20.0, model="whisper-1",
                               segments=[{"start": 2.0, "end": 4.5, "text": "We light the night"}])

    monkeypatch.setattr(extended_tools, "_load_audio_reference_bytes", load)
    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(model_resolver, "resolve_model_for_user", model)
    monkeypatch.setattr(model_resolver, "resolve_llm_metadata_for_user", no_byok)
    monkeypatch.setattr(whisper, "transcribe_blob", transcribe)

    args = {} if window is None else {"start_seconds": window[0], "end_seconds": window[1]}
    result = json.loads(await extended_tools._transcribe_audio_handler(
        entity_id="entity-1", user_id="user-1", audio_path="Music/song.wav", **args,
    ))

    assert "error" not in result, result
    assert sent["mime"] == "audio/mpeg" and sent["filename"] == "song.mp3"
    # 150 s of mono 16 kHz speech audio is about 0.9 MB; a 20 s excerpt is a small fraction of that.
    assert sent["size"] < (1_000_000 if window is None else 200_000)
    assert sent["duration_seconds"] == pytest.approx(150.0 if window is None else 20.0, abs=0.2)
    offset = 0.0 if window is None else window[0]
    assert result["segments"] == [{"start": 2.0 + offset, "end": 4.5 + offset, "text": "We light the night"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt", "matches"),
    [
        ("Speak exactly this Mandarin narration, with no added words: 「AYCE 的 Waste，至少要拆成四类。」", True),
        ("AYCE 的 Waste，至少要拆成四类。", True),
        ("Speak exactly this: 「AYCE 的 Waste，至少要拆成三类。」", False),
        ("Say 「AYCE 的 Waste，」 then 「至少要拆成四类。」", False),
    ],
)
async def test_audio_provenance_compares_the_quoted_line_of_a_directed_tts_prompt(
    monkeypatch, prompt, matches
):
    async def provenance(**_kwargs):
        return prompt, "Workspaces/n1.mp3"

    monkeypatch.setattr(media_tools, "_audio_prompt_provenance", provenance)

    assert await media_tools._audio_prompt_matches_transcript(
        entity_id="entity-1",
        audio_rel_path="Workspaces/n1-normalized.wav",
        transcript="AYCE 的 Waste，至少要拆成四类。",
    ) is matches


def test_parse_ebur128_uses_final_summary_values():
    stderr = """
    [Parsed_ebur128_0] I: -70.0 LUFS LRA: 0.0 LU
    Summary:
      Integrated loudness:
        I:         -16.2 LUFS
      Loudness range:
        LRA:         5.4 LU
      True peak:
        Peak:        0.2 dBFS
    """

    assert media_tools._parse_ebur128(stderr) == {
        "integrated_lufs": -16.2,
        "loudness_range_lu": 5.4,
        "true_peak_dbfs": 0.2,
    }


def test_parse_silence_intervals_closes_open_interval_at_media_end():
    stderr = """
    [silencedetect] silence_start: 0
    [silencedetect] silence_end: 1.2 | silence_duration: 1.2
    [silencedetect] silence_start: 5
    [silencedetect] silence_end: 7 | silence_duration: 2
    [silencedetect] silence_start: 9
    """

    analysis = media_tools._parse_silence_intervals(stderr, duration_seconds=10)

    assert analysis == {
        "intervals": [
            {"start": 0.0, "end": 1.2, "duration_seconds": 1.2},
            {"start": 5.0, "end": 7.0, "duration_seconds": 2.0},
            {"start": 9.0, "end": 10.0, "duration_seconds": 1.0},
        ],
        "total_silence_seconds": 4.2,
        "leading_silence_seconds": 1.2,
        "trailing_silence_seconds": 1.0,
        "silence_ratio": 0.42,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("integrated_lufs", "expected_verdict"),
    [
        (-15.2, "pass"),
        (-15.6, "fail"),
    ],
)
async def test_analyze_audio_applies_explicit_loudness_tolerance(
    monkeypatch,
    tmp_path,
    integrated_lufs,
    expected_verdict,
):
    source = tmp_path / "project" / "final.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"video")

    async def fake_probe(_ffprobe, _path):
        return {
            "decodable": True,
            "duration_seconds": 20.033,
            "has_video": True,
            "has_audio": True,
        }

    async def fake_run_process(args, **_kwargs):
        filter_value = args[args.index("-af") + 1]
        if filter_value.startswith("ebur128"):
            return "", (
                f"Summary:\n I: {integrated_lufs:.1f} LUFS\n"
                " LRA: 1.0 LU\n Peak: -4.9 dBFS\n"
            )
        assert filter_value == "silencedetect=noise=-50.0dB:d=0.500"
        return "", ""

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", fake_probe)
    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)

    result = json.loads(
        await media_tools._analyze_audio_handler(
            entity_id="entity-1",
            input_path="project/final.mp4",
            target_lufs_min=-15,
            target_lufs_max=-13,
            loudness_tolerance_lu=0.5,
            max_true_peak_dbfs=-1,
            max_silence_ratio=0.35,
        )
    )

    assert result["verdict"] == expected_verdict
    assert result["thresholds"]["loudness_tolerance_lu"] == 0.5
    assert result["thresholds"]["accepted_lufs_min"] == -15.5
    assert result["thresholds"]["accepted_lufs_max"] == -12.5


@pytest.mark.asyncio
async def test_analyze_audio_reads_workspace_document_through_snapshot(monkeypatch, tmp_path):
    from packages.core.services import workspace_document_media

    async def inspect(reference, **kwargs):
        assert reference == {"source_kind": "workspace_document", "document_id": "lecture-audio"}
        assert kwargs["expected_source_sha256"] == "b" * 64
        snapshot_bytes = tmp_path / "lecture.wav"
        snapshot_bytes.write_bytes(b"audio")
        with snapshot_bytes.open("rb") as handle:
            details = await kwargs["inspect_snapshot"](f"/dev/fd/{handle.fileno()}")
        return {
            "source_kind": "workspace_document", "document_id": "lecture-audio",
            "rel_path": "Courses/lecture.wav", "source_sha256": "b" * 64,
            "size_bytes": 456, **details,
        }

    async def probe(_ffprobe, path, **kwargs):
        assert path.startswith("/dev/fd/")
        assert Path(path).read_bytes() == b"audio"
        assert kwargs["pass_fds"] == (int(Path(path).name),)
        return {"duration_seconds": 3.0, "has_audio": True}

    async def run(args, **kwargs):
        assert kwargs["pass_fds"] == (int(Path(args[args.index("-i") + 1]).name),)
        assert "-protocol_whitelist" in args
        if "ebur128" in " ".join(args):
            return "", "Summary:\n I: -16.0 LUFS\n LRA: 2.0 LU\n Peak: -3.0 dBFS\n"
        return "", ""

    monkeypatch.setattr(workspace_document_media, "inspect_workspace_document_media", inspect)
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", probe)
    monkeypatch.setattr(media_tools, "_run_process", run)

    result = json.loads(await media_tools._analyze_audio_handler(
        entity_id="entity-1", document_id="lecture-audio", expected_source_sha256="B" * 64,
    ))

    assert result["status"] == "completed"
    assert result["source_document_id"] == "lecture-audio"
    assert result["source_sha256"] == "b" * 64


@pytest.mark.asyncio
async def test_staging_workspace_snapshot_waits_for_copy_before_cancellation_releases_fd(monkeypatch, tmp_path):
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_to_thread(function):
        started.set()
        await release.wait()
        return function()

    monkeypatch.setattr(media_tools.asyncio, "to_thread", blocked_to_thread)
    source = tmp_path / "source.mp4"
    destination = tmp_path / "staged.mp4"
    source.write_bytes(b"fixed bytes")
    with source.open("rb") as handle:
        task = asyncio.create_task(media_tools._stage_media_snapshot(
            f"/dev/fd/{handle.fileno()}", str(destination), max_bytes=1024,
        ))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert destination.read_bytes() == b"fixed bytes"


@pytest.mark.asyncio
async def test_analyze_audio_reports_loudness_clipping_and_silence_findings(monkeypatch, tmp_path):
    source = tmp_path / "project" / "final.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"video")

    async def fake_probe(_ffprobe, _path):
        return {"decodable": True, "duration_seconds": 10.0, "has_video": True, "has_audio": True}

    async def fake_run_process(args, **_kwargs):
        filter_value = args[args.index("-af") + 1]
        if filter_value.startswith("ebur128"):
            return "", "Summary:\n I: -16.2 LUFS\n LRA: 5.4 LU\n Peak: 0.2 dBFS\n"
        assert filter_value == "silencedetect=noise=-50.0dB:d=0.500"
        return "", (
            "silence_start: 0\n"
            "silence_end: 1.2 | silence_duration: 1.2\n"
            "silence_start: 5\n"
            "silence_end: 7 | silence_duration: 2\n"
            "silence_start: 9\n"
        )

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", fake_probe)
    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)

    result = json.loads(await media_tools._analyze_audio_handler(
        entity_id="entity-1",
        input_path="project/final.mp4",
    ))

    assert result["status"] == "completed"
    assert result["verdict"] == "fail"
    assert result["non_empty"] is True
    assert result["integrated_lufs"] == -16.2
    assert result["loudness_range_lu"] == 5.4
    assert result["true_peak_dbfs"] == 0.2
    assert result["clipping_detected"] is True
    assert result["silence_ratio"] == 0.42
    assert {finding["code"] for finding in result["findings"]} == {
        "true_peak_exceeded",
        "clipping_detected",
        "silence_ratio_exceeded",
    }


@pytest.mark.asyncio
async def test_analyze_audio_rejects_media_without_audio_stream(monkeypatch, tmp_path):
    source = tmp_path / "project" / "silent.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"video")

    async def fake_probe(_ffprobe, _path):
        return {"decodable": True, "duration_seconds": 10.0, "has_video": True, "has_audio": False}

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", fake_probe)

    result = json.loads(await media_tools._analyze_audio_handler(
        entity_id="entity-1",
        input_path="project/silent.mp4",
    ))

    assert result["status"] == "error"
    assert result["code"] == "analyze_audio_failed"
    assert "no audio stream" in result["error"]


def _synthetic_beat_levels(seconds=40.0, bpm=120.0, loud_from=20.0):
    """Frame RMS levels for a click track: accented bar starts, a louder second half."""
    fps = media_tools._MUSIC_SAMPLE_RATE / media_tools._MUSIC_HOP_SAMPLES
    frames = int(seconds * fps)
    beat = 60.0 / bpm
    full, high = [], []
    for index in range(frames):
        time = index / fps
        since = time % beat
        accent = 6.0 if (time % (beat * 4)) < beat else 0.0
        boost = 10.0 if time >= loud_from else 0.0
        level = max(-60.0, -20.0 + accent + boost - since * 120.0)
        full.append(level)
        high.append(level - 6.0)
    return full, high, fps


def test_music_structure_finds_tempo_downbeats_sections_and_loudest_window():
    full, high, fps = _synthetic_beat_levels()

    structure = media_tools._music_structure_from_levels(
        full, high, frames_per_second=fps, window_seconds=10.0,
    )

    assert structure["tempo_bpm"] == pytest.approx(120.0, rel=0.02)
    downbeats = structure["downbeat_seconds"]
    assert all(abs((later - earlier) - 2.0) < 0.05 for earlier, later in itertools.pairwise(downbeats))
    assert [section["energy_level"] for section in structure["sections"]] == ["low", "high"]
    assert structure["sections"][1]["start_seconds"] == pytest.approx(20.0, abs=0.1)
    best = structure["best_windows"][0]
    assert best["start_seconds"] >= 19.9 and best["end_seconds"] - best["start_seconds"] == pytest.approx(10.0)
    assert best["downbeats_in_window"][0] == 0.0
    assert len(structure["energy_per_second"]) == 40


@pytest.mark.asyncio
async def test_analyze_music_structure_measures_full_and_high_band_levels(monkeypatch, tmp_path):
    source = tmp_path / "project" / "song.mp3"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"audio")
    full, high, _fps = _synthetic_beat_levels()
    filters = []

    async def fake_probe(_ffprobe, _path, **_kwargs):
        return {"decodable": True, "duration_seconds": 40.0, "has_audio": True}

    async def fake_run_process(args, **_kwargs):
        chain = args[args.index("-af") + 1]
        filters.append(chain)
        levels = high if "highpass" in chain else full
        return "".join(
            f"frame:{index} pts:{index * 256} pts_time:{index / 86.13:.6f}\n"
            f"lavfi.astats.Overall.RMS_level={value:.2f}\n"
            for index, value in enumerate(levels)
        ), ""

    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path))
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", fake_probe)
    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)

    result = json.loads(await media_tools._analyze_music_structure_handler(
        entity_id="entity-1", input_path="project/song.mp3", window_seconds=10,
    ))

    assert result["status"] == "completed"
    assert result["tempo_bpm"] == pytest.approx(120.0, rel=0.02)
    assert result["best_windows"][0]["start_seconds"] >= 19.9
    # Resampling precedes framing so the frame rate is fixed; one pass is high-passed.
    assert all(chain.startswith("aresample=22050,aformat=channel_layouts=mono,") for chain in filters)
    assert ["highpass" in chain for chain in filters] == [False, True]

    # Knowledge documents resolve with the runtime caller's scope, as workflow tool nodes call it.
    from packages.core.services import workspace_document_media

    async def inspect(reference, **kwargs):
        assert reference == {"source_kind": "workspace_document", "document_id": "song-doc"}
        assert kwargs["user_id"] == "user-1"
        with source.open("rb") as handle:
            await kwargs["inspect_snapshot"](f"/dev/fd/{handle.fileno()}")
        return {"document_id": "song-doc", "rel_path": "project/song.mp3", "source_sha256": "c" * 64}

    monkeypatch.setattr(workspace_document_media, "inspect_workspace_document_media", inspect)
    from_document = json.loads(await media_tools._analyze_music_structure_handler(
        entity_id="entity-1", document_id="song-doc", _user_id_from_context="user-1",
    ))
    assert (from_document["status"], from_document["source_document_id"]) == ("completed", "song-doc")

    # Too little audio is reported, never guessed into a tempo.
    full, high = full[:200], high[:200]
    short = json.loads(await media_tools._analyze_music_structure_handler(
        entity_id="entity-1", input_path="project/song.mp3",
    ))
    assert (short["status"], short["code"]) == ("error", "analyze_music_structure_failed")
    assert "four seconds" in short["error"]


@pytest.mark.asyncio
async def test_listen_to_audio_sends_the_audio_with_measured_facts(monkeypatch, tmp_path):
    source = tmp_path / "project" / "song.mp3"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"audio")
    calls = []

    async def fake_probe(_ffprobe, _path, **_kwargs):
        return {"decodable": True, "duration_seconds": 171.6, "has_audio": True}

    async def fake_run_process(args, **_kwargs):
        # Mono, 16 kHz: what the listening model hears at, small enough for a long song.
        assert args[args.index("-ac") + 1] == "1" and args[args.index("-ar") + 1] == "16000"
        Path(args[-1]).write_bytes(b"heard-mp3")
        return "", ""

    async def fake_completion(messages, **kwargs):
        calls.append((messages, kwargs))
        return SimpleNamespace(content='```json\n{"vocals": {"lead_gender": "female"}}\n```',
                               usage={"model": "google/gemini-2.5-pro"})

    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path))
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", fake_probe)
    monkeypatch.setattr(media_tools, "_run_process", fake_run_process)
    monkeypatch.setattr("packages.core.ai.runtime.completions.runtime_execute_text_completion", fake_completion)

    result = json.loads(await media_tools._listen_to_audio_handler(
        entity_id="entity-1", agent_id="agent-1", input_path="project/song.mp3", output_format="json",
        instructions="Who is singing?", context="sections: verse 13.1-39.1",
    ))

    assert result["status"] == "completed"
    assert result["answer"] == {"vocals": {"lead_gender": "female"}}
    assert result["duration_seconds"] == 171.6
    (messages, kwargs), = calls
    prompt, heard = messages[0]["content"]
    # Times stay inside the song; measured facts outrank the model's own estimates.
    assert "0-171.6 s" in prompt["text"]
    assert "sections: verse 13.1-39.1" in prompt["text"] and prompt["text"].rstrip().endswith("JSON object only.")
    assert heard == {"type": "input_audio", "input_audio": {"data": "aGVhcmQtbXAz", "format": "mp3"}}
    assert (kwargs["model"], kwargs["source"], kwargs["agent_id"]) == (
        media_tools.LISTEN_TO_AUDIO_MODEL, "listen_to_audio_tool", "agent-1",
    )

    missing = json.loads(await media_tools._listen_to_audio_handler(
        entity_id="entity-1", input_path="project/song.mp3", instructions=" ",
    ))
    assert (missing["status"], missing["error"]) == ("error", "instructions are required")

    # One part of the track: only that part is cut and sent, and times are counted within it.
    commands = []

    async def cutting_run_process(args, **_kwargs):
        commands.append(args)
        Path(args[-1]).write_bytes(b"part-mp3")
        return "", ""

    monkeypatch.setattr(media_tools, "_run_process", cutting_run_process)
    part = json.loads(await media_tools._listen_to_audio_handler(
        entity_id="entity-1", input_path="project/song.mp3", instructions="What happens here?",
        start_seconds=45, end_seconds=75,
    ))
    (command,) = commands
    assert command[command.index("-ss") + 1] == "45.000" and command[command.index("-t") + 1] == "30.000"
    assert command.index("-t") < command.index("-i")
    assert (part["start_seconds"], part["end_seconds"], part["duration_seconds"]) == (45, 75, 30)
    assert "0-30.0 s, counted from the start of this part (the part runs 45.0-75.0 s of a 171.6 s track)" in (
        calls[-1][0][0]["content"][0]["text"])
    backwards = json.loads(await media_tools._listen_to_audio_handler(
        entity_id="entity-1", input_path="project/song.mp3", instructions="x", start_seconds=30, end_seconds=10,
    ))
    assert backwards["error"] == "end_seconds must be after start_seconds"


def test_every_media_tool_that_reads_a_document_runs_in_the_callers_scope():
    # A Knowledge document is opened as the user and Workspace the tool runs for; a handler without
    # the scope binding fails in Workflow steps with "Workspace media requires an active Workspace".
    unscoped = [
        schema["function"]["name"]
        for schema, handler in media_tools.get_tools()
        if "document_id" in schema["function"]["parameters"].get("properties", {})
        and getattr(handler, "__wrapped__", None) is None
    ]
    assert unscoped == []


def test_lyric_words_take_the_sung_times_and_keep_every_word():
    cues = [
        media_tools.SubtitleCue(1, 24.0, 28.0, "Another bill beneath the door", "dialogue"),
        media_tools.SubtitleCue(2, 28.0, 31.0, "我把眼泪藏起来", "dialogue"),
    ]
    # Song time = picture time + 100 s; "beneath" was misheard and CJK came back as a two-character word.
    heard = [
        {"text": "another", "start": 124.2, "end": 124.6}, {"text": "bill", "start": 124.6, "end": 125.0},
        {"text": "between", "start": 125.1, "end": 125.6}, {"text": "the", "start": 125.6, "end": 125.8},
        {"text": "door", "start": 125.8, "end": 127.0},
        {"text": "我", "start": 128.2, "end": 128.4}, {"text": "眼泪", "start": 128.6, "end": 129.2},
    ]

    english, chinese = media_tools._time_cue_words(cues, heard, 100.0)

    assert [(word.text, word.start) for word in english.words] == [
        ("Another", 24.2), ("bill", 24.6), ("beneath", 25.0), ("the", 25.6), ("door", 25.8),
    ]
    assert english.timing_source == "measured_stt_words"
    assert [word.text for word in chinese.words] == list("我把眼泪藏起来")
    assert [word.start for word in chinese.words][:4] == [28.2, 28.4, 28.6, 28.9]
    assert all(later.start >= earlier.start for earlier, later in zip(chinese.words, chinese.words[1:]))
    assert chinese.words[-1].end <= 31.0


def test_animated_lyrics_move_each_word_in_on_its_sung_time(monkeypatch):
    # Widths as if every character were half the font size wide.
    monkeypatch.setattr(media_tools, "_lyric_font_measure", lambda *_args: lambda text, size: len(text) * size / 2)
    words = (media_tools.SubtitleWord(1.0, 1.4, "We"), media_tools.SubtitleWord(1.4, 2.0, "light"),
             media_tools.SubtitleWord(2.0, 2.3, "the"), media_tools.SubtitleWord(2.3, 3.0, "night,"))
    cue = media_tools.SubtitleCue(1, 0.8, 3.5, "We light the night,", "dialogue", words=words, emphasis=("night",))

    popped = media_tools._render_animated_lyrics_ass(
        [cue], {"reveal": "word", "entrance": "rise", "emphasis_entrance": "zoom", "exit": "fall", "exit_ms": 200,
                "layout": "stack", "uppercase": True, "font_size": 100, "emphasis_scale": 1.5,
                "accent_color": "#FFD54A", "font_name": "Bebas Neue", "position": "middle"},
        canvas_width=1080, canvas_height=1920,
    )
    styles = [line for line in popped.splitlines() if line.startswith("Style:")]
    # Two styles, so a burn-in never forces one style over the file; sizes are picture pixels.
    assert len(styles) == 2 and "PlayResY: 1920" in popped and styles[0].startswith("Style: Lyric,Bebas Neue,100,")
    events = [line.split(",", 9) for line in popped.splitlines() if line.startswith("Dialogue:")]
    # Every word enters when it is sung and leaves with the line: one entry and one exit event each.
    assert [(event[1], event[2], event[9].rsplit("}", 1)[1]) for event in events] == [
        ("0:00:01.00", "0:00:03.30", "WE"), ("0:00:03.30", "0:00:03.50", "WE"),
        ("0:00:01.40", "0:00:03.30", "LIGHT"), ("0:00:03.30", "0:00:03.50", "LIGHT"),
        ("0:00:02.00", "0:00:03.30", "THE"), ("0:00:03.30", "0:00:03.50", "THE"),
        ("0:00:02.30", "0:00:03.30", "NIGHT,"), ("0:00:03.30", "0:00:03.50", "NIGHT,"),
    ]
    # "WE LIGHT THE" (100 + 250 + 150 wide plus two 50 spaces = 600) is centred on its own row above
    # the key word; each word rises 55 px into place from below.
    assert "\\move(290,984,290,929,0,220)" in events[0][9]
    assert "\\move(515,984,515,929,0,220)" in events[2][9]
    # The key word gets its own larger accent row and zooms in; then everything falls away.
    assert "\\fs150\\1c&H4AD5FF&" in events[6][9] and "\\fscx0\\fscy0" in events[6][9]
    assert "\\move(540,1091,540,1173,0,200)" in events[7][9]


def test_follow_camera_zooms_out_as_the_line_grows(monkeypatch):
    monkeypatch.setattr(media_tools, "_lyric_font_measure", lambda *_args: lambda text, size: len(text) * size / 2)
    words = (media_tools.SubtitleWord(1.0, 1.3, "Every"), media_tools.SubtitleWord(1.3, 1.6, "mile"),
             media_tools.SubtitleWord(1.6, 2.2, "belongs"))
    cue = media_tools.SubtitleCue(1, 1.0, 2.6, "Every mile belongs", "dialogue", words=words)

    ass = media_tools._render_animated_lyrics_ass(
        [cue], {"reveal": "word", "camera": "follow", "camera_tilts": [-6, 4], "font_size": 100, "exit_ms": 200,
                "uppercase": True}, canvas_width=1920, canvas_height=1080,
    )
    events = [line.split(",", 9) for line in ass.splitlines() if line.startswith("Dialogue: 1")]
    every = [event[9] for event in events if event[9].endswith("}EVERY")]
    zooms = [int(re.findall(r"\\fscx(\d+)", text)[-1]) for text in every[:-1]]
    # The first word fills the frame alone; each sung word makes the camera pull back.
    assert zooms[0] == 500 and zooms[0] > zooms[1] > zooms[2]
    # One tilt for the whole line (the cue's place in the tilts), about a point above the middle.
    assert all("\\frz4" in text for text in every) and all("\\org(960,454)" in text for text in every)
    # A new word starts where it sits under the previous framing, so it moves with the line.
    mile = next(event[9] for event in events if event[9].endswith("}MILE") and "\\alpha&HB0&" in event[9])
    assert "\\fscx500\\fscy500" in mile
    # The line blurs away at its end.
    assert every[-1].count("\\blur10\\alpha&HFF&") == 1


def test_line_lyrics_fill_or_glitch_as_one_line():
    words = (media_tools.SubtitleWord(1.0, 1.4, "We"), media_tools.SubtitleWord(1.4, 2.0, "light"),
             media_tools.SubtitleWord(2.0, 2.3, "the"), media_tools.SubtitleWord(2.3, 3.0, "night,"))
    cue = media_tools.SubtitleCue(1, 0.8, 3.5, "We light the night,", "dialogue", words=words, emphasis=("night",))
    karaoke = media_tools._render_animated_lyrics_ass(
        [cue], {"reveal": "karaoke", "glow_color": "#FF2BD6"}, canvas_width=1920, canvas_height=1080,
    )
    glow, line = [event for event in karaoke.splitlines() if event.startswith("Dialogue:")]
    assert glow.startswith("Dialogue: 0,") and ",LyricFx," in glow and "\\blur12" in glow
    assert "{\\k20\\kf40}We " in line and "{\\kf60}light " in line

    glitched = media_tools._render_animated_lyrics_ass(
        [cue], {"reveal": "line", "entrance": "glitch"}, canvas_width=1920, canvas_height=1080,
    )
    ghosts = [event for event in glitched.splitlines() if ",LyricFx," in event]
    assert len(ghosts) == 2 and all(ghost.split(",")[2] == "0:00:01.15" for ghost in ghosts)


def test_lyric_words_take_their_own_size_font_and_beats(monkeypatch):
    monkeypatch.setattr(media_tools, "_lyric_font_measure", lambda *_args: lambda text, size: len(text) * size / 2)
    # "night" is belted and held: auto emphasis picks it over the quieter "light".
    words = (media_tools.SubtitleWord(1.0, 1.3, "We", -24), media_tools.SubtitleWord(1.3, 1.7, "light", -18),
             media_tools.SubtitleWord(1.7, 1.9, "the", -24), media_tools.SubtitleWord(1.9, 2.8, "night", -9))
    cue = media_tools.SubtitleCue(1, 1.0, 3.2, "We light the night", "dialogue", words=words)
    look = {"reveal": "word", "entrance": "pop", "entrance_ms": 200, "exit": "fade", "exit_ms": 200,
            "font_size": 100, "emphasis_scale": 1.4, "small_scale": 0.6, "auto_emphasis": True,
            "emphasis_font_name": "Kaushan Script", "emphasis_bold": False,
            "beat_hit": "pulse", "beat_strength": 1.0, "beats": [1.1, [1.6, 1.0], [2.4, 2.0], 3.1]}

    ass = media_tools._render_animated_lyrics_ass([cue], look, canvas_width=1920, canvas_height=1080)
    enters = {event.rsplit("}", 1)[1]: event for event in ass.splitlines()
              if event.startswith("Dialogue: 1,") and "\\fad(0," not in event}

    # Small words at 60 %, the key word at 140 % in the second font; "light" keeps the font size.
    assert "\\fs60" in enters["We"] and "\\fs60" in enters["the"] and "\\fs100" in enters["light"]
    assert "\\fs140" in enters["night"] and "\\fnKaushan Script\\b0" in enters["night"]
    assert "\\fn" not in enters["light"]
    # "light" enters at 1.3 s and settles 200 ms later: the 1.6 s beat hits 300 ms in; the 1.1 s
    # beat came before it, and the 3.1 s beat falls in the exit.
    assert "\\t(300,370,\\fscx110\\fscy110)\\t(370,560,\\fscx100\\fscy100)" in enters["light"]
    assert enters["light"].count("\\fscx110") == 1
    # The key word hits harder on the strong 2.4 s beat (capped at an eighth larger).
    assert "\\t(500,570,\\fscx112\\fscy112)" in enters["night"]
    # The small word never touches the large one: the space before "night" is the 140 px font's space.
    centres = {text: int(re.search(r"\\pos\((\d+),", event).group(1)) for text, event in enters.items()}
    assert centres["night"] - 350 / 2 - (centres["the"] + 90 / 2) == pytest.approx(70, abs=1)


def test_held_lyric_words_stretch_into_room_left_for_them(monkeypatch):
    monkeypatch.setattr(media_tools, "_lyric_font_measure", lambda *_args: lambda text, size: len(text) * size / 2)
    words = (media_tools.SubtitleWord(0.5, 0.8, "so"), media_tools.SubtitleWord(0.8, 2.0, "long"))
    cue = media_tools.SubtitleCue(1, 0.5, 2.5, "so long", "dialogue", words=words)
    look = {"reveal": "word", "entrance": "fade", "entrance_ms": 200, "font_size": 100, "long_note": "stretch"}

    enters = {event.rsplit("}", 1)[1]: event for event in media_tools._render_animated_lyrics_ass(
        [cue], look, canvas_width=1920, canvas_height=1080).splitlines()
        if event.startswith("Dialogue: 1,") and "\\fad(200" in event}
    held = enters["long"]

    # Held from 0.8 s to 2.0 s: it widens once its 200 ms fade-in is done, then returns.
    assert "\\t(200,1200,\\fscx112)\\t(1200,1380,\\fscx100\\fscy100)" in held
    # "so" (100 wide) and "long" (200 wide, laid out at 224) are spaced by one 50 px space.
    so, long = (int(re.search(r"\\pos\((\d+),", enters[text]).group(1)) for text in ("so", "long"))
    assert long - so == 50 + 224 / 2 + 100 / 2


def test_follow_camera_words_ride_the_beat_at_their_zoom(monkeypatch):
    monkeypatch.setattr(media_tools, "_lyric_font_measure", lambda *_args: lambda text, size: len(text) * size / 2)
    words = (media_tools.SubtitleWord(1.0, 1.6, "Shine"), media_tools.SubtitleWord(1.6, 2.4, "on"))
    cue = media_tools.SubtitleCue(1, 1.0, 3.0, "Shine on", "dialogue", words=words)

    ass = media_tools._render_animated_lyrics_ass(
        [cue], {"reveal": "word", "camera": "follow", "camera_tilts": [3], "font_size": 100, "entrance_ms": 200,
                "camera_ms": 200, "beat_hit": "punch", "beat_strength": 1.0, "beats": [1.4, 1.55]},
        canvas_width=1920, canvas_height=1080)
    shine = next(event for event in ass.splitlines() if event.startswith("Dialogue: 1,0:00:01.00,"))
    zoom = int(re.findall(r"\\fscx(\d+)", shine)[1])

    # The beat 400 ms in pulses the word from the camera's zoom and rocks it about the line's tilt;
    # the one 50 ms before the camera moves on to "on" is left out.
    assert f"\\t(400,470,\\fscx{round(zoom * 1.1)}\\fscy{round(zoom * 1.1)})" in shine
    assert "\\t(400,450,\\frz10.0)\\t(450,510,\\frz-1.2)\\t(510,600,\\frz3)" in shine
    assert "\\t(550," not in shine


def test_picture_lyric_colours_take_the_most_vivid_hue():
    grey = bytes([90, 90, 90]) * 2000
    # A small magenta sign on a large dull brown wall still sets the colour.
    sign = grey[:-300 * 3] + bytes([120, 90, 70]) * 200 + bytes([255, 40, 210]) * 100
    hue, saturation = media_tools._vivid_picture_hue(sign)

    assert media_tools._vivid_picture_hue(grey) is None
    assert 0.85 < hue < 0.9 and saturation > 0.8
    colors = media_tools._picture_lyric_colors(hue, saturation, ["accent_color", "outline_color"])
    assert set(colors) == {"accent_color", "outline_color"}
    red, green, blue = (int(colors["accent_color"][i:i + 2], 16) for i in (1, 3, 5))
    assert max(red, green, blue) == 255 and green < red and green < blue
    assert max(int(colors["outline_color"][i:i + 2], 16) for i in (1, 3, 5)) < 80


@pytest.mark.asyncio
@pytest.mark.parametrize(("cue_start", "expected_span", "expected_clock"), [
    (1.0, (119.0, 126.0), "0:00:01"),
    (601.0, (719.0, 726.0), "0:10:01"),
], ids=["near-start", "late-first-cue"])
async def test_align_subtitles_animates_lyrics_timed_from_the_song(
    monkeypatch, tmp_path, cue_start, expected_span, expected_clock,
):
    monkeypatch.setattr(media_tools, "_lyric_font_measure", lambda *_args: None)
    (tmp_path / "lyric-cues.json").write_text(json.dumps({"cues": [
        {"start": cue_start, "end": cue_start + 3.0, "text": "We light the night, we don't look back and we never stop",
         "emphasis": ["night"], "type": "dialogue", "timing_source": "whisper_segments"},
    ]}), encoding="utf-8")
    (tmp_path / "song.mp3").write_bytes(b"audio")
    output_path = tmp_path / "lyrics.ass"
    transcribed = []

    spans = []

    async def fake_span(audio_bytes, *, start_seconds, end_seconds):
        spans.append((audio_bytes, start_seconds, end_seconds))
        return b"span-mp3"

    async def fake_stt(**kwargs):
        transcribed.append(Path(kwargs["audio_path"]).read_bytes())
        # The span starts two seconds before the first cue, even after a long instrumental intro.
        return SimpleNamespace(words=[{"text": "we", "start": 2.2, "end": 2.4},
                                      {"text": "light", "start": 2.4, "end": 2.9}], segments=[], model="whisper-1")

    monkeypatch.setattr("packages.core.services.audio_conversion.speech_audio_bytes", fake_span)

    async def fake_target(**kwargs):
        assert kwargs["ext"] == ".ass"
        return SimpleNamespace(abs_dir=str(tmp_path), abs_path=str(output_path), rel_path="lyrics.ass",
                               filename="lyrics.ass")

    def fake_write(_entity_id, _rel_path, data, **_kwargs):
        output_path.write_bytes(data)
        return str(output_path)

    async def fake_register(**_kwargs):
        return "doc-1"

    async def fake_bind(**_kwargs):
        return None

    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path))
    monkeypatch.setattr("packages.core.services.entity_fs.write_entity_file_atomic", fake_write)
    monkeypatch.setattr(media_tools, "_assert_audio_path", lambda _path: None)
    monkeypatch.setattr(media_tools, "_transcribe_narration_audio", fake_stt)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_register_file_artifact", fake_register)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", fake_bind)

    result = json.loads(await media_tools._align_subtitles_handler(
        entity_id="entity-1", cues_path="lyric-cues.json", output_name="lyrics.srt", format="srt",
        aspect_ratio="9:16", animation={"reveal": "word", "entrance": "rise", "font_size": 90},
        word_timing={"audio_path": "song.mp3", "offset_seconds": 120},
    ))

    assert (result["status"], result["format"], result["cue_count"]) == ("completed", "ass", 1)
    # Prod 2026-11-02: the whole 39 MB song went to STT and its upload limit refused it. Only the
    # span the cues cover (with 2 s either side) is heard, as compact speech audio.
    assert spans == [(b"audio", *expected_span)] and transcribed == [b"span-mp3"]
    written = output_path.read_text(encoding="utf-8")
    # A vertical picture; one long sung line stays one event laid out on several lines.
    assert "PlayResX: 1080" in written and "PlayResY: 1920" in written
    events = [line for line in written.splitlines() if line.startswith("Dialogue:")]
    # A vertical picture is narrow: the long line is laid out on several rows.
    rows = {line.split("\\move(", 1)[1].split(",")[3] for line in events if "\\move(" in line}
    assert len(rows) >= 2
    event, second = events[0], events[2]
    assert second.startswith(f"Dialogue: 1,{expected_clock}.40,") and second.endswith("}light")
    # Each word's own event starts on its measured time on the video's clock.
    assert event.startswith(f"Dialogue: 1,{expected_clock}.20,") and event.endswith("}We")


@pytest.mark.asyncio
async def test_align_subtitles_sizes_the_loudest_word_and_colours_lines_from_the_picture(monkeypatch, tmp_path):
    from array import array

    monkeypatch.setattr(media_tools, "_lyric_font_measure", lambda *_args: None)
    (tmp_path / "lyric-cues.json").write_text(json.dumps({"cues": [
        {"start": 1.0, "end": 3.0, "text": "Hold the light", "type": "dialogue"},
    ]}), encoding="utf-8")
    (tmp_path / "song.mp3").write_bytes(b"audio")
    (tmp_path / "picture.mp4").write_bytes(b"video")
    output_path = tmp_path / "lyrics.ass"
    reads = []

    async def fake_span(_audio_bytes, *, start_seconds, end_seconds):
        assert (start_seconds, end_seconds) == (9.0, 15.0)
        return b"span-mp3"

    async def fake_stt(**_kwargs):
        # On the span's clock, which starts 9 s into the song.
        return SimpleNamespace(words=[{"text": "hold", "start": 2.0, "end": 2.5}, {"text": "the", "start": 2.5,
                                       "end": 2.7}, {"text": "light", "start": 2.7, "end": 3.2}], segments=[])

    monkeypatch.setattr("packages.core.services.audio_conversion.speech_audio_bytes", fake_span)

    async def fake_ffmpeg(args, **_kwargs):
        reads.append(args)
        if "s16le" in args:
            # 8 kHz from 11.0 s: "hold" is quiet, "light" is sung at full voice.
            quiet, loud = array("h", [800, -800] * 2400), array("h", [20000, -20000] * 2400)
            return quiet.tobytes() + loud.tobytes()
        return bytes([30, 30, 30]) * 1900 + bytes([20, 220, 255]) * 404

    async def fake_target(**_kwargs):
        return SimpleNamespace(abs_dir=str(tmp_path), abs_path=str(output_path), rel_path="lyrics.ass",
                               filename="lyrics.ass")

    def fake_write(_entity_id, _rel_path, data, **_kwargs):
        output_path.write_bytes(data)
        return str(output_path)

    async def no_op(**_kwargs):
        return "doc-1"

    monkeypatch.setattr("packages.core.services.entity_fs.get_entity_root", lambda _entity_id: str(tmp_path))
    monkeypatch.setattr("packages.core.services.entity_fs.write_entity_file_atomic", fake_write)
    monkeypatch.setattr(media_tools, "_assert_audio_path", lambda _path: None)
    monkeypatch.setattr(media_tools, "_transcribe_narration_audio", fake_stt)
    monkeypatch.setattr(media_tools, "_ffmpeg_raw", fake_ffmpeg)
    monkeypatch.setattr(media_tools, "_build_media_target", fake_target)
    monkeypatch.setattr(media_tools, "_register_file_artifact", no_op)
    monkeypatch.setattr(media_tools, "_bind_artifact_to_workspace", no_op)

    result = json.loads(await media_tools._align_subtitles_handler(
        entity_id="entity-1", cues_path="lyric-cues.json", output_name="lyrics.ass", aspect_ratio="16:9",
        animation={"reveal": "word", "font_size": 100, "emphasis_scale": 1.5, "auto_emphasis": True,
                   "picture_colors": {"path": "picture.mp4", "keys": ["accent_color"]}},
        word_timing={"audio_path": "song.mp3", "offset_seconds": 10},
    ))

    assert result["status"] == "completed"
    # The sung span is read once from the song (11.0 s on), and the picture at the line's middle.
    assert reads[0][:2] == ["-ss", "11.000"] and reads[1][:2] == ["-ss", "2.000"]
    enters = {line.rsplit("}", 1)[1]: line for line in output_path.read_text(encoding="utf-8").splitlines()
              if line.startswith("Dialogue: 1,") and "\\fad(" in line and "\\fad(0," not in line}
    # The loud word is the key word, in the picture's cyan.
    assert "\\fs150" in enters["light"] and "\\fs100" in enters["Hold"]
    accent = re.search(r"\\1c&H([0-9A-F]{6})&", enters["light"]).group(1)
    blue, green, red = (int(accent[i:i + 2], 16) for i in (0, 2, 4))
    assert blue == 255 and red < green
    # A dark rim of that hue keeps the key word readable over the colour it came from.
    rim = re.search(r"\\3c&H([0-9A-F]{6})&\\bord8", enters["light"]).group(1)
    assert max(int(rim[i:i + 2], 16) for i in (0, 2, 4)) < 80 and "\\bord" not in enters["Hold"]


@pytest.mark.parametrize(
    ("subtitle_format", "content", "expected"),
    [
        (
            "srt",
            "1\n00:00:00,000 --> 00:00:02,000\nFirst line\nSecond line\n",
            {
                "id": "1",
                "start": 0.0,
                "end": 2.0,
                "text": "First line\nSecond line",
                "line_count": 2,
            },
        ),
        (
            "vtt",
            "WEBVTT\n\nintro\n00:00:01.500 --> 00:00:03.250\nOne line\n",
            {"id": "intro", "start": 1.5, "end": 3.25, "text": "One line", "line_count": 1},
        ),
        (
            "ass",
            (
                "[Script Info]\nPlayResY: 1080\n\n"
                "[V4+ Styles]\n"
                "Format: Name, Fontname, Fontsize, Alignment, MarginL, MarginR, MarginV\n"
                "Style: CleanBottom,Arial,42,2,40,40,80\n\n"
                "[Events]\n"
                "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                "Dialogue: 0,0:00:02.00,0:00:05.50,CleanBottom,,0,0,0,,First line\\NSecond line\n"
            ),
                {
                    "id": "1",
                    "start": 2.0,
                    "end": 5.5,
                "text": "First line\nSecond line",
                "line_count": 2,
                "style": "CleanBottom",
            },
        ),
    ],
)
def test_parse_subtitle_content_supports_srt_vtt_and_ass(
    subtitle_format,
    content,
    expected,
):
    parsed = media_tools._parse_subtitle_content(content, subtitle_format)

    assert len(parsed["cues"]) == 1
    for key, value in expected.items():
        assert parsed["cues"][0][key] == value
    if subtitle_format == "ass":
        assert parsed["play_res_y"] == 1080
        assert parsed["styles"]["CleanBottom"]["alignment"] == 2
        assert parsed["styles"]["CleanBottom"]["margin_v"] == 80


@pytest.mark.asyncio
async def test_validate_subtitles_reports_timing_overlap_bounds_and_line_findings(
    monkeypatch,
    tmp_path,
):
    subtitle = tmp_path / "project" / "bad.srt"
    subtitle.parent.mkdir(parents=True)
    subtitle.write_text(
        (
            "1\n00:00:00,000 --> 00:00:04,000\nOne\nTwo\nThree\n\n"
            "2\n00:00:03,500 --> 00:00:06,000\nOverlap\n\n"
            "3\n00:00:09,000 --> 00:00:11,000\nPast the end\n"
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )

    result = json.loads(await media_tools._validate_subtitles_handler(
        entity_id="entity-1",
        subtitle_path="project/bad.srt",
        media_duration_seconds=10,
        max_lines=2,
    ))

    assert result["status"] == "completed"
    assert result["verdict"] == "fail"
    assert result["cue_count"] == 3
    assert result["maximum_line_count"] == 3
    assert {finding["code"] for finding in result["findings"]} == {
        "too_many_lines",
        "cue_overlap",
        "cue_outside_media",
    }


@pytest.mark.asyncio
async def test_validate_subtitles_passes_bottom_safe_ass_style(monkeypatch, tmp_path):
    subtitle = tmp_path / "project" / "final.ass"
    subtitle.parent.mkdir(parents=True)
    subtitle.write_text(
        (
            "[Script Info]\nPlayResY: 1080\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, Outline, Shadow, Alignment, MarginL, MarginR, MarginV\n"
            "Style: CleanBottom,Arial,20,1,0,2,40,40,80\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:00.00,0:00:02.00,CleanBottom,,0,0,0,,First line\n"
            "Dialogue: 0,0:00:02.00,0:00:04.00,CleanBottom,,0,0,0,,Second line\n"
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )

    result = json.loads(await media_tools._validate_subtitles_handler(
        entity_id="entity-1",
        subtitle_path="project/final.ass",
        media_duration_seconds=4,
        max_lines=2,
        min_margin_v=28,
    ))

    assert result["verdict"] == "pass"
    assert result["findings"] == []
    assert result["style_evidence"]["CleanBottom"] == {
        "font_size": 20,
        "outline": 1,
        "shadow": 0,
        "alignment": 2,
        "margin_v": 80,
        "bottom_safe": True,
    }


@pytest.mark.asyncio
async def test_validate_subtitles_requires_media_duration_or_media_path(monkeypatch, tmp_path):
    subtitle = tmp_path / "project" / "final.srt"
    subtitle.parent.mkdir(parents=True)
    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nLine\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )

    result = json.loads(await media_tools._validate_subtitles_handler(
        entity_id="entity-1",
        subtitle_path="project/final.srt",
    ))

    assert result["status"] == "error"
    assert result["code"] == "validate_subtitles_failed"
    assert "media_path or media_duration_seconds is required" in result["error"]


@pytest.mark.asyncio
async def test_validate_subtitles_reports_blank_non_positive_and_unsafe_ass_styles(
    monkeypatch,
    tmp_path,
):
    subtitle = tmp_path / "project" / "unsafe.ass"
    subtitle.parent.mkdir(parents=True)
    subtitle.write_text(
        (
            "[Script Info]\nPlayResY: 1080\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, Alignment, MarginL, MarginR, MarginV\n"
            "Style: Unsafe,Arial,42,7,40,40,10\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.00,0:00:01.00,Unsafe,,0,0,0,,\n"
            "Dialogue: 0,0:00:02.00,0:00:03.00,Missing,,0,0,0,,Visible\n"
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )

    result = json.loads(await media_tools._validate_subtitles_handler(
        entity_id="entity-1",
        subtitle_path="project/unsafe.ass",
        media_duration_seconds=4,
        min_margin_v=28,
    ))

    assert result["verdict"] == "fail"
    assert {finding["code"] for finding in result["findings"]} == {
        "blank_cue",
        "non_positive_duration",
        "ass_style_not_bottom_safe",
        "ass_style_missing",
    }
    assert result["style_evidence"]["Unsafe"] == {
        "font_size": 42,
        "outline": None,
        "shadow": None,
        "alignment": 7,
        "margin_v": 10,
        "bottom_safe": False,
    }


@pytest.mark.asyncio
async def test_validate_subtitles_probes_media_duration(monkeypatch, tmp_path):
    subtitle = tmp_path / "project" / "final.vtt"
    media = tmp_path / "project" / "final.mp4"
    subtitle.parent.mkdir(parents=True)
    subtitle.write_text(
        "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nLine\n",
        encoding="utf-8",
    )
    media.write_bytes(b"video")
    captured = {}

    async def fake_probe(ffprobe, path):
        captured.update(ffprobe=ffprobe, path=path)
        return {"decodable": True, "duration_seconds": 2.0, "has_video": True}

    monkeypatch.setattr(
        "packages.core.services.entity_fs.get_entity_root",
        lambda _entity_id: str(tmp_path),
    )
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_probe_media_report", fake_probe)

    result = json.loads(await media_tools._validate_subtitles_handler(
        entity_id="entity-1",
        subtitle_path="project/final.vtt",
        media_path="project/final.mp4",
    ))

    assert result["verdict"] == "pass"
    assert result["media_duration_seconds"] == 2.0
    assert captured == {"ffprobe": "/usr/bin/ffprobe", "path": str(media)}


@pytest.mark.asyncio
async def test_merge_videos_accepts_single_clip_for_clean_master(tmp_path, monkeypatch):
    captured: dict = {}
    output = tmp_path / "final" / "clean-picture-master.mp4"

    async def fake_resolve_video_inputs(**kwargs):
        captured["resolve_paths"] = kwargs["paths"]
        return [
            media_tools.VideoInput(
                source_type="path",
                source_id=None,
                rel_path="project/clips/shot-01.mp4",
                abs_path=str(tmp_path / "shot-01.mp4"),
            )
        ]

    async def fake_merge_video_files(**kwargs):
        captured["input_count"] = len(kwargs["inputs"])
        captured["include_source_audio"] = kwargs["include_source_audio"]
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"clean")
        return (
            str(output),
            "project/final/clean-picture-master.mp4",
            "clean-picture-master.mp4",
            [
                {
                    "fs_path": "project/clips/shot-01.mp4",
                    "duration_seconds": 5.0,
                    "has_audio": True,
                    "source_audio_used": False,
                }
            ],
            5.0,
            "doc_clean",
        )

    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_resolve_video_inputs", fake_resolve_video_inputs)
    monkeypatch.setattr(media_tools, "_merge_video_files", fake_merge_video_files)

    payload = json.loads(
        await media_tools._merge_videos_handler(
            entity_id="entity123",
            user_id="user123",
            video_paths=["project/clips/shot-01.mp4"],
            output_name="project/final/clean-picture-master.mp4",
            include_source_audio=False,
        )
    )

    assert payload["status"] == "completed"
    assert payload["document_id"] == "doc_clean"
    assert payload["fs_path"] == "project/final/clean-picture-master.mp4"
    assert payload["source_audio_stripped"] is True
    # The master's audio is silence merge_videos wrote, so a review need not measure it.
    assert payload["audio_track"] == "generated_silence"
    assert captured["resolve_paths"] == ["project/clips/shot-01.mp4"]
    assert captured["input_count"] == 1
    assert captured["include_source_audio"] is False


def test_image_response_json_surfaces_non_json_bodies():
    from packages.core.ai.tools.extended_tools import _image_response_json

    class _Resp:
        def __init__(self, status_code, text):
            self.status_code = status_code
            self.text = text

        def json(self):
            import json as _json

            return _json.loads(self.text)

    data, err = _image_response_json(_Resp(200, '{"ok": true}'), provider="OpenAI")
    assert data == {"ok": True} and err == ""

    # Empty body (gateway timeout) — the exact shape behind the staging
    # "Expecting value: line 1 column 1 (char 0)" failure.
    data, err = _image_response_json(_Resp(524, ""), provider="OpenAI")
    assert data == {}
    assert "HTTP 524" in err and "empty body" in err

    # HTML error page from an edge proxy.
    data, err = _image_response_json(_Resp(502, "<html>Bad gateway</html>"), provider="Google")
    assert data == {}
    assert "HTTP 502" in err and "<html>" in err


def test_image_references_accept_files_picked_from_knowledge():
    from packages.core.ai.tools.extended_tools import _coerce_image_reference_urls

    picked = [
        {"document_id": "doc-1", "name": "workspace.png", "fs_path": "Brand/workspace.png", "viewer_url": "/viewer/doc-1"},
        {"document_id": "doc-2", "url": "https://example.com/logo.png"},
        {"document_id": "doc-3"},  # nothing usable: dropped, not stringified
    ]
    assert _coerce_image_reference_urls(reference_urls=picked, reference_url="/api/v1/fs/e/post.png") == [
        "/api/v1/fs/e/post.png", "Brand/workspace.png", "https://example.com/logo.png",
    ]


@pytest.mark.asyncio
async def test_transcribe_video_accepts_a_narration_audio_file(monkeypatch, tmp_path):
    """Subtitles are timed from the narration take itself, which is audio only."""
    source = tmp_path / "narration.wav"
    source.write_bytes(b"wav")

    async def resolve(**_kwargs):
        return "video-producer/narration.wav", str(source), False

    async def probe(_ffprobe, _path):
        return {"has_video": False, "has_audio": True, "duration_seconds": 20.0}

    async def run(args, **_kwargs):
        Path(args[-1]).write_bytes(b"mp3")
        return "", ""

    async def transcribe(**_kwargs):
        return SimpleNamespace(
            text="Your solo company", model="openai/whisper-1",
            segments=[{"start": 0.2, "end": 1.9, "text": "Your solo company"}],
        )

    monkeypatch.setattr(media_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(media_tools, "_resolve_video_analysis_source", resolve)
    monkeypatch.setattr(media_tools, "_probe_media_report", probe)
    monkeypatch.setattr(media_tools, "_run_process", run)
    monkeypatch.setattr(media_tools, "_transcribe_narration_audio", transcribe)

    result = json.loads(await media_tools._transcribe_video_handler(
        entity_id="entity-1", user_id="user-1", input_path="video-producer/narration.wav",
    ))
    assert result["status"] == "completed", result
    assert result["segments"] == [{"start": 0.2, "end": 1.9, "text": "Your solo company"}]
    # Asking up to the video's length (a little past the take) means its end.
    longer = json.loads(await media_tools._transcribe_video_handler(
        entity_id="entity-1", user_id="user-1", input_path="video-producer/narration.wav",
        start_seconds=0, end_seconds=20.4,
    ))
    assert longer["status"] == "completed" and longer["end_seconds"] == 20.0

    # A file that is neither video nor audio is still refused.
    other = tmp_path / "notes.txt"
    other.write_bytes(b"text")

    async def resolve_text(**_kwargs):
        return "notes.txt", str(other), False

    monkeypatch.setattr(media_tools, "_resolve_video_analysis_source", resolve_text)
    refused = json.loads(await media_tools._transcribe_video_handler(
        entity_id="entity-1", user_id="user-1", input_path="notes.txt",
    ))
    assert refused["status"] == "error"


def test_ass_times_are_normalized_before_burning(tmp_path):
    assert media_tools._ass_timestamp("0:00:17.50") == "0:00:17.50"
    assert media_tools._ass_timestamp("0:17.50") == "0:00:17.50"
    assert media_tools._ass_timestamp("1:02.5") == "0:01:02.50"
    assert media_tools._ass_timestamp("17.5") == "0:00:17.50"
    assert media_tools._ass_timestamp("1:00:03,25") == "1:00:03.25"

    source = tmp_path / "subtitles.ass"
    source.write_text(
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:17.50,0:00:20.00,Title,,0,0,0,,Manor AI, the end\n"
    )
    out = tmp_path / "burn"
    out.mkdir()
    copy = media_tools._burnable_ass_copy(str(source), str(out))
    text = open(copy).read()
    assert "Dialogue: 0,0:00:17.50,0:00:20.00,Title,,0,0,0,,Manor AI, the end" in text


def test_a_multi_style_ass_keeps_its_styles_even_with_an_override(tmp_path):
    two_styles = tmp_path / "titled.ass"
    two_styles.write_text("[V4+ Styles]\nStyle: Caption,Inter,64\nStyle: Title,Inter,86\n")
    one_style = tmp_path / "plain.ass"
    one_style.write_text("[V4+ Styles]\nStyle: Default,Inter,48\n")
    override = {"font_size": 64, "alignment": 2}

    # Forcing one style would put every title at the bottom as a caption.
    assert "force_style=" not in media_tools._subtitles_filter_value(str(two_styles), override)
    # A single-style file still takes an explicit override.
    assert "Fontsize=64" in media_tools._subtitles_filter_value(str(one_style), override)


@pytest.mark.asyncio
@pytest.mark.parametrize('field', ['source_start', 'sourceStart'])
async def test_composed_narration_offset_survives_resolve_and_editable_recipe(tmp_path, monkeypatch, field):
    (tmp_path / 'narration.wav').write_bytes(b'probe fixture')

    async def probe(_ffprobe, _path):
        return {'duration_seconds': 22.16, 'has_audio': True}

    monkeypatch.setattr(media_tools, '_probe_media', probe)
    timeline = {'audio_tracks': [{
        'id': 'last-phrase', 'type': 'narration', 'path': 'narration.wav',
        'start': 27, 'end_source': 'probe_duration', field: 19.85,
    }]}
    tracks = await media_tools._resolve_timeline_audio_tracks(
        ffprobe='ffprobe', entity_root=str(tmp_path), entity_id='entity123',
        timeline=timeline, enabled=True,
    )
    assert tracks[0].source_start == 19.85
    assert tracks[0].duration == pytest.approx(2.31)
    assert tracks[0].end == pytest.approx(29.31)
    cues = media_tools._editor_recipe_audio_cues(
        entity_id='entity123', timeline=timeline, audio_tracks=tracks,
        documents_by_path={}, duration=30,
    )
    assert cues[0]['sourceStart'] == 19.85
    assert cues[0]['sourceEnd'] == 22.16
    assert cues[0]['assetDuration'] == 22.16


@pytest.mark.asyncio
@pytest.mark.parametrize('offset,extra', [
    (-1, {}), (float('nan'), {}), (float('inf'), {}), (5, {}),
    (4.5, {'end': 2}), (2, {'loop': True}),
])
async def test_composed_narration_rejects_invalid_source_windows(tmp_path, monkeypatch, offset, extra):
    (tmp_path / 'narration.wav').write_bytes(b'probe fixture')

    async def probe(_ffprobe, _path):
        return {'duration_seconds': 5, 'has_audio': True}

    monkeypatch.setattr(media_tools, '_probe_media', probe)
    with pytest.raises(ValueError):
        await media_tools._resolve_timeline_audio_tracks(
            ffprobe='ffprobe', entity_root=str(tmp_path), entity_id='entity123',
            timeline={'audio_tracks': [{
                'id': 'phrase', 'type': 'narration', 'path': 'narration.wav',
                'start': 0, 'end': 1, 'source_start': offset, **extra,
            }]}, enabled=True,
        )


@pytest.mark.asyncio
async def test_loudness_normalization_of_a_non_audio_input_is_settled_as_no_effect(tmp_path, monkeypatch):
    """The input check runs before the output directory exists: the handler
    proves the failed call changed nothing, instead of an uncertain effect."""
    from packages.core.ai.runtime.receipts import runtime_tool_effect_state
    from packages.core.services import entity_fs

    async def resolve(_root, rel):
        return str(tmp_path / rel)

    async def base_dir(**_kwargs):
        return ''

    monkeypatch.setattr(media_tools.shutil, 'which', lambda name: f'/usr/bin/{name}')
    monkeypatch.setattr(entity_fs, 'get_entity_root', lambda _entity: str(tmp_path))
    monkeypatch.setattr(media_tools, '_workspace_media_base_dir', base_dir)
    monkeypatch.setattr(media_tools, '_resolve_entity_file', resolve)
    arguments = {'input_path': 'renders/final-en.srt', 'output_name': 'audio/mix.wav'}
    result = await media_tools._normalize_audio_loudness_handler(entity_id='entity123', **arguments)

    assert 'Unsupported audio extension' in json.loads(result)['error']
    assert not (tmp_path / 'audio').exists()
    assert runtime_tool_effect_state('normalize_audio_loudness', arguments, result).value == 'none'


def _with_reference(fake_profile):
    """A narrator-profile fake as provenance: the profile, from an unpinned (random) voice."""
    async def provenance(**kwargs):
        return await fake_profile(**kwargs), None
    return provenance


@pytest.mark.asyncio
@pytest.mark.parametrize("target, frames", [(None, 30), (1.5, 45), (0.6, 18)])
async def test_a_merged_master_is_exactly_its_length(tmp_path, target, frames):
    """Joined clips start their picture late and carry longer audio: the master ends as one length."""
    from packages.core.ai.tools.media_tools import _conform_merged_video, _count_video_frames

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg is not installed")
    for name, seconds in (("a.mp4", 0.47), ("b.mp4", 0.5)):
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                        f"testsrc=size=160x120:rate=30:duration={seconds}", "-f", "lavfi", "-i",
                        "anullsrc=r=48000:cl=stereo", "-c:v", "libx264", "-c:a", "aac", "-t", str(seconds + 0.05),
                        str(tmp_path / name)], check=True)
    (tmp_path / "list.txt").write_text(f"file '{tmp_path / 'a.mp4'}'\nfile '{tmp_path / 'b.mp4'}'\n")
    joined, master = tmp_path / "joined.mp4", tmp_path / "master.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(tmp_path / "list.txt"),
                    "-c", "copy", str(joined)], check=True)

    seconds = await _conform_merged_video(
        ffmpeg="ffmpeg", ffprobe="ffprobe", source=str(joined), output=str(master), fps=30, crf=28,
        preset="ultrafast", target_seconds=target, has_audio=True, timeout_seconds=60,
    )

    probed = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=duration", "-of", "json", str(master)],
        capture_output=True, text=True, check=True).stdout)
    assert seconds == frames / 30
    assert await _count_video_frames("ffprobe", str(master)) == frames
    # The picture, the audio and the file all end at the same moment.
    assert {round(float(s["duration"]), 3) for s in probed["streams"]} == {round(seconds, 3)}
    assert round(float(probed["format"]["duration"]), 3) == round(seconds, 3)


@pytest.mark.asyncio
async def test_a_rendered_mix_never_clips_even_without_normalization(tmp_path):
    """Tracks summed at full level can clip; the final mix is capped below it all the same."""
    from packages.core.ai.tools.media_tools import (
        FINAL_MIX_TRUE_PEAK_DBTP, _apply_two_pass_loudnorm, _measure_encoded_true_peak,
    )

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg is not installed")
    loud, silent_picture = tmp_path / "loud.mp4", tmp_path / "picture.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=30:duration=2",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-af", "aformat=sample_fmts=fltp,volume=12dB",
                    "-c:v", "libx264", "-c:a", "aac", "-shortest", str(loud)], check=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=30:duration=1",
                    "-c:v", "libx264", str(silent_picture)], check=True)
    assert await _measure_encoded_true_peak(
        ffmpeg="ffmpeg", input_path=str(loud), total_duration=2) > FINAL_MIX_TRUE_PEAK_DBTP

    await _apply_two_pass_loudnorm(ffmpeg="ffmpeg", input_path=str(loud), config={}, total_duration=2)
    await _apply_two_pass_loudnorm(ffmpeg="ffmpeg", input_path=str(silent_picture), config={}, total_duration=1)

    assert await _measure_encoded_true_peak(
        ffmpeg="ffmpeg", input_path=str(loud), total_duration=2) <= FINAL_MIX_TRUE_PEAK_DBTP
    assert silent_picture.stat().st_size > 0


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")
@pytest.mark.asyncio
async def test_probe_still_spans_finds_an_unchanging_picture_and_its_open_end(tmp_path):
    """A product demo that holds one page while narration runs reads as a slideshow; QA needs the span."""
    video = tmp_path / "still-then-moving-then-still.mp4"
    await media_tools._run_process(
        [
            shutil.which("ffmpeg"), "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=white:s=320x180:r=25:d=3",
            "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=2",
            "-f", "lavfi", "-i", "color=c=gray:s=320x180:r=25:d=3",
            "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1[v]", "-map", "[v]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video),
        ],
        timeout_seconds=60,
    )

    stillness = await media_tools._probe_still_spans(
        shutil.which("ffmpeg"), str(video), duration_seconds=8.0, min_seconds=2.0,
    )

    starts = [round(span["start"]) for span in stillness["still_spans"]]
    assert starts == [0, 5]
    # The last still runs to the end of the file, which freezedetect never closes itself.
    assert stillness["still_spans"][-1]["end"] == 8.0
    assert 2.5 <= stillness["longest_still_seconds"] <= 3.0
