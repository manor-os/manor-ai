"""Filing what was produced before the homes into them (``knowledge_refile``).

Staging 12-01: one account's Knowledge had 35 top-level folders, 26 of them
made by an agent, and 192 produced files in no folder.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from packages.core.models.base import generate_ulid
from packages.core.models.code_project import CodeProject
from packages.core.models.document import Document, DocumentFolder
from packages.core.models.task import Conversation
from packages.core.services import knowledge_refile
from packages.core.services.knowledge_file_homes import HOME_ROOTS

T0 = datetime(2026, 9, 11, 16, 42, tzinfo=timezone.utc)


class _Account:
    """One account as it was left before the homes: rows only, no files on disk."""

    def __init__(self, db):
        self.db, self.entity_id, self.owner = db, generate_ulid(), generate_ulid()

    async def folder(self, name, *, parent=None, shared=False, at=T0, visibility=None):
        row = DocumentFolder(
            id=generate_ulid(), entity_id=self.entity_id, name=name, parent_id=parent.id if parent else None,
            owner_id=None if shared else self.owner, visibility=visibility or ("entity" if shared else "private"),
            created_at=at,
        )
        self.db.add(row)
        await self.db.flush()
        return row

    async def file(self, path, *, folder=None, source="ai_generated", chat=None, owner="self", at=None, visibility="private"):
        row = Document(
            id=generate_ulid(), entity_id=self.entity_id, name=path.rsplit("/", 1)[-1], fs_path=path, file_type="txt",
            mime_type="text/plain", source=source, folder_id=folder.id if folder else None,
            owner_id=self.owner if owner == "self" else owner, visibility=visibility,
            created_at=at or T0 + timedelta(seconds=5),
            metadata_={"origin": {"conversation_id": chat.id}} if chat else None,
        )
        self.db.add(row)
        await self.db.flush()
        return row

    async def tree(self) -> dict[str, str]:
        """Every folder and file by the path a person browses it at."""
        folders = {row.id: row for row in (await self.db.execute(
            select(DocumentFolder).where(DocumentFolder.entity_id == self.entity_id)
        )).scalars()}

        def path(folder_id):
            names = []
            while folder_id:
                names.append(folders[folder_id].name)
                folder_id = folders[folder_id].parent_id
            return "/".join(reversed(names))

        found = {path(row.id): "folder" for row in folders.values()}
        for doc in (await self.db.execute(select(Document).where(Document.entity_id == self.entity_id))).scalars():
            found["/".join(part for part in (path(doc.folder_id), doc.name) if part)] = "file"
        return found


@pytest.mark.asyncio
async def test_what_an_agent_left_at_the_top_is_filed_in_its_home_and_a_persons_own_is_left(db_session, monkeypatch):
    async def no_cache(*_args, **_kwargs):
        return None

    monkeypatch.setattr(knowledge_refile, "bump_tool_cache_version", no_cache)
    account = _Account(db_session)
    chat = Conversation(
        id=generate_ulid(), entity_id=account.entity_id, user_id=account.owner, title="Tower defense", channel="web",
        scope="channel",
    )
    db_session.add(chat)

    # Made by an agent: every file produced, the folder made moments before its first file.
    film = await account.folder("stickman_120s", shared=True)
    await account.file("stickman_120s/clips/a.mp4", folder=await account.folder("clips", parent=film, shared=True), visibility="entity")
    await account.file("stickman_120s/notes.md", folder=film, source="bash", visibility="entity")
    await account.file("agent-abc12345/game.html", folder=await account.folder("agent-abc12345"), source="external_agent", chat=chat)
    await account.file("one-shape/index.html", folder=await account.folder("one-shape"))
    db_session.add(CodeProject(entity_id=account.entity_id, name="One shape", root_path="one-shape", profile="generic"))
    # "code" next to "Code": one place.
    code = await account.folder("Code", visibility="entity")
    await account.file("Code/guess/guess.html", folder=await account.folder("guess", parent=code), source="external_agent")
    lower = await account.folder("code", shared=True)
    await account.file("code/landing/index.html", folder=await account.folder("landing", parent=lower, shared=True), visibility="entity")
    # A name already taken where the folder would go: it stays where it is.
    unfiled = await account.folder("Unfiled")
    await account.folder("videos", parent=unfiled)
    await account.file("Videos/take.mp4", folder=await account.folder("Videos"))

    # A person's own: made long before its files, holding an upload, empty, or a Workspace's.
    await account.file("Reports/q3.md", folder=await account.folder("Reports", at=T0 - timedelta(days=3)))
    family = await account.folder("Family")
    await account.file("Family/photo.png", folder=family, source="upload")
    await account.file("Family/caption.md", folder=family)
    await account.folder("personal")
    await account.file("Interview/plan.md", folder=await account.folder("Interview", shared=True, visibility="workspace"))

    # Files in no folder.
    await account.file("images/cover.png", chat=chat)
    await account.file("digest.md", source="sandbox")
    await account.file("lyrics.txt", source="upload")
    await account.file("orphan.md", owner=None, visibility="entity")
    await account.file("Workspaces/_by_id/W1/brief.md")
    await db_session.flush()
    before = await account.tree()

    plan = await knowledge_refile.plan_refile(db_session, account.entity_id)
    # A dry run: it says what would happen and writes nothing.
    assert await account.tree() == before
    assert {move.name: (move.home, move.where) for move in plan.moves if move.kind == "folder"} == {
        "stickman_120s": ("unfiled", "Unfiled (shared)/stickman_120s"),
        "agent-abc12345": ("chat", "Chat sessions/Tower defense/agent-abc12345"),
        "one-shape": ("code", "Code/one-shape"),
        "code": ("merge", "Code"),
        "Videos": ("unfiled", "Unfiled/Videos"),
    }
    assert {kept.name: kept.reason for kept in plan.kept} == {
        "Reports": "not made for its first file", "Family": "holds a file a person put there", "personal": "empty",
        "Interview": "belongs to a Workspace",
    }
    assert plan.loose_kept == {"a person put it there": 1, "no owner to file it for": 1}
    assert plan.summary()["loose_files_by_home"] == {"chat": 1, "unfiled": 1}

    record = await knowledge_refile.apply_refile(db_session, plan, actor_user_id=account.owner)
    after = await account.tree()
    for path in (
        "Unfiled/stickman_120s/clips/a.mp4", "Unfiled/stickman_120s/notes.md",
        "Chat sessions/Tower defense/agent-abc12345/game.html", "Chat sessions/Tower defense/cover.png",
        "Code/one-shape/index.html", "Code/landing/index.html", "Code/guess/guess.html", "Unfiled/digest.md",
        # Untouched: a person's own folders and files, and the folder whose name was taken.
        "Reports/q3.md", "Family/photo.png", "Family/caption.md", "personal", "Interview/plan.md", "lyrics.txt",
        "orphan.md", "Videos/take.mp4", "brief.md",
    ):
        assert path in after, path
    assert [item["name"] for item in record["skipped"]] == ["Videos"]
    top = {
        (row.name, row.owner_id is None) for row in (await db_session.execute(select(DocumentFolder).where(
            DocumentFolder.entity_id == account.entity_id, DocumentFolder.parent_id.is_(None),
        ))).scalars()
    }
    # The shared folder went to a shared home: nobody who could see it lost it. "code" is gone into "Code".
    assert top == {
        ("Code", False), ("Chat sessions", False), ("Unfiled", False), ("Unfiled", True), ("Videos", False),
        ("Reports", False), ("Family", False), ("personal", False), ("Interview", True),
    }
    assert {name for name, _ in top} - {"Videos", "Reports", "Family", "personal", "Interview"} <= HOME_ROOTS
    # Nothing left to do: a second pass moves nothing but the folder it could not place.
    again = await knowledge_refile.plan_refile(db_session, account.entity_id)
    assert [move.name for move in again.moves] == ["Videos"]

    # The person moves one file somewhere else; undoing the run leaves that file where they put it.
    digest = (await db_session.execute(select(Document).where(
        Document.entity_id == account.entity_id, Document.name == "digest.md",
    ))).scalar_one()
    digest.folder_id = family.id
    await db_session.flush()
    restored = await knowledge_refile.undo_refile(db_session, account.entity_id, record["batch"])
    undone = await account.tree()
    assert "Family/digest.md" in undone and restored["documents"] == 1
    # Everything else is where it was, and the folders the run made are gone again.
    assert {path for path in undone if path != "Family/digest.md"} == {path for path in before if path != "digest.md"}
    with pytest.raises(LookupError):
        await knowledge_refile.undo_refile(db_session, account.entity_id, "no-such-batch")
