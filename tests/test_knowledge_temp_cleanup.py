from __future__ import annotations

import os

import pytest

from packages.core import config
from packages.core.services import knowledge_temp_cleanup
from packages.core.services.knowledge_temp_cleanup import cleanup_knowledge_temp_on_disk

NOW = 1_800_000_000.0
OLD = NOW - 30 * 86400
RECENT = NOW - 2 * 86400


def _write(path, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"data")
    os.utime(path, (mtime, mtime))


def test_cleanup_deletes_only_expired_files_in_scratch_directories(tmp_path):
    entity = "entity_1"
    root = tmp_path / entity
    workspace = root / "Workspaces" / "_by_id" / "ws_1"

    expired = [
        root / "tmp" / "old.json",
        root / "temp" / "nested" / "old.png",
        root / ".ai" / "temp" / "old.txt",
        root / "sandbox_output" / "old.csv",
        workspace / "tasks" / "task_1" / "tmp" / "frame.png",
    ]
    kept = [
        # Recent scratch, and scratch a Document row points at.
        root / "tmp" / "recent.json",
        workspace / "temp" / "registered.mp4",
        # Old files outside scratch directories.
        root / "campaign" / "brief.md",
        workspace / "tasks" / "task_1" / "videos" / "final.mp4",
        root / "uploads" / "chat" / "tmp" / "input.png",
        # Dependency packages that happen to be named like scratch.
        root / "site" / "node_modules" / "tmp" / "index.js",
        root / ".cache" / "temp" / "thumb.jpg",
    ]
    for path in expired:
        _write(path, OLD)
    for path in kept:
        _write(path, RECENT if path.name == "recent.json" else OLD)

    report = cleanup_knowledge_temp_on_disk(
        str(tmp_path),
        retention_days=7,
        referenced={(entity, "Workspaces/_by_id/ws_1/temp/registered.mp4")},
        now=NOW,
    )

    assert [path for path in expired if path.exists()] == []
    assert [path for path in kept if not path.exists()] == []
    assert report.files_deleted == len(expired)
    assert report.skipped_recent == 1
    assert report.skipped_referenced == 1
    assert report.errors == []
    # Emptied subfolders go; the scratch directory itself stays.
    assert not (root / "temp" / "nested").exists()
    assert (root / "temp").is_dir()


@pytest.mark.asyncio
async def test_scheduled_cleanup_honours_settings(tmp_path, monkeypatch):
    class Settings:
        MANOR_KNOWLEDGE_TEMP_CLEANUP_ENABLED = True
        MANOR_FS_ENABLED = True
        MANOR_KNOWLEDGE_TEMP_RETENTION_DAYS = 7
        MANOR_FS_ROOT = str(tmp_path)

    async def _refs():
        return {("entity_1", "tmp/registered.pdf")}

    monkeypatch.setattr(config, "get_settings", lambda: Settings())
    monkeypatch.setattr(knowledge_temp_cleanup, "load_document_scratch_refs", _refs)

    registered = tmp_path / "entity_1" / "tmp" / "registered.pdf"
    stale = tmp_path / "entity_1" / "tmp" / "stale.pdf"
    _write(registered, 1.0)
    _write(stale, 1.0)

    result = await knowledge_temp_cleanup.cleanup_expired_knowledge_temp_files()

    assert result["ok"] is True
    assert result["retention_days"] == 7
    assert registered.exists()
    assert not stale.exists()

    Settings.MANOR_KNOWLEDGE_TEMP_CLEANUP_ENABLED = False
    _write(stale, 1.0)
    result = await knowledge_temp_cleanup.cleanup_expired_knowledge_temp_files()
    assert result == {"ok": True, "skipped": "disabled"}
    assert stale.exists()


@pytest.mark.asyncio
async def test_scheduled_cleanup_keeps_files_with_a_document_row(
    db_session, tmp_path, monkeypatch,
):
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from packages.core import database
    from packages.core.config import get_settings
    from packages.core.models.document import Document

    entity = "ent_temp_cleanup_0000000001"[:26]
    registered = ["tmp/report.pdf", "Workspaces/_by_id/ws/sandbox_output/chart.png"]
    unregistered = ["temp/stale.bin", "Workspaces/_by_id/ws/sandbox_output/stale.png"]
    # The last two rows are not in a scratch directory: a file merely named
    # tmp, and a folder where "_" would only match as a LIKE wildcard.
    for path in registered + ["notes/tmp.md", "sandboxXoutput/chart.png"]:
        db_session.add(Document(
            entity_id=entity, name=path, fs_path=path, file_type="bin", source="agent",
        ))
    await db_session.commit()

    settings = get_settings()
    monkeypatch.setattr(settings, "MANOR_FS_ENABLED", True)
    monkeypatch.setattr(settings, "MANOR_FS_ROOT", str(tmp_path))
    monkeypatch.setattr(
        database,
        "create_worker_session",
        lambda: async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False),
    )
    for path in registered + unregistered:
        _write(tmp_path / entity / path, 1.0)

    refs = await knowledge_temp_cleanup.load_document_scratch_refs()
    assert {rel for owner, rel in refs if owner == entity} == set(registered)

    result = await knowledge_temp_cleanup.cleanup_expired_knowledge_temp_files()

    assert result["ok"] is True
    assert all((tmp_path / entity / path).exists() for path in registered)
    assert not any((tmp_path / entity / path).exists() for path in unregistered)
