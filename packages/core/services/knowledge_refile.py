"""File what was produced before the homes into them, one account at a time.

``knowledge_file_homes`` gives every file Manor produces a home: a Workspace,
``Code``, the Chat that asked for it, or ``Unfiled``. That holds for new
files. What was produced before it is still where it fell: one account had 35
top-level Knowledge folders, 26 of them made by an agent
(``stickman_120s``, seven ``agent-xxxxxxxx``, ``code`` next to ``Code``), and
192 produced files in no folder at all (staging 12-01).

Three steps, each on one account:

- ``plan_refile`` reads and answers what would move where. Nothing is written.
- ``apply_refile`` does it and keeps where every item was (an audit entry,
  ``knowledge.refile``).
- ``undo_refile`` puts back what that entry names, where it has not been
  moved again since.

Only filing changes (``DocumentFolder.parent_id``, ``Document.folder_id``).
No file moves on disk and no name changes, so every address already handed
out stays valid, as in ``knowledge_file_homes``.

What is touched, and what is not
--------------------------------

A top-level folder is moved only when an agent made it: every file in it was
produced (``is_produced_source``), and it was made within minutes of its
first file. A folder a person made and then had an agent write into was made
earlier; a folder a person moved files into was made later. Either way it is
theirs and stays. So does a folder with a file a person put there, an empty
one, and one that belongs to a Workspace. When in doubt, nothing moves.

Where an agent-made folder goes follows whom it belongs to:

- a code project's folder: ``Code``;
- one whose files all came from one Chat of its owner: that Chat's folder;
- any other: ``Unfiled``, the owner's own, or the shared one for a folder
  the whole account sees (so nobody loses sight of it);
- a folder named like a home in another case (``code``): into that home.

A produced file in no folder goes to the Chat that produced it, else to its
owner's ``Unfiled``. A file a person put at the top level stays there, and so
does one with no owner.
"""
from __future__ import annotations

import collections
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, func, select

from packages.core.models.audit import AuditLog
from packages.core.models.base import generate_ulid
from packages.core.models.code_project import CodeProject
from packages.core.models.document import Document, DocumentFolder
from packages.core.models.task import Conversation
from packages.core.services import conversation_generated_files
from packages.core.services.audit_service import log_action
from packages.core.services.code_projects import NON_WORKSPACE_PROJECTS_DIR
from packages.core.services.knowledge_file_homes import HOME_ROOTS, UNFILED_ROOT, is_produced_source
from packages.core.services.knowledge_sync import ensure_folder_path
from packages.core.services.knowledge_visibility import is_user_visible_path
from packages.core.services.tool_cache_version import bump_tool_cache_version
from packages.core.services.workspace_artifacts import WORKSPACE_FOLDER_ROOT

ACTION = "knowledge.refile"
UNDO_ACTION = "knowledge.refile.undo"
CHAT, CODE, UNFILED, MERGE = "chat", "code", "unfiled", "merge"
#: How long after a folder was made its first file may arrive for the folder to count as made for it.
MADE_FOR_ITS_FILES = timedelta(minutes=10)
_CLOCK_SLACK = timedelta(minutes=1)


@dataclass(frozen=True)
class Move:
    """One folder or file, and the home it goes to."""

    kind: str  # "folder" | "document"
    id: str
    name: str
    home: str
    owner_id: str | None
    conversation_id: str | None = None
    #: ``MERGE``: the folder this one's contents go into; None renames it to ``where``.
    target_id: str | None = None
    files: int = 1
    #: In words, for the dry run.
    where: str = ""


@dataclass(frozen=True)
class Kept:
    name: str
    reason: str
    files: int = 0


@dataclass
class RefilePlan:
    entity_id: str
    moves: list[Move] = field(default_factory=list)
    kept: list[Kept] = field(default_factory=list)
    #: Files in no folder that stay there, by why.
    loose_kept: dict[str, int] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        folders = [move for move in self.moves if move.kind == "folder"]
        documents = [move for move in self.moves if move.kind == "document"]
        return {
            "folders_moved": len(folders),
            "files_in_moved_folders": sum(move.files for move in folders),
            "folders_by_home": dict(collections.Counter(move.home for move in folders)),
            "loose_files_moved": len(documents),
            "loose_files_by_home": dict(collections.Counter(move.home for move in documents)),
            "folders_kept": len(self.kept),
            "loose_files_kept": dict(self.loose_kept),
        }


def _origin(metadata: Any) -> tuple[str | None, str | None]:
    """``(conversation, Workspace)`` a document says it was produced in."""

    origin = metadata.get("origin") if isinstance(metadata, dict) else None
    origin = origin if isinstance(origin, dict) else {}
    conversation, workspace = origin.get("conversation_id"), origin.get("workspace_id")
    return (
        conversation if isinstance(conversation, str) and conversation else None,
        workspace if isinstance(workspace, str) and workspace else None,
    )


def _home_named(name: str) -> str | None:
    """The home ``name`` is, in whatever case; None for any other name."""

    return next((home for home in HOME_ROOTS if home.lower() == name.lower()), None)


async def plan_refile(db, entity_id: str) -> RefilePlan:
    """What would move where in one account. Reads only."""

    folders = (await db.execute(select(DocumentFolder).where(DocumentFolder.entity_id == entity_id))).scalars().all()
    documents = (await db.execute(
        select(
            Document.id, Document.name, Document.folder_id, Document.fs_path, Document.source, Document.owner_id,
            Document.visibility, Document.created_at, Document.metadata_,
        ).where(Document.entity_id == entity_id, Document.is_trashed.is_(False))
    )).all()
    asked_in = {conversation for conversation, _ in (_origin(doc.metadata_) for doc in documents) if conversation}
    conversations = {
        conv.id: conv for conv in (await db.execute(
            select(Conversation).where(Conversation.entity_id == entity_id, Conversation.id.in_(asked_in))
        )).scalars().all()
    } if asked_in else {}
    project_roots = set((await db.execute(
        select(CodeProject.root_path).where(
            CodeProject.entity_id == entity_id, CodeProject.workspace_id.is_(None), CodeProject.archived_at.is_(None),
        )
    )).scalars().all())

    children: dict[str | None, list[DocumentFolder]] = collections.defaultdict(list)
    for folder in folders:
        children[folder.parent_id].append(folder)
    inside: dict[str | None, list[Any]] = collections.defaultdict(list)
    for doc in documents:
        inside[doc.folder_id].append(doc)

    def files_of(folder: DocumentFolder) -> list[Any]:
        found, stack = [], [folder]
        while stack:
            current = stack.pop()
            found.extend(inside[current.id])
            stack.extend(children[current.id])
        return found

    def chat_of(doc: Any, owner_id: str | None) -> Conversation | None:
        """The ordinary Chat of ``owner_id`` that produced ``doc``: the only kind that has a folder."""
        conversation = conversations.get(_origin(doc.metadata_)[0] or "")
        if conversation is None or not owner_id:
            return None
        ordinary = conversation_generated_files.is_ordinary_chat(conversation, entity_id=entity_id, user_id=owner_id)
        return conversation if ordinary else None

    def chat_words(conversation: Conversation) -> str:
        return f"{conversation_generated_files.CHAT_SESSIONS_ROOT}/{conversation_generated_files.folder_title(conversation.title)}"

    def unfiled_words(owner_id: str | None) -> str:
        return UNFILED_ROOT if owner_id else f"{UNFILED_ROOT} (shared)"

    plan = RefilePlan(entity_id)
    top = sorted(children[None], key=lambda folder: (folder.created_at, folder.id))
    for folder in top:
        if folder.name in HOME_ROOTS:
            continue
        files = files_of(folder)
        if not files:
            plan.kept.append(Kept(folder.name, "empty"))
            continue
        if any(not is_produced_source(doc.source) for doc in files):
            plan.kept.append(Kept(folder.name, "holds a file a person put there", len(files)))
            continue
        if folder.visibility == "workspace" or any(_origin(doc.metadata_)[1] for doc in files):
            plan.kept.append(Kept(folder.name, "belongs to a Workspace", len(files)))
            continue
        first = min(doc.created_at for doc in files)
        if not (-_CLOCK_SLACK <= first - folder.created_at <= MADE_FOR_ITS_FILES):
            plan.kept.append(Kept(folder.name, "not made for its first file", len(files)))
            continue
        home = _home_named(folder.name)
        if home is not None:
            # ``code`` next to ``Code``: one place, the one the whole account already sees.
            same = [
                other for other in top
                if other.name == home and other.visibility == "entity" and other.id != folder.id
            ]
            target = same[0].id if len(same) == 1 else None
            plan.moves.append(Move(
                "folder", folder.id, folder.name, MERGE, folder.owner_id, target_id=target, files=len(files), where=home,
            ))
            continue
        if folder.name in project_roots:
            plan.moves.append(Move(
                "folder", folder.id, folder.name, CODE, folder.owner_id, files=len(files),
                where=f"{NON_WORKSPACE_PROJECTS_DIR}/{folder.name}",
            ))
            continue
        chats = {getattr(chat_of(doc, folder.owner_id), "id", None) for doc in files}
        if len(chats) == 1 and None not in chats:
            conversation = conversations[next(iter(chats))]
            plan.moves.append(Move(
                "folder", folder.id, folder.name, CHAT, folder.owner_id, conversation_id=conversation.id,
                files=len(files), where=f"{chat_words(conversation)}/{folder.name}",
            ))
            continue
        plan.moves.append(Move(
            "folder", folder.id, folder.name, UNFILED, folder.owner_id, files=len(files),
            where=f"{unfiled_words(folder.owner_id)}/{folder.name}",
        ))

    kept: collections.Counter[str] = collections.Counter()
    for doc in inside[None]:
        if not doc.fs_path or not is_user_visible_path(doc.fs_path):
            continue  # not in the tree a person browses
        if doc.fs_path.startswith(f"{WORKSPACE_FOLDER_ROOT}/"):
            continue  # a Workspace's own files are filed by its layout
        if not is_produced_source(doc.source):
            kept["a person put it there"] += 1
            continue
        if not doc.owner_id or doc.visibility == "workspace" or _origin(doc.metadata_)[1]:
            kept["no owner to file it for"] += 1
            continue
        conversation = chat_of(doc, doc.owner_id)
        if conversation is not None:
            plan.moves.append(Move(
                "document", doc.id, doc.name, CHAT, doc.owner_id, conversation_id=conversation.id,
                where=chat_words(conversation),
            ))
        else:
            plan.moves.append(Move("document", doc.id, doc.name, UNFILED, doc.owner_id, where=UNFILED_ROOT))
    plan.loose_kept = dict(kept)
    return plan


async def _name_taken(db, entity_id: str, parent_id: str, folder: DocumentFolder) -> bool:
    """Whether ``parent_id`` already holds a folder of this owner with ``folder``'s name (in any case)."""

    owner = DocumentFolder.owner_id.is_(None) if folder.owner_id is None else DocumentFolder.owner_id == folder.owner_id
    return (await db.execute(
        select(DocumentFolder.id).where(
            DocumentFolder.entity_id == entity_id, DocumentFolder.parent_id == parent_id, owner,
            func.lower(DocumentFolder.name) == folder.name.lower(), DocumentFolder.id != folder.id,
        ).limit(1)
    )).scalar_one_or_none() is not None


async def apply_refile(db, plan: RefilePlan, *, actor_user_id: str | None = None) -> dict[str, Any]:
    """Carry out ``plan`` and record where everything was. The caller commits.

    Each item is looked at again as it is now: one that was moved, removed
    or filed since the plan was made is left alone. A folder whose name is
    taken where it would go is left where it is and listed under ``skipped``.
    Returns the record, which ``undo_refile`` reads back by its ``batch``.
    """

    entity_id = plan.entity_id
    existing = set((await db.execute(
        select(DocumentFolder.id).where(DocumentFolder.entity_id == entity_id)
    )).scalars().all())
    record: dict[str, Any] = {
        "batch": generate_ulid(), "folders": [], "documents": [], "renamed": [], "removed": [], "skipped": [],
    }
    homes: dict[tuple[str, str | None, str | None], str | None] = {}

    async def home_of(move: Move) -> str | None:
        key = (move.home, move.owner_id, move.conversation_id)
        if key not in homes:
            found = None
            if move.home == CHAT and move.owner_id and move.conversation_id:
                found = await conversation_generated_files.ensure_conversation_generated_folder(
                    db, entity_id=entity_id, user_id=move.owner_id, conversation_id=move.conversation_id,
                )
            if found is None:
                root = NON_WORKSPACE_PROJECTS_DIR if move.home == CODE else UNFILED_ROOT
                found = await ensure_folder_path(entity_id, root, owner_id=move.owner_id, db=db)
            homes[key] = found
        return homes[key]

    async def into(folder: DocumentFolder, parent_id: str, came_from: str | None) -> None:
        if await _name_taken(db, entity_id, parent_id, folder):
            record["skipped"].append({"id": folder.id, "name": folder.name, "why": "name taken where it would go"})
            return
        folder.parent_id = parent_id
        record["folders"].append({"id": folder.id, "from": came_from, "to": parent_id})

    for move in plan.moves:
        if move.kind == "document":
            doc = await db.get(Document, move.id)
            if doc is None or doc.entity_id != entity_id or doc.folder_id is not None or doc.is_trashed:
                continue
            destination = await home_of(move)
            if destination is not None:
                doc.folder_id = destination
                record["documents"].append({"id": doc.id, "from": None, "to": destination})
            continue
        folder = await db.get(DocumentFolder, move.id)
        if folder is None or folder.entity_id != entity_id or folder.parent_id is not None:
            continue
        if move.home != MERGE:
            destination = await home_of(move)
            if destination is not None and destination != folder.id:
                await into(folder, destination, None)
            continue
        if move.target_id is None:
            record["renamed"].append({"id": folder.id, "from": folder.name, "to": move.where})
            folder.name = move.where
            continue
        for child in (await db.execute(
            select(DocumentFolder).where(DocumentFolder.entity_id == entity_id, DocumentFolder.parent_id == folder.id)
        )).scalars().all():
            await into(child, move.target_id, folder.id)
        for doc in (await db.execute(
            select(Document).where(Document.entity_id == entity_id, Document.folder_id == folder.id)
        )).scalars().all():
            doc.folder_id = move.target_id
            record["documents"].append({"id": doc.id, "from": folder.id, "to": move.target_id})
        await db.flush()
        if await _is_empty(db, entity_id, folder.id):
            record["removed"].append({
                "id": folder.id, "name": folder.name, "owner_id": folder.owner_id, "visibility": folder.visibility,
                "classification": folder.classification, "client_visible": folder.client_visible,
            })
            await db.delete(folder)
    await db.flush()
    now = set((await db.execute(
        select(DocumentFolder.id).where(DocumentFolder.entity_id == entity_id)
    )).scalars().all())
    record["created"] = sorted(now - existing)
    await log_action(
        db, entity_id, ACTION, "knowledge", resource_id=record["batch"], user_id=actor_user_id, details=record,
    )
    await bump_tool_cache_version(entity_id, "documents")
    return record


async def _is_empty(db, entity_id: str, folder_id: str) -> bool:
    held = (await db.execute(
        select(Document.id).where(Document.entity_id == entity_id, Document.folder_id == folder_id).limit(1)
    )).scalar_one_or_none()
    below = (await db.execute(
        select(DocumentFolder.id).where(DocumentFolder.entity_id == entity_id, DocumentFolder.parent_id == folder_id).limit(1)
    )).scalar_one_or_none()
    return held is None and below is None


async def undo_refile(db, entity_id: str, batch: str, *, actor_user_id: str | None = None) -> dict[str, int]:
    """Put back what the run ``batch`` moved. The caller commits.

    Only what is still where that run put it: an item somebody has moved
    since stays where they have it. A folder that run made is removed again
    once nothing is left in it.
    """

    entry = (await db.execute(
        select(AuditLog).where(
            AuditLog.entity_id == entity_id, AuditLog.action == ACTION, AuditLog.resource_id == batch,
        ).limit(1)
    )).scalar_one_or_none()
    if entry is None:
        raise LookupError(f"no re-filing run {batch!r} in this account")
    record = entry.details if isinstance(entry.details, dict) else {}
    restored = {"folders": 0, "documents": 0, "removed_folders": 0}
    for gone in record.get("removed") or []:
        if await db.get(DocumentFolder, gone["id"]) is None:
            db.add(DocumentFolder(
                id=gone["id"], entity_id=entity_id, name=gone["name"], parent_id=None, owner_id=gone.get("owner_id"),
                visibility=gone.get("visibility") or "private", classification=gone.get("classification") or "internal",
                client_visible=bool(gone.get("client_visible")),
            ))
    await db.flush()
    for moved in record.get("folders") or []:
        folder = await db.get(DocumentFolder, moved["id"])
        if folder is not None and folder.entity_id == entity_id and folder.parent_id == moved["to"]:
            folder.parent_id = moved.get("from")
            restored["folders"] += 1
    for moved in record.get("documents") or []:
        doc = await db.get(Document, moved["id"])
        if doc is not None and doc.entity_id == entity_id and doc.folder_id == moved["to"]:
            doc.folder_id = moved.get("from")
            restored["documents"] += 1
    for named in record.get("renamed") or []:
        folder = await db.get(DocumentFolder, named["id"])
        if folder is not None and folder.entity_id == entity_id and folder.name == named["to"]:
            folder.name = named["from"]
            restored["folders"] += 1
    await db.flush()
    made = list((await db.execute(
        select(DocumentFolder.id).where(
            DocumentFolder.entity_id == entity_id,
            DocumentFolder.id.in_([folder_id for folder_id in record.get("created") or [] if isinstance(folder_id, str)]),
        )
    )).scalars().all())
    # A folder made inside another made folder goes first; a few passes reach the outer ones.
    for _ in range(4):
        emptied = [folder_id for folder_id in made if await _is_empty(db, entity_id, folder_id)]
        if not emptied:
            break
        await db.execute(delete(DocumentFolder).where(
            DocumentFolder.entity_id == entity_id, DocumentFolder.id.in_(emptied),
        ))
        restored["removed_folders"] += len(emptied)
        made = [folder_id for folder_id in made if folder_id not in emptied]
    await log_action(
        db, entity_id, UNDO_ACTION, "knowledge", resource_id=batch, user_id=actor_user_id, details=restored,
    )
    await bump_tool_cache_version(entity_id, "documents")
    return restored
