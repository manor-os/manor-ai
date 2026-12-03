"""Who a Workspace's creator is, as the list, the Workspace page and update notices read it."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from packages.core.models.base import generate_ulid
from packages.core.models.user import Entity, User
from packages.core.models.workspace import WorkspaceStaff
from packages.core.services.workspace_creators import workspace_creator_users

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _at(hours: int) -> datetime:
    return T0 + timedelta(hours=hours)


@pytest.mark.asyncio
async def test_creator_precedence_skips_missing_users_and_collaborator_seats(db_session):
    db = db_session
    entity = Entity(id=generate_ulid(), name="Creators")
    people = {
        name: User(id=generate_ulid(), entity_id=entity.id, email=f"{generate_ulid()}@example.com",
                   display_name=name, password_hash="unused", role="member", preferences={},
                   deleted_at=T0 if name == "gone" else None)
        for name in ("recorded", "owner", "early", "adder", "gone", "guest")
    }
    db.add_all([entity, *people.values()])
    await db.flush()
    ids = {name: user.id for name, user in people.items()}
    ws = {name: generate_ulid() for name in ("recorded", "owner_first", "adder", "deleted_seat", "guest_only")}

    def seat(workspace, user=None, *, role="editor", added=None, created=0, added_by=None, collaboration=None):
        return WorkspaceStaff(workspace_id=ws[workspace], user_id=user, role=role, added_by=added_by,
                              added_at=None if added is None else _at(added), created_at=_at(created),
                              collaboration_id=collaboration)

    db.add_all([
        # The recorded creator outranks every seat.
        seat("recorded", ids["owner"], role="owner", added=0),
        # A deleted recorded creator falls back to the earliest owner seat,
        # ahead of an earlier plain seat; with no added_at, created_at decides.
        seat("owner_first", ids["early"], added=1),
        seat("owner_first", ids["adder"], role="owner", added=9),
        seat("owner_first", ids["owner"], role="owner", created=5),
        # A seat with no user stands for whoever added it.
        seat("adder", "", role="owner", added=1, added_by=ids["adder"]),
        # A seat whose user is gone does not fall back to its adder.
        seat("deleted_seat", ids["gone"], role="owner", added=1, added_by=ids["adder"]),
        seat("deleted_seat", ids["early"], added=2),
        # A seat from an external collaboration grant never counts.
        seat("guest_only", ids["guest"], role="owner", added=1, collaboration=generate_ulid()),
    ])
    await db.flush()

    creators = await workspace_creator_users(db, [
        SimpleNamespace(id=ws["recorded"], settings={"created_by_user_id": ids["recorded"]}),
        SimpleNamespace(id=ws["owner_first"], settings={"created_by_user_id": ids["gone"]}),
        SimpleNamespace(id=ws["adder"], settings=None),
        SimpleNamespace(id=ws["deleted_seat"], settings={}),
        SimpleNamespace(id=ws["guest_only"], settings={"created_by_user_id": "missing"}),
    ])

    assert {workspace: user.id for workspace, user in creators.items()} == {
        ws["recorded"]: ids["recorded"],
        ws["owner_first"]: ids["owner"],
        ws["adder"]: ids["adder"],
        ws["deleted_seat"]: ids["early"],
    }
