"""Where a produced file is filed in Knowledge when no Workspace owns it.

Staging 11-30: one account's Knowledge had 35 top-level folders, most of them
names an agent made up, and 287 files loose at the top.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import select

from packages.core.models.base import generate_ulid
from packages.core.models.document import Document, DocumentFolder
from packages.core.models.task import Conversation
from packages.core.services.knowledge_file_homes import HOME_ROOTS, PLACED_BY_A_PERSON, is_produced_source
from packages.core.services.knowledge_sync import ensure_folder_path, sync_file_to_knowledge

ROOT = Path(__file__).resolve().parents[1]


async def _folder_path(db, folder_id: str | None) -> str:
    names: list[str] = []
    while folder_id:
        folder = await db.get(DocumentFolder, folder_id)
        names.append(folder.name)
        folder_id = folder.parent_id
    return "/".join(reversed(names))


@pytest.mark.asyncio
async def test_a_produced_file_is_filed_in_its_home_and_never_at_the_top_level(db_session, monkeypatch, tmp_path):
    from packages.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "MANOR_FS_ENABLED", True)
    monkeypatch.setattr(settings, "MANOR_FS_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "DEPLOYMENT_MODE", "oss")

    entity_id, user_id = generate_ulid(), generate_ulid()
    chat = Conversation(
        id=generate_ulid(), entity_id=entity_id, user_id=user_id, title="Stickman film", channel="web", scope="channel",
    )
    db_session.add(chat)
    await db_session.commit()
    entity_root = tmp_path / entity_id
    # The one top-level folder a person made.
    await ensure_folder_path(entity_id, "Reports", owner_id=user_id, db=db_session)
    await db_session.commit()

    async def filed(rel_path: str, **kwargs) -> str:
        target = entity_root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rel_path, encoding="utf-8")
        result = await sync_file_to_knowledge(
            entity_id=entity_id, abs_path=str(target), entity_root=str(entity_root), created_by=user_id,
            user_id=user_id, force=True, db=db_session, commit=True, **kwargs,
        )
        assert result.synced and result.document_id, result.reason
        return await _folder_path(db_session, (await db_session.get(Document, result.document_id)).folder_id)

    in_chat = {"conversation_id": chat.id}
    # A Chat's file, in a generator's default place: straight into the Chat's folder.
    assert await filed("poster.png", source="ai_generated", **in_chat) == "Chat sessions/Stickman film"
    assert await filed("images/cover.png", source="ai_generated", **in_chat) == "Chat sessions/Stickman film"
    # A folder the agent made up is kept, below the Chat's folder.
    assert await filed("stickman_120s/clips/a.mp4", source="ai_generated", **in_chat) == (
        "Chat sessions/Stickman film/stickman_120s/clips"
    )
    assert await filed("stickman_120s/notes.md", source="bash", **in_chat) == "Chat sessions/Stickman film/stickman_120s"
    # Any producer, known or not yet written, gets a home.
    for source in ("sandbox", "mcp", "elevenlabs", "external_agent", "tool_of_next_year"):
        assert is_produced_source(source)
        assert await filed(f"from-{source}.txt", source=source, **in_chat) == "Chat sessions/Stickman film"
    # No Chat (a scheduled job, an email attachment): Unfiled, with the folder it named.
    assert await filed("digest.md", source="ai_generated") == "Unfiled"
    assert await filed("exports/2026/digest.csv", source="sandbox") == "Unfiled/exports/2026"
    # Written into a folder the person already has: there, and below it.
    assert await filed("Reports/q3.md", source="ai_generated", **in_chat) == "Reports"
    assert await filed("reports/2026/q4.md", source="bash", **in_chat) == "Reports/2026"
    # A code project is under Code whatever made it and whichever Chat asked; "code" is the same folder.
    assert await filed("tower/index.html", source="ai_generated", home_root="Code", **in_chat) == "Code/tower"
    assert await filed("Code/guess/guess.html", source="external_agent", **in_chat) == "Code/guess"
    assert await filed("code/guess/app.js", source="bash", **in_chat) == "Code/guess"
    # A person's own file keeps the folders it is in, at the top level too.
    assert not is_produced_source("upload")
    assert await filed("Family/photo.png", source="upload") == "Family"
    assert await filed("loose.md", source="manual") == ""

    # The whole point: Manor made no top-level folder outside its homes, and left no file loose.
    top_level = set((await db_session.execute(select(DocumentFolder.name).where(
        DocumentFolder.entity_id == entity_id, DocumentFolder.parent_id.is_(None),
    ))).scalars())
    assert top_level == {"Reports", "Family", "Chat sessions", "Unfiled", "Code"}
    assert top_level - {"Reports", "Family"} <= HOME_ROOTS
    loose = (await db_session.execute(select(Document.fs_path).where(
        Document.entity_id == entity_id, Document.folder_id.is_(None),
    ))).scalars().all()
    assert loose == ["loose.md"]

    # A file already in Knowledge stays where its owner has it when an agent writes it again.
    assert await filed("loose.md", source="ai_generated", **in_chat) == ""


def test_no_code_names_a_top_level_knowledge_folder_of_its_own():
    """A new producer files through ``knowledge_file_homes``; it does not make a top-level folder by name.

    Reads every call that creates a Knowledge folder from a literal path and
    checks the first folder is one of the homes. A new home is added to
    ``HOME_ROOTS`` on purpose, not in a call site.
    """
    call = re.compile(r"ensure_folder_path\(\s*[\w.]+\s*,\s*f?[\"']([^\"'/{]+)")
    found: dict[str, str] = {}
    for base in ("packages", "apps/api"):
        for path in (ROOT / base).rglob("*.py"):
            for name in call.findall(path.read_text(encoding="utf-8")):
                found[name] = str(path.relative_to(ROOT))
    assert not {name: where for name, where in found.items() if name not in HOME_ROOTS}
    # The sources that keep the folders they are in are the ones a person stands behind.
    assert PLACED_BY_A_PERSON == {
        "manual", "upload", "chat_upload", "url", "google_drive", "blueprint", "startup_backfill", "filesystem_reconcile",
    }
