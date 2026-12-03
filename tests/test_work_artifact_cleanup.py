from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core import database
from packages.core.config import get_settings
from packages.core.models.base import generate_ulid
from packages.core.models.document import Document
from packages.core.models.task import Task
from packages.core.models.workflow import WorkflowProject
from packages.core.services import work_artifact_cleanup

OLD = datetime.now(timezone.utc) - timedelta(days=30)
WORKSPACE = "01WORKARTIFACTWS0000000001"
HOME = f"Workspaces/_by_id/{WORKSPACE}/"


def _doc(entity: str, path: str, *, tool: str = "normalize_audio_loudness", role: str = "audio",
         when: datetime | None = OLD, workspace: str | None = WORKSPACE, task: str | None = None,
         delivered: bool = False) -> Document:
    path = HOME + path
    artifact = {"role": role, **({"delivered": True} if delivered else {})}
    stamps = {"created_at": when, "updated_at": when} if when else {}
    return Document(
        id=generate_ulid(), entity_id=entity, name=path.rsplit("/", 1)[-1], fs_path=path,
        file_type=path.rsplit(".", 1)[-1], source="ai_generated",
        metadata_={"artifact": artifact, "origin": {"tool_name": tool, "workspace_id": workspace, "task_id": task}},
        **stamps,
    )


@pytest.mark.asyncio
async def test_cleanup_deletes_only_expired_unreferenced_tool_work_files(db_session, tmp_path, monkeypatch):
    entity = generate_ulid()
    done_task, running_task = generate_ulid(), generate_ulid()
    db_session.add_all([
        Task(id=done_task, entity_id=entity, title="episode", status="completed",
             actual_output={"files": [HOME + "audio/in-task-output.wav"]}),
        Task(id=running_task, entity_id=entity, title="episode", status="in_progress"),
    ])

    deleted = {
        "retake": _doc(entity, "audio/retake-1.wav"),
        # Shares a file name with a file a recipe names, in another folder.
        "same_name_elsewhere": _doc(entity, "retakes/in-recipe.wav"),
        "loudness": _doc(entity, "audio/loudness-check.wav", task=done_task),
        "frame": _doc(entity, "qa/frame-01.png", tool="render_frame_samples", role="qa_evidence"),
        # An expired narration timeline does not keep the audio it names.
        "old_timeline": _doc(entity, "audio/old-narration.json", tool="build_narration_timeline",
                             role="intermediate"),
        "old_timeline_audio": _doc(entity, "audio/only-in-old-timeline.wav"),
    }
    kept = {
        "recent": _doc(entity, "audio/recent.wav", when=None),
        "plain_chat": _doc(entity, "audio/plain-chat.wav", workspace=None),
        "delivered": _doc(entity, "audio/delivered.wav", delivered=True),
        "unfinished": _doc(entity, "audio/unfinished.wav", task=running_task),
        "in_recipe": _doc(entity, "audio/in-recipe.wav"),
        # Named by a recipe file that has no Document row of its own.
        "in_copied_recipe": _doc(entity, "projects/ep-1/audio/in-copied-recipe.wav"),
        "in_project": _doc(entity, "audio/in-project.wav"),
        "in_task_output": _doc(entity, "audio/in-task-output.wav", task=done_task),
        # Not made by a tool whose outputs are work files.
        "speech": _doc(entity, "audio/speech.wav", tool="generate_speech"),
        "marked_final": _doc(entity, "audio/marked-final.wav", role="final"),
        "sandbox": _doc(entity, "data/table.csv", tool="sandbox", role="intermediate"),
        "recipe": _doc(entity, "video/final.video-edit.json", tool="compose_video_timeline",
                       role="editor_recipe"),
    }
    db_session.add_all([*deleted.values(), *kept.values()])
    db_session.add(WorkflowProject(
        entity_id=entity, workspace_id=WORKSPACE, project_type="series", project_key="ep-1",
        created_by=generate_ulid(), state={"narration": {"document_id": kept["in_project"].id}},
    ))
    await db_session.commit()

    for doc in (*deleted.values(), *kept.values()):
        target = tmp_path / entity / doc.fs_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"data")
    home = tmp_path / entity / HOME
    (home / "video/final.video-edit.json").write_text(
        json.dumps({"audio_tracks": [{"path": HOME + "audio/in-recipe.wav"}]}), encoding="utf-8",
    )
    (home / "projects/ep-1/final.video-edit.json").write_text(
        json.dumps({"audio_tracks": [{"path": HOME + "projects/ep-1/audio/in-copied-recipe.wav"}]}),
        encoding="utf-8",
    )
    (home / "audio/old-narration.json").write_text(
        json.dumps({"segments": [{"path": HOME + "audio/only-in-old-timeline.wav"}]}), encoding="utf-8",
    )

    settings = get_settings()
    monkeypatch.setattr(settings, "MANOR_FS_ENABLED", True)
    monkeypatch.setattr(settings, "MANOR_FS_ROOT", str(tmp_path))
    monkeypatch.setattr(
        database, "create_worker_session",
        lambda: async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False),
    )

    preview = await work_artifact_cleanup.cleanup_expired_work_artifacts(dry_run=True)
    assert preview["deleted"] == len(deleted)
    assert set(preview["sample_paths"]) == {doc.fs_path for doc in deleted.values()}
    assert all((tmp_path / entity / doc.fs_path).exists() for doc in deleted.values())

    result = await work_artifact_cleanup.cleanup_expired_work_artifacts()

    assert result["ok"] is True, result
    remaining = set((await db_session.execute(
        select(Document.id).where(Document.entity_id == entity)
    )).scalars())
    assert {name for name, doc in deleted.items() if doc.id in remaining} == set()
    assert {name for name, doc in kept.items() if doc.id not in remaining} == set()
    assert [name for name, doc in deleted.items() if (tmp_path / entity / doc.fs_path).exists()] == []
    assert [name for name, doc in kept.items() if not (tmp_path / entity / doc.fs_path).exists()] == []
    assert result["deleted"] == len(deleted)
    assert result["kept_unfinished"] == 1
    assert result["kept_referenced"] == 4


@pytest.mark.asyncio
async def test_cleanup_can_be_disabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "MANOR_WORK_ARTIFACT_CLEANUP_ENABLED", False)

    assert await work_artifact_cleanup.cleanup_expired_work_artifacts() == {"ok": True, "skipped": "disabled"}
