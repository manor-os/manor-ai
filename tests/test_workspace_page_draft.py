"""The page a person approves with a plan is the page they get; one the build changes comes back to them."""
from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.models.base import generate_ulid
from packages.core.models.workspace_draft import WorkspaceDraft
from packages.core.services import workspace_draft_service as draft_service
from packages.core.services.workspace_page_draft import (
    page_changed_since_approval,
    page_changes,
    page_digest,
    record_page_version,
)
from packages.core.tasks import workspace_draft_tasks

PAGE = {
    "layout": "feature", "title": "Three bakeries", "theme": {"accent": "#c2410c"},
    "order": ["workflow:report"], "labels": {"workflow:report": "Daily report"},
    "sections": [{"id": "queue", "block": "queue", "title": "Waiting for you"},
                 {"id": "metrics", "block": "metrics", "title": "Today", "items": ["stat:sales"]}],
    "components": [{"key": "records", "title": "Store records", "blocks": [
        {"type": "progress", "title": "Days", "fields": [{"field": ["store"], "label": "Store"}]}]}],
    # Where data comes from is the build's: not part of what the person approves.
    "data_sources": {"days": {"type": "workflow_projects", "project_type": "store_day"}},
}


def test_what_a_person_sees_is_the_page_and_where_its_data_comes_from_is_not():
    rebound = {**PAGE, "data_sources": {"days": {"type": "workflow_projects", "project_type": "store_day_v2"}}}
    assert page_digest(rebound) == page_digest(PAGE)
    renamed = {**PAGE, "labels": {"workflow:report": "Today's report"}}
    assert page_changes(PAGE, renamed) == [{"what": "action", "key": "workflow:report", "change": "changed",
                                            "title": "Today's report"}]
    reordered = {**PAGE, "sections": list(reversed(PAGE["sections"]))}
    assert {(row["what"], row["change"]) for row in page_changes(PAGE, reordered)} == {("section", "moved")}
    fewer = {**PAGE, "components": []}
    assert page_changes(PAGE, fewer) == [{"what": "view", "key": "records", "change": "removed",
                                          "title": "Store records"}]
    assert page_changes(None, PAGE) == [{"what": "page", "key": "page", "change": "changed", "title": ""}]


def test_each_page_shown_is_a_version_and_the_same_page_is_not_shown_twice():
    fields = {"app_view": PAGE}
    first = record_page_version(fields)
    assert first["n"] == 1 and first["changes"] == []
    assert record_page_version(fields) is None
    fields["app_view"] = {**PAGE, "title": "Our three bakeries"}
    second = record_page_version(fields, asked="Say our")
    assert (second["n"], second["asked"]) == (2, "Say our")
    assert second["changes"] == [{"what": "page", "key": "title", "change": "changed", "title": "Our three bakeries"}]


def test_a_plans_page_shows_the_records_written_for_it_and_plain_ones_only_where_none_were():
    """Local 2026-11-24: a bakery's page read "Sample weekly promotion" twice, in English."""
    from packages.core.services.workspace_page_samples import _kept, stand_in_records

    plain = {"project_type": "weekly_promotion", "stage": "pending_review", "schema_version": 1,
             "state": {"materials": "Sample materials", "units": 1, "channel": "instagram",
                       "display": {"title": "Sample weekly promotion", "summary": "A sample record."}}}
    other = {**plain, "project_type": "store_day", "state": {"store": "Sample store"}}
    slots = {"records": [{"slot": "weekly_promotion|pending_review", "status": True,
                          "fields": {"materials": "text", "units": "number"}}]}
    written = _kept({"records": {"weekly_promotion|pending_review": [
        {"title": "栗子蒙布朗", "summary": "周五上架", "status": "待店主确认",
         "values": {"materials": "栗子泥、奶油", "units": "twelve"}},
        {"title": "抹茶可颂", "summary": "下周一试卖", "values": {"materials": "宇治抹茶", "units": 40}},
        {"title": "a third one is not kept"}]}}, slots)
    rows = stand_in_records([plain, other], written)
    assert [row["state"]["display"]["title"] for row in rows[:2]] == ["栗子蒙布朗", "抹茶可颂"]
    # Its Flow writes the words a stage reads as; the record written with them reads them, not "Pending Review".
    assert rows[0]["state"]["display"]["status"] == "待店主确认" and "status" not in rows[1]["state"]["display"]
    # A value of the wrong kind keeps the plain one; a stored choice is never rewritten.
    assert [row["state"]["units"] for row in rows[:2]] == [1, 40]
    assert {row["state"]["channel"] for row in rows[:2]} == {"instagram"}
    assert rows[2] is other  # nothing was written for it


@pytest.mark.asyncio
async def test_a_page_the_build_changed_is_not_created_but_shown_to_its_person_again(db_session, monkeypatch):
    """Screen 4 of the flow: the build could not keep the approved page, so it comes back changed, marked."""
    fields = {"app_view": PAGE}
    record_page_version(fields)
    fields["_plan_confirmed"] = {"plan": "fingerprint", "page": page_digest(PAGE), "page_version": 1, "builds": 1}
    fields["app_view"] = {**PAGE, "components": []}  # the build had to drop a view
    assert page_changed_since_approval(fields, fields["_plan_confirmed"])
    draft = WorkspaceDraft(id=generate_ulid(), entity_id=generate_ulid(), user_id=generate_ulid(), messages=[],
                           missing=[], ready=True, status="ready", fields=fields)
    db_session.add(draft)
    await db_session.commit()
    draft_id = draft.id
    monkeypatch.setattr(workspace_draft_tasks, "async_session",
                        async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False))
    created, told = [], []

    async def finalize(db, **_how):
        created.append(True)
        return "workspace-1"

    async def tell(draft_id):
        told.append(draft_id)

    monkeypatch.setattr(draft_service, "finalize_confirmed_draft", finalize)
    monkeypatch.setattr(workspace_draft_tasks, "_tell_creator_the_page_changed", tell)

    assert await workspace_draft_tasks.create_confirmed_workspace(draft_id) is None
    assert (created, told) == ([], [draft_id])
    db_session.expire_all()
    back = await db_session.get(WorkspaceDraft, draft_id)
    assert (back.ready, back.status, "_plan_confirmed" in back.fields) == (False, "active", False)
    state = draft_service.page_state(back.fields)
    assert (state["version"], state["from_build"]) == (2, True)
    assert state["changes"] == [{"what": "view", "key": "records", "change": "removed", "title": "Store records"}]
    # Confirming again approves the changed page, and nothing goes back the second time.
    from packages.core.services.workspace_build_spec import confirm_plan

    refields = dict(back.fields)
    refields["_build_spec"] = {"version": 1}  # confirm_plan needs only a plan to fingerprint
    monkeypatch.setattr("packages.core.services.workspace_build_spec.build_spec", lambda f: {"version": 1})
    monkeypatch.setattr("packages.core.services.workspace_build_spec.plan_fingerprint", lambda spec: "fingerprint")
    assert confirm_plan(refields, by="person", at="now")
    assert page_changed_since_approval(refields, refields["_plan_confirmed"]) == []
