from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from apps.api.routers import documents as routes
from packages.core.services import plan_gate
from packages.core.services.document_service import list_documents as list_raw_documents


@pytest.mark.asyncio
async def test_browse_page_cursor_counts_raw_rows_after_permission_filter(monkeypatch):
    user = SimpleNamespace(id="u1", entity_id="e1", role="owner")
    now = datetime(2026, 9, 24, tzinfo=timezone.utc)
    rows = [
        SimpleNamespace(
            id=letter, entity_id="e1", name=f"{letter}.md", folder_id=None,
            fs_path=None, source="upload", file_type="md", mime_type="text/markdown",
            metadata_={}, created_at=now - timedelta(seconds=index),
        )
        for index, letter in enumerate("abcd")
    ]
    positions = []

    async def list_documents(_db, _entity_id, **kwargs):
        assert kwargs["count_total"] is False
        positions.append(kwargs["after_key"])
        candidates = rows
        if kwargs["after_key"] is not None:
            value, document_id = kwargs["after_key"]
            candidates = [
                row for row in rows
                if row.created_at < value or (row.created_at == value and row.id < document_id)
            ]
        return candidates[:kwargs["limit"]], 0

    async def readable(_db, candidates, **_kwargs):
        # The first raw row is unavailable, but it still occupies an offset.
        return [candidate for candidate in candidates if candidate.id != "a"]

    async def authorize(_db, *, documents, **_kwargs):
        allowed = [doc for doc in documents if doc.id != "a"]
        return SimpleNamespace(
            documents=allowed,
            access_context=SimpleNamespace(),
        )

    async def folders(_db, _user, **_kwargs):
        return [], {}, SimpleNamespace()

    async def response(_db, document, _user, _access_context, **_kwargs):
        return routes.DocumentResponse(
            id=document.id, entity_id=document.entity_id, name=document.name,
        )

    async def plan(_db, _entity_id, _feature):
        return SimpleNamespace(current=0, limit=100)

    async def blocked_folders(_db, _entity_id, **_kw):
        return set()

    monkeypatch.setattr(routes, "list_documents", list_documents)
    monkeypatch.setattr(routes, "_filter_readable_local_documents", readable)
    monkeypatch.setattr(routes.ResourcePermissionGate, "authorize_document_batch_read", authorize)
    monkeypatch.setattr(routes, "_visible_document_folders_for_user", folders)
    monkeypatch.setattr(routes, "_workspace_delete_blocked_folder_ids", blocked_folders)
    monkeypatch.setattr(routes, "_doc_resp_for_user", response)
    monkeypatch.setattr(plan_gate, "check", plan)

    def page(cursor):
        return routes.browse_documents_page(
            search=None, folder_id=None, workspace_id=None, scope="all",
            include_generated_assets=True, favorite_only=False,
            file_type_filter=None, sort_by="date", limit=2, cursor=cursor,
            user=user, db=object(),
        )

    first = await page(None)
    assert [item.id for item in first.items] == ["b", "c"]
    assert first.next_cursor is not None
    assert routes._decode_browse_cursor(first.next_cursor, "date") == (rows[2].created_at, "c")
    # A concurrent insert ahead of the cursor cannot shift page two.
    rows.insert(0, SimpleNamespace(**{**vars(rows[0]), "id": "new", "created_at": now + timedelta(seconds=1)}))
    second = await page(first.next_cursor)
    assert [item.id for item in second.items] == ["d"]
    assert second.next_cursor is None
    assert positions == [None, (rows[3].created_at, "c")]


@pytest.mark.asyncio
async def test_a_home_several_owners_have_is_listed_once_and_says_inside_whose_each_item_is(monkeypatch):
    """Staging 12-01: an account Owner saw "Chat sessions" twice and "Unfiled" three times, with nothing
    saying whose each was. A home is one place; inside it every item says who it belongs to."""
    user = SimpleNamespace(id="u1", entity_id="e1", role="owner")
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def folder(folder_id, name, owner_id, parent_id=None):
        return SimpleNamespace(id=folder_id, entity_id="e1", name=name, owner_id=owner_id, parent_id=parent_id)

    tree = [
        folder("mine", "Unfiled", "u1"), folder("shared", "Unfiled", None), folder("theirs", "Unfiled", "u2"),
        folder("their-chats", "Chat sessions", "u2"), folder("reports", "Reports", "u2"),
        folder("videos", "Videos", "u1", "mine"), folder("film", "stickman_120s", None, "shared"),
    ]
    in_folder = {"a": "mine", "b": "shared", "c": "theirs", "d": None}
    rows = [
        SimpleNamespace(
            id=doc_id, entity_id="e1", name=f"{doc_id}.md", folder_id=folder_id, fs_path=None, source="sandbox",
            file_type="md", mime_type="text/markdown", metadata_={}, created_at=now - timedelta(seconds=index),
        )
        for index, (doc_id, folder_id) in enumerate(in_folder.items())
    ]
    asked = []

    async def list_documents(_db, _entity_id, **kwargs):
        asked.append((kwargs["folder_id"], kwargs["folder_ids"]))
        wanted = set(kwargs["folder_ids"]) if kwargs["folder_ids"] else {None if kwargs["folder_id"] == "root" else kwargs["folder_id"]}
        return ([row for row in rows if row.folder_id in wanted] if kwargs["after_key"] is None else []), 0

    async def authorize(_db, *, documents, **_kwargs):
        return SimpleNamespace(documents=list(documents), access_context=SimpleNamespace())

    async def same_home(_db, _entity_id, folder_id):
        return ["mine", "shared", "theirs", "hidden"] if folder_id == "mine" else None

    monkeypatch.setattr(routes, "list_documents", list_documents)
    monkeypatch.setattr(routes, "_filter_readable_local_documents", AsyncMock(side_effect=lambda _db, docs, **_kw: docs))
    monkeypatch.setattr(routes.ResourcePermissionGate, "authorize_document_batch_read", authorize)
    monkeypatch.setattr(routes, "_visible_document_folders_for_user", AsyncMock(
        return_value=(tree, {item.id: item for item in tree}, SimpleNamespace()),
    ))
    monkeypatch.setattr(routes, "_same_home_ids", same_home)
    monkeypatch.setattr(routes, "_member_names", AsyncMock(return_value={"u2": "Alex"}))
    monkeypatch.setattr(routes, "_artifact_folder_names", AsyncMock(return_value={}))
    monkeypatch.setattr(routes, "_with_folder_display_names", AsyncMock(side_effect=lambda _db, _entity, items, **_kw: items))
    monkeypatch.setattr(routes, "_folder_resp_for_user", AsyncMock(side_effect=lambda _db, item, _user, **_kw: (
        routes.FolderResponse(id=item.id, entity_id="e1", name=item.name, parent_id=item.parent_id, owner_id=item.owner_id)
    )))
    monkeypatch.setattr(routes, "_doc_resp_for_user", AsyncMock(side_effect=lambda _db, doc, *_a, **_kw: (
        routes.DocumentResponse(id=doc.id, entity_id="e1", name=doc.name, folder_id=doc.folder_id)
    )))
    monkeypatch.setattr(plan_gate, "check", AsyncMock(return_value=SimpleNamespace(current=0, limit=100)))

    def page(folder_id):
        return routes.browse_documents_page(
            search=None, folder_id=folder_id, workspace_id=None, scope=None, include_generated_assets=True,
            favorite_only=False, file_type_filter=None, sort_by="date", limit=50, cursor=None, user=user, db=object(),
        )

    top = await page(None)
    # Each home once (the viewer's own where there is one); only a folder a member made says whose it is.
    assert [(item.name, item.id, item.owner_name) for item in top.folders] == [
        ("Chat sessions", "their-chats", None), ("Reports", "reports", "Alex"), ("Unfiled", "mine", None),
    ]
    assert [item.id for item in top.items] == ["d"] and top.items[0].home_owner is None

    inside = await page("mine")
    # One read over every owner's folder of that home; a folder the viewer is not shown adds nothing.
    assert asked[-1] == (None, ["mine", "shared", "theirs", "hidden"])
    assert {item.id: item.home_owner for item in inside.items} == {
        "a": {"kind": "you"}, "b": {"kind": "account"}, "c": {"kind": "member", "id": "u2", "name": "Alex"},
    }
    assert {item.name: item.home_owner for item in inside.folders} == {
        "Videos": {"kind": "you"}, "stickman_120s": {"kind": "account"},
    }

    # A home only one owner has is a folder like any other.
    alone = await page("their-chats")
    assert asked[-1] == ("their-chats", None) and alone.items == [] and alone.folders == []


@pytest.mark.asyncio
async def test_whose_home_it_is_is_read_from_the_real_tables(db_session):
    """Staging 12-01: the name lookup read a column the user table does not have, and the top of
    Knowledge answered 500 for every account with a second member. The test above replaces both
    lookups; this one runs them."""
    from packages.core.models.base import generate_ulid
    from packages.core.models.document import DocumentFolder
    from packages.core.models.user import User

    entity_id = generate_ulid()

    def member(**names):
        return User(entity_id=entity_id, email=f"{generate_ulid()}@test.example", password_hash="unused", **names)

    shown, named, unnamed = member(display_name="Alex"), member(first_name="Sam ", last_name="Lee"), member()
    db_session.add_all([shown, named, unnamed])
    await db_session.flush()
    homes = [
        DocumentFolder(entity_id=entity_id, name="Unfiled", owner_id=owner)
        for owner in (shown.id, named.id, None)
    ]
    alone = DocumentFolder(entity_id=entity_id, name="Chat sessions", owner_id=shown.id)
    report = DocumentFolder(entity_id=entity_id, name="Reports", owner_id=shown.id)
    db_session.add_all([*homes, alone, report])
    await db_session.flush()
    nested = DocumentFolder(entity_id=entity_id, name="Unfiled", owner_id=shown.id, parent_id=report.id)
    db_session.add(nested)
    await db_session.flush()

    # A person is named as everywhere else: the name they chose, else first and last; never the email address.
    assert await routes._member_names(db_session, entity_id, {shown.id, named.id, unnamed.id, "nobody"}) == {
        shown.id: "Alex", named.id: "Sam Lee", unnamed.id: "",
    }
    assert await routes._member_names(db_session, entity_id, set()) == {}
    # Every owner's folder of a home at the top; a home one owner has, a folder a person made and a
    # folder merely named like a home further down are each just themselves.
    assert sorted(await routes._same_home_ids(db_session, entity_id, homes[0].id)) == sorted(home.id for home in homes)
    for single in (alone, report, nested):
        assert await routes._same_home_ids(db_session, entity_id, single.id) is None
    assert await routes._same_home_ids(db_session, generate_ulid(), homes[0].id) is None


def test_browse_cursor_rejects_malformed_or_wrong_sort():
    with pytest.raises(HTTPException) as malformed:
        routes._decode_browse_cursor("not-a-cursor", "date")
    assert malformed.value.status_code == 422

    cursor = routes._encode_browse_cursor(("report", "doc_1"), "name")
    with pytest.raises(HTTPException) as wrong_sort:
        routes._decode_browse_cursor(cursor, "size")
    assert wrong_sort.value.status_code == 422


@pytest.mark.asyncio
async def test_cached_thumbnail_rechecks_access_after_redis_await(monkeypatch):
    document = SimpleNamespace(id="doc_1", entity_id="e1", name="image.png")
    user = SimpleNamespace(id="u1", entity_id="e1", role="member")
    visible = AsyncMock(side_effect=[document, None])
    monkeypatch.setattr(routes, "get_visible_document", visible)
    monkeypatch.setattr(
        routes,
        "get_cached_document_blob",
        AsyncMock(return_value=SimpleNamespace(data=b"old thumbnail", media_type="image/jpeg")),
    )
    db = SimpleNamespace(rollback=AsyncMock())

    with pytest.raises(HTTPException) as denied:
        await routes.document_thumbnail("doc_1", user=user, db=db)
    assert denied.value.status_code == 404
    assert visible.await_count == 2
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_raw_page_applies_favorites_type_and_keyset_before_limit():
    statements = []

    class Rows:
        def scalars(self):
            return self

        def all(self):
            return []

    class Database:
        async def execute(self, statement):
            statements.append(statement)
            return Rows()

    documents, total = await list_raw_documents(
        Database(), "entity_1",
        favorite_user_id="user_1",
        file_type_filter="md",
        sort_by="name",
        after_key=("m", "doc_1"),
        limit=50,
        count_total=False,
    )
    assert documents == []
    assert total == 0
    assert len(statements) == 1  # no full-table COUNT query
    sql = str(statements[0].compile(dialect=postgresql.dialect()))
    assert "favorites" in sql
    assert "documents.name >" in sql
    assert "ORDER BY documents.name ASC, documents.id ASC" in sql
    assert "LIMIT" in sql


def test_folder_paths_shared_across_a_walk_match_each_folder_walked_alone():
    folder = SimpleNamespace
    folders = [
        folder(id="ws", name="Workspaces", parent_id=None),
        folder(id="by", name="_by_id", parent_id="ws"),
        folder(id="w1", name="w1", parent_id="by"),
        folder(id="t", name="tasks", parent_id="w1"),
        folder(id="blank", name="", parent_id="ws"),
        folder(id="under_blank", name="x", parent_id="blank"),
        # A cycle, and a folder hanging below it.
        folder(id="p", name="p", parent_id="q"),
        folder(id="q", name="q", parent_id="p"),
        folder(id="r", name="r", parent_id="p"),
    ]
    by_id = {item.id: item for item in folders}
    alone = {item.id: routes._folder_rel_path(item, by_id) for item in folders}
    for order in (folders, folders[::-1]):
        known: dict[str, str] = {}
        assert {item.id: routes._folder_rel_path(item, by_id, known) for item in order} == alone
