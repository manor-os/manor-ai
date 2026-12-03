"""Viewing reminders is personal and cannot resolve a pending decision."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from packages.core.models.base import generate_ulid
from packages.core.models.user import User
from packages.core.workspace_chat.attention import workspace_attention, mark_workspace_attention_seen
from test_workspace_chat_pending_count import _register, _workspace, _seed, _card, _page, _sidebar_stats, _badge_total, BASE


def test_attention_identity_uses_request_snapshot_without_guessing_collection_members():
    from packages.core.services.attention_display import attention_display_context
    from packages.core.services.workflow_service import validate_workflow_steps

    action = {"title": "Review posts plan", "review": {"posts": [{"title": "First post"}]}}
    display = attention_display_context(action, requested_at=BASE, workflow_name="Content batch")
    assert display["subject_title"] == "Content batch"
    assert display["action_label"] == "Review posts plan"
    assert display["time_source"] == "request"
    snapshot = {"attention_context": {"subject_title": "November launch", "subject_subtitle": "Acme"},
                "attention_requested_at": "2026-11-15T10:30:00+08:00"}
    frozen = attention_display_context(action, result=snapshot, subject_title="Changed current project", requested_at=BASE)
    assert frozen["subject_title"] == "November launch"
    assert frozen["requested_at"] == "2026-11-15T02:30:00+00:00"
    assert attention_display_context({"attention_context": {"subject_title": "[Demo] My song"}})["subject_title"] == "[Demo] My song"
    for title in ("{{missing}}", generate_ulid(), {"title": "raw JSON"}):
        legacy = attention_display_context({**action, "attention_context": {"subject_title": title}},
                                           started_at=BASE, workflow_name="Content batch")
        assert legacy["subject_title"] == "Content batch" and legacy["time_source"] == "run_start"
    for context in ({"subject_title": []}, {"subject_title": "Batch", "requested_at": "forged"}):
        report = validate_workflow_steps([
            {"id": "start", "type": "trigger", "next": ["review"]},
            {"id": "review", "type": "wait", "config": {"attention_context": context}},
        ])
        assert any(error["code"] == "invalid_attention_context" for error in report["errors"])


@pytest.mark.asyncio
async def test_attention_display_enrichment_keeps_requests_separate_and_scopes_related_objects(db_session):
    from packages.core.models.workflow import WorkflowRun, WorkflowProject
    from packages.core.services.attention_display import attach_attention_display

    entity, workspace, elsewhere = generate_ulid(), generate_ulid(), generate_ulid()
    project = WorkflowProject(id=generate_ulid(), entity_id=entity, workspace_id=elsewhere,
                              project_type="content_batch", created_by="owner",
                              state={"display": {"title": "Private batch"}})
    runs = [WorkflowRun(id=generate_ulid(), workflow_id=generate_ulid(), entity_id=entity,
                        workspace_id=wid, current_step_id="review", status="paused", started_at=BASE,
                        definition_snapshot={"name": name},
                        trigger_data={"_workflow_runtime_context": {"workflow_project_id": project.id}},
                        step_results={"review": {"attention_context": {"subject_title": title}}})
            for wid, name, title in [(workspace, "Make music video", "Make to Spark"),
                                     (elsewhere, "Private flow", "Private song")]]
    db_session.add_all([project, *runs])
    await db_session.flush()
    items = [{"source_id": generate_ulid(), "created_at": BASE + timedelta(seconds=index)} for index in range(3)]
    actions = [{"workflow_run_id": run.id, "step_id": "review", "title": "Review storyboard"}
               for run in (runs[0], runs[0], runs[1])]
    await attach_attention_display(db_session, items, actions, entity_id=entity, workspace_id=workspace)
    assert [item["display_context"]["subject_title"] for item in items] == ["Make to Spark", "Make to Spark", ""]
    assert items[0]["display_context"]["requested_at"] != items[1]["display_context"]["requested_at"]
    # A missing snapshot can use the workflow name, but never a foreign project.
    runs[0].step_results = {"review": {}}
    await db_session.flush()
    await attach_attention_display(db_session, items[:1], actions[:1], entity_id=entity, workspace_id=workspace)
    assert items[0]["display_context"]["subject_title"] == "Make music video"


@pytest.mark.asyncio
async def test_native_attention_preserves_legacy_identity_until_a_request_has_a_snapshot(db_session):
    from types import SimpleNamespace
    from packages.core.models.workflow import WorkflowRun
    from packages.core.services.workflow_run_trace import build_execution_snapshot
    from packages.core.services.workspace_app_sections import _runs_waiting_without_a_card

    workspace = SimpleNamespace(id=generate_ulid(), entity_id=generate_ulid())
    definition = SimpleNamespace(id=generate_ulid(), version=1, variables={}, steps=[{
        "id": "review", "type": "wait", "name": "Review storyboard", "config": {"wait_type": "approval"},
    }])
    run = WorkflowRun(id=generate_ulid(), workflow_id=definition.id, entity_id=workspace.entity_id,
                      workspace_id=workspace.id, status="paused", current_step_id="review", started_at=BASE,
                      variables={"song_title": "Made to Spark"}, trigger_data={},
                      execution_snapshot=build_execution_snapshot(definition),
                      definition_snapshot={"name": "Make music video"},
                      step_results={"review": {"status": "paused", "output": "Check the storyboard."}})
    db_session.add(run)
    await db_session.flush()
    legacy = (await _runs_waiting_without_a_card(db_session, workspace))[0]
    assert legacy["summary"] == "Made to Spark · Review storyboard"
    assert legacy["display_context"]["subject_title"] == legacy["summary"]
    assert legacy["display_context"]["time_source"] == "run_start"
    run.step_results = {"review": {**run.step_results["review"],
                                  "attention_context": {"subject_title": "Saved song title"},
                                  "attention_requested_at": BASE.isoformat()}}
    await db_session.flush()
    updated = (await _runs_waiting_without_a_card(db_session, workspace))[0]
    assert updated["key"] == legacy["key"] and updated["summary"] == legacy["summary"]
    assert updated["display_context"]["subject_title"] == "Saved song title"
    assert updated["display_context"]["action_label"] == "Review storyboard"
    assert updated["display_context"]["time_source"] == "request"


@pytest.mark.asyncio
async def test_viewing_one_reminder_persists_without_resolving_other_cards(client, db_session):
    headers = await _register(client, "attention_view")
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    wid = await _workspace(client, headers)
    _, thread = await _seed(db_session, me["entity_id"], wid)
    cards = [_card(thread, "human_input", created_at=BASE + timedelta(minutes=i)) for i in range(2)]
    db_session.add_all(cards)
    await db_session.commit()
    page = await _page(client, headers, wid)
    keys = page["unseen_action_keys"]
    assert (await _sidebar_stats(client, headers, wid))["unseen_actions"] == 2
    endpoint = f"/api/v1/workspaces/{wid}/chat/attention/seen"
    key = keys[cards[0].id][cards[0].id]
    for _ in range(2):
        response = await client.post(endpoint, headers=headers, json={"keys": [key, "invalid"]})
        assert response.status_code == 200, response.text
        assert response.json()["unseen_actions"] == 1
    # Reload retains unread and outstanding counts independently.
    reloaded = await _page(client, headers, wid)
    assert reloaded["open_action_count"] == 2
    assert cards[0].id not in reloaded["unseen_action_keys"]
    assert cards[1].id in reloaded["unseen_action_keys"]
    for card in cards:
        await db_session.refresh(card)
        assert card.resolved_at is None and card.resolution is None
    assert (await _sidebar_stats(client, headers, wid))["unseen_actions"] == 1
    new_card = _card(thread, "human_input", created_at=BASE + timedelta(minutes=3))
    db_session.add(new_card)
    await db_session.commit()
    assert (await _sidebar_stats(client, headers, wid))["unseen_actions"] == 2


@pytest.mark.asyncio
async def test_viewed_is_personal_and_does_not_change_active_company_identity(client, db_session):
    headers = await _register(client, "attention_company")
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    wid = await _workspace(client, headers)
    _, thread = await _seed(db_session, me["entity_id"], wid)
    card = _card(thread, "human_input", created_at=BASE)
    db_session.add(card)
    other = User(id=generate_ulid(), entity_id="personal-company", email="attention-other@example.com",
                 password_hash="unused", preferences={"locale_test": "keep"})
    db_session.add(other)
    await db_session.commit()
    owner = (await db_session.execute(select(User).where(User.id == me["id"]))).scalar_one()
    from sqlalchemy.orm.attributes import set_committed_value
    set_committed_value(other, "entity_id", me["entity_id"])
    attention = (await workspace_attention(db_session, user=other, workspace_ids=[wid]))[wid]
    key = attention["unseen_action_keys"][card.id][card.id]
    result = await mark_workspace_attention_seen(db_session, user=other, workspace_id=wid, keys=[key])
    assert result["unseen_actions"] == 0
    assert other.entity_id == me["entity_id"]
    assert other.preferences["locale_test"] == "keep"
    await db_session.commit()
    assert (await workspace_attention(db_session, user=owner, workspace_ids=[wid]))[wid]["unseen_actions"] == 1
    from sqlalchemy import text
    assert await db_session.scalar(text("SELECT entity_id FROM users WHERE id = :id"), {"id": other.id}) == "personal-company"


@pytest.mark.asyncio
async def test_receipts_deduplicate_request_mirrors_and_leave_approval_pending(client, db_session):
    from packages.core.models.hitl_request import HitlRequest
    headers = await _register(client, "attention_mirrors")
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    wid = await _workspace(client, headers)
    _, thread = await _seed(db_session, me["entity_id"], wid)
    request = HitlRequest(id=generate_ulid(), entity_id=me["entity_id"], workspace_id=wid,
                          origin_kind="tool_call", hitl_type="permission", status="pending", context={}, dedup_key=generate_ulid())
    db_session.add(request)
    await db_session.commit()
    assert (await _page(client, headers, wid))["open_action_count"] == 1
    assert (await _sidebar_stats(client, headers, wid))["unseen_actions"] == 0
    card = _card(thread, "governance_approval", created_at=BASE)
    card.pending_action = {"kind": "governance_approval", "approval_request_id": request.id}
    db_session.add(card)
    await db_session.commit()
    page = await _page(client, headers, wid)
    key = page["unseen_action_keys"][card.id][request.id]
    response = await client.post(f"/api/v1/workspaces/{wid}/chat/attention/seen", headers=headers, json={"keys": [key]})
    assert response.status_code == 200, response.text
    mirror = _card(thread, "governance_approval", created_at=BASE + timedelta(minutes=1))
    mirror.pending_action = card.pending_action
    db_session.add(mirror)
    await db_session.commit()
    assert (await _sidebar_stats(client, headers, wid))["unseen_actions"] == 0
    assert (await _page(client, headers, wid))["open_action_count"] == 1
    await db_session.refresh(request)
    assert request.status == "pending"
    outsider = await _register(client, "attention_outsider")
    denied = await client.post(f"/api/v1/workspaces/{wid}/chat/attention/seen", headers=outsider, json={"keys": [key]})
    assert denied.status_code == 404


@pytest.mark.asyncio
async def test_independent_tool_prompts_on_one_message_have_separate_receipts(client, db_session):
    from packages.core.models.task import Message
    headers = await _register(client, "attention_tool_prompts")
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    wid = await _workspace(client, headers)
    _, thread = await _seed(db_session, me["entity_id"], wid)
    ids = [generate_ulid(), generate_ulid()]
    card = Message(id=generate_ulid(), conversation_id=thread, role="assistant", content="Two inputs",
                   author_kind="agent", message_kind="message", created_at=BASE,
                   meta={"hitl_requests": [{"id": rid, "type": "input", "prompt": rid, "resolved": False} for rid in ids]})
    db_session.add(card)
    await db_session.commit()
    page = await _page(client, headers, wid)
    keys = page["unseen_action_keys"][card.id]
    response = await client.post(f"/api/v1/workspaces/{wid}/chat/attention/seen", headers=headers, json={"keys": [keys[ids[0]]]})
    assert response.status_code == 200, response.text
    assert response.json()["unseen_actions"] == 1
    assert response.json()["unseen_action_keys"][card.id] == {ids[1]: keys[ids[1]]}
    await db_session.refresh(card)
    assert not any(request["resolved"] for request in card.meta["hitl_requests"])


@pytest.mark.asyncio
async def test_open_decision_names_its_waiting_run_and_the_run_hosting_it(client, db_session):
    # A sub-flow's review (a music video inside a campaign) is offered on the campaign run's own panel.
    headers = await _register(client, "attention_host_run")
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    wid = await _workspace(client, headers)
    _, thread = await _seed(db_session, me["entity_id"], wid)
    review = _card(thread, "human_input", created_at=BASE)
    review.pending_action = {**review.pending_action, "title": "Review the storyboard and lyrics",
                             "workflow_run_id": "music-video-run", "workflow_chat_host_run_id": "campaign-run"}
    plain = _card(thread, "human_input", created_at=BASE + timedelta(minutes=1))
    db_session.add_all([review, plain])
    await db_session.commit()
    response = await client.get(f"/api/v1/workspaces/{wid}/chat/attention", headers=headers, params={"scope": "open"})
    assert response.status_code == 200, response.text
    items = {item["message_id"]: item for item in response.json()["items"]}
    assert (items[review.id]["workflow_run_id"], items[review.id]["workflow_host_run_id"]) == (
        "music-video-run", "campaign-run")
    assert (items[plain.id]["workflow_run_id"], items[plain.id]["workflow_host_run_id"]) == (None, None)


@pytest.mark.asyncio
async def test_unread_list_is_read_only_scoped_and_excludes_viewed_cards(client, db_session):
    headers = await _register(client, "attention_list")
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    wid = await _workspace(client, headers)
    _, thread = await _seed(db_session, me["entity_id"], wid)
    cards = [_card(thread, "human_input", created_at=BASE + timedelta(minutes=i)) for i in range(2)]
    for i, card in enumerate(cards):
        card.pending_action = {**card.pending_action, "title": f"Question {i}"}
    db_session.add_all(cards)
    await db_session.commit()
    # Legacy workflow outcomes may be structured JSON; show their summary.
    import json
    cards[0].pending_action = {"kind": "human_input", "step_id": generate_ulid()}
    cards[0].content = json.dumps({"status": "blocked", "summary": "Question 0"})
    await db_session.commit()
    endpoint = f"/api/v1/workspaces/{wid}/chat/attention"
    first = await client.get(endpoint, headers=headers)
    assert first.status_code == 200, first.text
    items = first.json()["items"]
    assert [item["message_id"] for item in items] == [cards[1].id, cards[0].id]
    assert [item["summary"] for item in items] == ["Question 1", "Question 0"]
    assert len(items) == (await _sidebar_stats(client, headers, wid))["unseen_actions"]
    assert (await client.get(endpoint, headers=headers)).json() == first.json()
    page = await _page(client, headers, wid)
    assert items[0]["key"] == page["unseen_action_keys"][cards[1].id][cards[1].id]
    await client.post(endpoint + "/seen", headers=headers, json={"keys": [items[0]["key"]]})
    unread = (await client.get(endpoint, headers=headers)).json()["items"]
    assert [item["message_id"] for item in unread] == [cards[0].id]
    # The sidebar opens all outstanding decisions, including already viewed cards.
    assert (await client.get(endpoint, headers=headers, params={"scope": "open"})).json()["items"] == items
    await client.post(endpoint + "/seen", headers=headers, json={"keys": [item["key"] for item in items]})
    assert (await client.get(endpoint, headers=headers)).json()["items"] == []
    assert (await client.get(endpoint, headers=headers, params={"scope": "open"})).json()["items"] == items
    assert _badge_total(await _sidebar_stats(client, headers, wid)) == (await _page(client, headers, wid))["open_action_count"] == 2
    # The App queue lists every pending decision; a read receipt never hides one.
    queue_endpoint = f"/api/v1/workspaces/{wid}/app-view/sections/queue"
    queue = await client.get(queue_endpoint, headers=headers)
    assert queue.status_code == 200, queue.text
    assert [(item["key"], item["message_id"], item["summary"]) for item in queue.json()["items"]] == [
        (item["key"], item["message_id"], item["summary"]) for item in items
    ]
    # Only resolving the underlying decision removes it from both counts/navigation.
    cards[0].resolved_at = BASE + timedelta(hours=1)
    cards[0].resolution = {"action": "submitted"}
    await db_session.commit()
    assert (await client.get(endpoint, headers=headers, params={"scope": "open"})).json()["items"] == items[:1]
    assert _badge_total(await _sidebar_stats(client, headers, wid)) == (await _page(client, headers, wid))["open_action_count"] == 1
    outsider = await _register(client, "attention_list_outsider")
    assert (await client.get(endpoint, headers=outsider)).status_code == 404
    assert (await client.get(endpoint, headers=outsider, params={"scope": "open"})).status_code == 404
    assert (await client.get(queue_endpoint, headers=outsider)).status_code == 404


@pytest.mark.asyncio
async def test_unread_list_deduplicates_mirrors_and_preserves_independent_prompts(client, db_session):
    from packages.core.models.hitl_request import HitlRequest
    from packages.core.models.task import Message
    headers = await _register(client, "attention_list_mirrors")
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    wid = await _workspace(client, headers)
    _, thread = await _seed(db_session, me["entity_id"], wid)
    request = HitlRequest(id=generate_ulid(), entity_id=me["entity_id"], workspace_id=wid,
        origin_kind="tool_call", hitl_type="permission", status="pending", context={}, dedup_key=generate_ulid())
    db_session.add(request)
    cards = [_card(thread, "governance_approval", created_at=BASE + timedelta(minutes=i)) for i in range(2)]
    for i, card in enumerate(cards):
        card.pending_action = {**card.pending_action, "approval_request_id": request.id, "title": f"Approval {i}"}
    db_session.add_all(cards)
    prompt_ids = [generate_ulid(), generate_ulid()]
    prompts = Message(id=generate_ulid(), conversation_id=thread, role="assistant", content="Two inputs",
        author_kind="agent", message_kind="message", created_at=BASE + timedelta(minutes=3),
        meta={"hitl_requests": [{"id": rid, "type": "input", "prompt": f"Input {i}", "resolved": False}
                               for i, rid in enumerate(prompt_ids)]})
    db_session.add(prompts)
    await db_session.commit()
    endpoint = f"/api/v1/workspaces/{wid}/chat/attention"
    response = await client.get(endpoint, headers=headers)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == 3
    approvals = [item for item in items if item["kind"] == "governance_approval"]
    assert len(approvals) == 1 and approvals[0]["message_id"] == cards[1].id
    assert approvals[0]["source_id"] == request.id
    inputs = [item for item in items if item["message_id"] == prompts.id]
    assert {item["source_id"] for item in inputs} == set(prompt_ids)
    assert {item["summary"] for item in inputs} == {"Input 0", "Input 1"}
    assert len({item["key"] for item in inputs}) == 2
    await client.post(endpoint + "/seen", headers=headers, json={"keys": [item["key"] for item in items]})
    assert (await client.get(endpoint, headers=headers)).json()["items"] == []
    assert (await client.get(endpoint, headers=headers, params={"scope": "open"})).json()["items"] == items
    await db_session.refresh(request)
    assert request.status == "pending"
    for card in cards:
        await db_session.refresh(card)
        assert card.resolved_at is None
