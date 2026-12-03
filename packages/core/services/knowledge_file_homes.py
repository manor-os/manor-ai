"""Where a file Manor produced is filed in Knowledge when no Workspace owns it.

One rule for every producer (a generator tool, a media job, bash, a sandbox
save, a connector, an outside agent): the folder is decided by whom the file
belongs to, never by the tool that wrote it and never by a name the model
made up.

    Workspaces/<Workspace>/...   a Workspace's files (``workspace_layout``)
    Code/<project>/...           a code project outside a Workspace
    Chat sessions/<chat>/...     anything else a Chat produced
    Unfiled/...                  produced with no Workspace and no Chat
    <a folder already there>/... only when the producer wrote into it

A produced file is never filed at the top level of Knowledge and never makes
a new folder there. A folder the producer named ("stickman/clips") is kept,
below the file's home. This is filing (``Document.folder_id``), the tree a
person browses; where the bytes are on disk does not change, so every
address already handed out stays valid.

The physical counterpart for a Workspace is ``generated_media_naming``.
"""
from __future__ import annotations

import logging
import os
from typing import Any

from packages.core.services import conversation_generated_files
from packages.core.services.code_projects import NON_WORKSPACE_PROJECTS_DIR
from packages.core.services.conversation_generated_files import CHAT_SESSIONS_ROOT, is_default_chat_output_path
from packages.core.services.knowledge_visibility import is_user_visible_folder_path, normalize_rel_path
from packages.core.services.room_generated_files import GROUP_CHAT_FILES_ROOT
from packages.core.services.workspace_artifacts import WORKSPACE_FOLDER_ROOT

logger = logging.getLogger(__name__)

#: The home of a file produced with no Workspace and no Chat (a scheduled
#: job, an email attachment, a connector run on its own).
UNFILED_ROOT = "Unfiled"

#: Every top-level Knowledge folder Manor itself may create. Anything else at
#: the top level was made by a person. Adding a name is a deliberate change
#: here (``tests/test_knowledge_file_homes.py`` reads the code for others).
HOME_ROOTS: frozenset[str] = frozenset({
    WORKSPACE_FOLDER_ROOT, NON_WORKSPACE_PROJECTS_DIR, CHAT_SESSIONS_ROOT, GROUP_CHAT_FILES_ROOT, UNFILED_ROOT,
})

#: A person, or an import a person asked for, put the file where it is: its
#: folders are the ones on disk. Every other source is a producer and gets a
#: home, so a new producer cannot file at the top level by being unknown.
PLACED_BY_A_PERSON: frozenset[str] = frozenset({
    "manual", "upload", "chat_upload", "url", "google_drive", "blueprint",
    # Files found on disk with no Document: nothing says who made them.
    "startup_backfill", "filesystem_reconcile",
})


def is_produced_source(source: str | None) -> bool:
    return str(source or "") not in PLACED_BY_A_PERSON


async def _leads_into_knowledge(db: Any, *, entity_id: str, rel_dir: str, owner_id: str | None) -> bool:
    """Whether a folder path starts at a place that is already in Knowledge: a home, or a folder this owner has."""
    from packages.core.services.knowledge_sync import top_level_folder_exists

    top = rel_dir.split("/", 1)[0]
    if any(root.lower() == top.lower() for root in HOME_ROOTS):
        return True
    return await top_level_folder_exists(db, entity_id=entity_id, name=top, owner_id=owner_id)


async def mirror_produced_folder(*, entity_id: str, user_id: str | None, rel_dir: str) -> str | None:
    """Show a folder a producer made on disk, when it is inside a place already in Knowledge.

    A new folder at the top of the disk (``mkdir stickman``) gets no folder of
    its own: its files are filed in their home, the folder with them.
    """
    from packages.core.database import async_session
    from packages.core.services.knowledge_sync import ensure_folder_path

    owner_id = user_id or None
    rel_dir = normalize_rel_path(rel_dir)
    if not rel_dir or not is_user_visible_folder_path(rel_dir):
        return None
    async with async_session() as db:
        if not await _leads_into_knowledge(db, entity_id=entity_id, rel_dir=rel_dir, owner_id=owner_id):
            return None
        folder_id = await ensure_folder_path(entity_id, rel_dir, owner_id=owner_id, db=db)
        await db.commit()
    return folder_id


async def produced_file_folder_id(
    db: Any, *, entity_id: str, user_id: str | None, conversation_id: str | None, rel_path: str,
    type_folders_are_defaults: bool = True,
    home_root: str | None = None,
) -> str | None:
    """The Knowledge folder of a produced file that no Workspace owns.

    Never None for a visible path unless the folder cannot be made: a
    produced file with no folder would sit at the top level.

    ``type_folders_are_defaults``: a generator's type folder (``images/``,
    ``documents/``) is where it writes by default, not a folder it named, so
    the file goes straight into its home. For a tool with no such defaults
    (bash) the same name is a folder it made and is kept.

    ``home_root``: one of ``HOME_ROOTS`` the producer files under whatever
    Chat asked for the file: ``Code`` for a code project, which is one place
    for every tool and engine that makes one.
    """
    from packages.core.services.knowledge_sync import ensure_folder_path, ensure_folder_path_under

    owner_id = user_id or None
    rel_dir = normalize_rel_path(os.path.dirname(normalize_rel_path(rel_path)))
    named = bool(rel_dir) and is_user_visible_folder_path(rel_dir) and not (
        type_folders_are_defaults and is_default_chat_output_path(rel_path)
    )
    if named and await _leads_into_knowledge(db, entity_id=entity_id, rel_dir=rel_dir, owner_id=owner_id):
        return await ensure_folder_path(entity_id, rel_dir, owner_id=owner_id, db=db)
    if home_root:
        if home_root not in HOME_ROOTS:
            raise ValueError(f"{home_root!r} is not a Knowledge home")
        return await ensure_folder_path(
            entity_id, f"{home_root}/{rel_dir}" if named else home_root, owner_id=owner_id, db=db,
        )

    home_id: str | None = None
    if conversation_id and user_id:
        try:
            home_id = await conversation_generated_files.ensure_conversation_generated_folder(
                db, entity_id=entity_id, user_id=user_id, conversation_id=conversation_id,
            )
        except RuntimeError:
            # Filing is presentation: a Chat folder that cannot be made never fails the write.
            logger.warning("Chat sessions filing unavailable for %s", rel_path, exc_info=True)
    if home_id is None:
        home_id = await ensure_folder_path(entity_id, UNFILED_ROOT, owner_id=owner_id, db=db)
    if not named or home_id is None:
        return home_id
    return await ensure_folder_path_under(db, entity_id=entity_id, parent_id=home_id, rel_path=rel_dir, owner_id=owner_id)
