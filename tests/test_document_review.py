"""A person's verdict on a file is kept on the file and shown wherever it is listed."""
import pytest

from packages.core.services.document_review import document_ids_in, review_badge

E = "ent_review"


def _meta(review=None, superseded_by=None, name=None):
    artifact = {"role": "final"}
    if review:
        artifact["review"] = review
    if superseded_by:
        artifact.update(superseded_by=superseded_by, superseded_by_name=name)
    return {"artifact": artifact}


def test_badge_says_status_date_reason_and_replacement():
    meta = _meta({"status": "rejected", "reason": "logo drift", "decided_at": "2026-10-04T00:02:25+00:00",
                  "content_sha256": "a"}, superseded_by="doc_new", name="cut-v2.mp4")
    assert review_badge(meta, "a") == "rejected · 2026-10-04 · logo drift · superseded by cut-v2.mp4 (doc_new)"
    # Edited after the verdict: the verdict was about an earlier version.
    assert review_badge(meta, "b").startswith("rejected (for an earlier version) · 2026-10-04")
    assert review_badge({"artifact": {"role": "final"}}, "a") is None


def test_document_ids_are_found_at_any_depth_once():
    assert document_ids_in({"files": [{"document_id": "d1"}, {"x": {"document_id": "d2"}}], "document_id": "d1"}) == [
        "d1", "d2"]


def test_search_rows_and_document_responses_carry_the_badge():
    from types import SimpleNamespace

    from packages.core.ai.runtime.document_actions import runtime_document_to_dict

    reviewed = SimpleNamespace(id="d1", name="cut.mp4", file_type="mp4", file_size=1, content_sha256="a",
                               metadata_=_meta({"status": "accepted", "decided_at": "2026-10-02T00:00:00+00:00",
                                                "content_sha256": "a"}))
    plain = SimpleNamespace(id="d2", name="notes.md", file_type="md", file_size=1, content_sha256="a",
                            metadata_={"artifact": {"role": "final"}})
    assert runtime_document_to_dict(reviewed)["review"] == "accepted · 2026-10-02"
    assert "review" not in runtime_document_to_dict(plain)


def test_search_results_lead_with_the_files_a_person_reviewed():
    from types import SimpleNamespace

    from packages.core.ai.runtime.document_actions import runtime_document_to_dict, runtime_reviewed_summary

    def doc(i, review=None):
        return SimpleNamespace(id=f"d{i}", name=f"cut-{i}.mp4", file_type="mp4", file_size=1, content_sha256="a",
                               metadata_=_meta(review) if review else {"artifact": {"role": "final"}})

    rows = [runtime_document_to_dict(doc(i)) for i in range(30)]
    rows.append(runtime_document_to_dict(doc(30, {"status": "accepted", "decided_at": "2026-10-02T00:00:00+00:00"})))
    assert runtime_reviewed_summary(rows) == [
        {"document_id": "d30", "name": "cut-30.mp4", "review": "accepted · 2026-10-02"}]
    assert runtime_reviewed_summary(rows[:30]) == []


async def test_record_review_keeps_history_links_replacements_and_checks_access(client, monkeypatch):
    import packages.core.database as database
    import packages.core.services.document_review as document_review
    from packages.core.models.document import Document
    from packages.core.models.runtime_learning import RuntimeEvidence
    from packages.core.models.user import Entity, User
    from packages.core.services.document_review import DocumentReviewRefused, record_document_review
    from sqlalchemy import select

    bumped = []

    async def _bump(*args):
        bumped.append(args)

    monkeypatch.setattr(document_review, "bump_tool_cache_version", _bump)

    async with database.async_session() as db:
        db.add_all([
            Entity(id=E, name="Review Inc"),
            User(id="u_rev_owner", entity_id=E, email="rev-owner@test.invalid", password_hash="t", role="owner"),
            User(id="u_rev_member", entity_id=E, email="rev-member@test.invalid", password_hash="t", role="member"),
            Document(id="d_rev_old", entity_id=E, name="cut-v1.mp4", fs_path="Workspaces/x/cut-v1.mp4",
                     owner_id="u_rev_owner", content_sha256="s1", metadata_={"artifact": {"role": "final"}}),
            Document(id="d_rev_new", entity_id=E, name="cut-v2.mp4", fs_path="Workspaces/x/cut-v2.mp4",
                     owner_id="u_rev_owner", content_sha256="s2", metadata_={"artifact": {"role": "final"}}),
        ])
        await db.commit()
    async with database.async_session() as db:
        with pytest.raises(DocumentReviewRefused):
            await record_document_review(db, entity_id=E, document_ids=["d_rev_old"], status="rejected",
                                         reason="", actor_id="u_rev_owner", source_kind="chat")
        with pytest.raises(DocumentReviewRefused):
            await record_document_review(db, entity_id=E, document_ids=["d_rev_old"], status="accepted",
                                         actor_id="u_rev_member", source_kind="chat")
        await record_document_review(db, entity_id=E, document_ids=["d_rev_old"], status="accepted",
                                     actor_id="u_rev_owner", source_kind="chat")
        # Cached search/list results carry the badge, so a verdict invalidates them.
        assert bumped == [(E, "documents")]
        await record_document_review(db, entity_id=E, document_ids=["d_rev_old"], status="rejected",
                                     reason="logo drift", actor_id="u_rev_owner", source_kind="chat")
        result = await record_document_review(db, entity_id=E, document_ids=["d_rev_new"], status="accepted",
                                              actor_id="u_rev_owner", source_kind="chat", supersedes=["d_rev_old"])
        await db.commit()
    assert result == [{"document_id": "d_rev_new", "review": result[0]["review"]}]
    async with database.async_session() as db:
        old, new = (await db.get(Document, "d_rev_old")), (await db.get(Document, "d_rev_new"))
        evidence = (await db.scalars(select(RuntimeEvidence).where(
            RuntimeEvidence.entity_id == E, RuntimeEvidence.evidence_type == "document_review"))).all()
    old_artifact, new_artifact = old.metadata_["artifact"], new.metadata_["artifact"]
    assert old_artifact["review"]["status"] == "rejected"
    assert [h["status"] for h in old_artifact["review"]["history"]] == ["accepted"]
    assert old_artifact["superseded_by"] == "d_rev_new" and old_artifact["superseded_by_name"] == "cut-v2.mp4"
    assert new_artifact["supersedes"] == ["d_rev_old"] and new_artifact["review"]["content_sha256"] == "s2"
    assert len(evidence) == 3
    async with database.async_session() as db:
        db.add(Document(id="d_rev_newest", entity_id=E, name="cut-v3.mp4", fs_path="Workspaces/x/cut-v3.mp4",
                        owner_id="u_rev_owner"))
        await db.commit()
    async with database.async_session() as db:
        # Only a file the person accepts replaces others.
        with pytest.raises(DocumentReviewRefused, match="accept"):
            await record_document_review(db, entity_id=E, document_ids=["d_rev_newest"], status="rejected",
                                         reason="worse", actor_id="u_rev_owner", source_kind="chat",
                                         supersedes=["d_rev_old"])
        await record_document_review(db, entity_id=E, document_ids=["d_rev_newest"], status="accepted",
                                     actor_id="u_rev_owner", source_kind="chat", supersedes=["d_rev_old"])
        await db.commit()
    async with database.async_session() as db:
        old, new = (await db.get(Document, "d_rev_old")), (await db.get(Document, "d_rev_new"))
    # Replaced again: the file that replaced it before no longer lists it.
    assert old.metadata_["artifact"]["superseded_by"] == "d_rev_newest"
    assert "supersedes" not in new.metadata_["artifact"]


async def test_replacements_stay_with_one_owner_and_badges_are_found_by_path(client):
    import packages.core.database as database
    from packages.core.models.document import Document
    from packages.core.models.user import Entity, User
    from packages.core.services.document_review import (
        DocumentReviewRefused, record_document_review, review_badges_by_path)

    async with database.async_session() as db:
        db.add_all([
            Entity(id=E, name="Review Inc"),
            User(id="u_rev_a", entity_id=E, email="rev-a@test.invalid", password_hash="t", role="owner"),
            User(id="u_rev_b", entity_id=E, email="rev-b@test.invalid", password_hash="t", role="member"),
            Document(id="d_rev_a", entity_id=E, name="a.png", fs_path="Personal/a.png", owner_id="u_rev_a"),
            Document(id="d_rev_b", entity_id=E, name="b.png", fs_path="Personal/b.png", owner_id="u_rev_b"),
            Document(id="d_rev_c", entity_id=E, name="c.png", fs_path="Personal/c.png"),
            Document(id="d_rev_d", entity_id=E, name="d.png", fs_path="Personal/d.png"),
        ])
        await db.commit()
    async with database.async_session() as db:
        with pytest.raises(DocumentReviewRefused, match="someone else"):
            await record_document_review(db, entity_id=E, document_ids="d_rev_a", status="accepted",
                                         actor_id="u_rev_a", source_kind="chat", supersedes="d_rev_b",
                                         check_access=False)
        with pytest.raises(DocumentReviewRefused, match="someone else"):
            await record_document_review(db, entity_id=E, document_ids="d_rev_c", status="accepted",
                                         actor_id="u_rev_a", source_kind="chat", supersedes="d_rev_d",
                                         check_access=False)
    async with database.async_session() as db:
        result =await record_document_review(db, entity_id=E, document_ids="d_rev_a", status="rejected",
                                              reason="too dark", actor_id="u_rev_a", source_kind="chat")
        await db.commit()
    assert [row["document_id"] for row in result] == ["d_rev_a"]
    badges = await review_badges_by_path(E, ["Personal/a.png", "Personal/b.png"])
    assert list(badges) == ["Personal/a.png"]
    assert badges["Personal/a.png"].startswith("rejected · ") and badges["Personal/a.png"].endswith(" · too dark")


async def test_listings_add_a_reviews_map_and_survive_a_failed_lookup(monkeypatch):
    import json

    from packages.core.ai.tools import file_tools
    from packages.core.services import document_review

    async def badges(entity_id, paths):
        return {"Workspaces/x/cut-v1.mp4": "rejected · 2026-10-04 · logo drift"}

    monkeypatch.setattr(document_review, "review_badges_by_path", badges)
    listed = json.dumps({"entries": [{"path": "Workspaces/x/cut-v1.mp4"}, {"path": "Workspaces/x/a.md"}]})
    assert json.loads(await file_tools._with_review_badges(E, listed, "entries"))["reviews"] == {
        "Workspaces/x/cut-v1.mp4": "rejected · 2026-10-04 · logo drift"}
    globbed = json.dumps({"files": ["Workspaces/x/a.md"]})

    async def broken(entity_id, paths):
        raise RuntimeError("db down")

    monkeypatch.setattr(document_review, "review_badges_by_path", broken)
    assert await file_tools._with_review_badges(E, globbed, "files") == globbed


async def test_approval_decision_marks_the_reviewed_files(client, monkeypatch):
    import packages.core.database as database
    from packages.core.models.document import Document
    from packages.core.models.task import Task
    from packages.core.models.user import Entity, User
    from packages.core.services.task_approval_service import apply_task_approval_decision

    EA = "ent_review_appr"
    async with database.async_session() as db:
        db.add_all([
            Entity(id=EA, name="Approve Inc"),
            User(id="u_appr", entity_id=EA, email="appr@test.invalid", password_hash="t", role="owner"),
            Document(id="d_appr", entity_id=EA, name="brief.md", owner_id="u_appr", content_sha256="s",
                     metadata_={"artifact": {"role": "final"}}),
            Task(id="t_appr", entity_id=EA, title="Review the brief", task_type="approval", status="pending",
                 details={"review_material": {"files": [{"document_id": "d_appr", "name": "brief.md"}]}}),
            Document(id="d_appr_out", entity_id=EA, name="deck.pptx", owner_id="u_appr", content_sha256="s2",
                     metadata_={"artifact": {"role": "final"}}),
            # No review keys in details: the files live only in the original actual_output.
            Task(id="t_appr_out", entity_id=EA, title="Review the deck", task_type="approval", status="pending",
                 actual_output={"files": [{"document_id": "d_appr_out", "name": "deck.pptx"}]}),
            # The material is agent-written: it may cite a file the decider cannot edit.
            User(id="u_appr_member", entity_id=EA, email="appr-member@test.invalid", password_hash="t",
                 role="member"),
            Document(id="d_appr_mine", entity_id=EA, name="mine.md", owner_id="u_appr_member"),
            Task(id="t_appr_mixed", entity_id=EA, title="Review", task_type="approval", status="pending",
                 details={"review_material": {"files": [{"document_id": "d_appr_mine"},
                                                        {"document_id": "d_appr_out"}]}}),
        ])
        await db.commit()
    async with database.async_session() as db:
        task = await db.get(Task, "t_appr")
        await apply_task_approval_decision(db, task=task, user_id="u_appr", actor="Owner",
                                           choice="request_changes", note="numbers are wrong")
        task_out = await db.get(Task, "t_appr_out")
        await apply_task_approval_decision(db, task=task_out, user_id="u_appr", actor="Owner", choice="approve")
        await db.commit()
    async with database.async_session() as db:
        task_mixed = await db.get(Task, "t_appr_mixed")
        await apply_task_approval_decision(db, task=task_mixed, user_id="u_appr_member", actor="Member",
                                           choice="request_changes", note="off brief")
        await db.commit()
    async with database.async_session() as db:
        review = (await db.get(Document, "d_appr")).metadata_["artifact"]["review"]
        review_out = (await db.get(Document, "d_appr_out")).metadata_["artifact"]["review"]
        review_mine = (await db.get(Document, "d_appr_mine")).metadata_["artifact"]["review"]
    assert (review["status"], review["reason"], review["source"]) == (
        "rejected", "numbers are wrong", {"kind": "approval", "id": "t_appr"})
    assert (review_out["status"], review_out["source"]) == ("accepted", {"kind": "approval", "id": "t_appr_out"})
    assert (review_mine["status"], review_mine["source"]) == ("rejected", {"kind": "approval", "id": "t_appr_mixed"})


async def test_a_failed_verdict_never_fails_the_approval(client, monkeypatch):
    from sqlalchemy import text

    import packages.core.database as database
    import packages.core.services.document_review as document_review
    from packages.core.models.task import Task
    from packages.core.models.user import Entity, User
    from packages.core.services.task_approval_service import apply_task_approval_decision

    EF = "ent_review_fail"

    async def broken(db, **kwargs):
        await db.execute(text("select 1/0"))  # a real DB error aborts the transaction

    monkeypatch.setattr(document_review, "record_document_review", broken)
    async with database.async_session() as db:
        db.add_all([
            Entity(id=EF, name="Fail Inc"),
            User(id="u_fail", entity_id=EF, email="fail@test.invalid", password_hash="t", role="owner"),
            Task(id="t_fail", entity_id=EF, title="Review", task_type="approval", status="pending",
                 details={"review_material": {"files": [{"document_id": "d_fail"}]}}),
        ])
        await db.commit()
    async with database.async_session() as db:
        await apply_task_approval_decision(db, task=await db.get(Task, "t_fail"), user_id="u_fail",
                                           actor="Owner", choice="approve")
        await db.commit()
    async with database.async_session() as db:
        assert (await db.get(Task, "t_fail")).status == "completed"


async def test_review_file_tool_records_what_the_person_said(client):
    import json

    import packages.core.database as database
    from packages.core.ai.runtime import AIRuntimeRequest, ChatSurface, RuntimeResolver
    from packages.core.ai.tools.memory_tools import _review_file
    from packages.core.models.document import Document
    from packages.core.models.user import Entity, User

    ET = "ent_review_tool"

    def _turn(surface):
        # The runtime injects the turn's envelope and user as it does for remember.
        envelope = RuntimeResolver().resolve_trace_envelope(
            AIRuntimeRequest(surface=surface, entity_id=ET, user_id="u_tool"))
        return {"_runtime_envelope_from_context": envelope, "_user_id_from_context": "u_tool",
                "conversation_id": "conv_tool"}

    async with database.async_session() as db:
        db.add_all([
            Entity(id=ET, name="Tool Inc"),
            User(id="u_tool", entity_id=ET, email="tool@test.invalid", password_hash="t", role="owner"),
            Document(id="d_tool_old", entity_id=ET, name="v7.mp4", fs_path="W/v7.mp4", owner_id="u_tool"),
            Document(id="d_tool_new", entity_id=ET, name="final.mp4", fs_path="W/final.mp4", owner_id="u_tool"),
            Document(id="d_tool_gone", entity_id=ET, name="gone.mp4", fs_path="W/gone.mp4", owner_id="u_tool",
                     is_trashed=True),
            Document(id="d_tool_dup1", entity_id=ET, name="dup.md", fs_path="W/a/dup.md", owner_id="u_tool"),
            Document(id="d_tool_dup2", entity_id=ET, name="dup.md", fs_path="W/b/dup.md", owner_id="u_tool"),
        ])
        await db.commit()
    context = _turn(ChatSurface.GLOBAL_OWNER_CHAT)
    # A person names a file, not its path: the one live file with that name is found.
    by_name = json.loads(await _review_file(ET, path="final.mp4", status="accepted", **context))
    assert by_name["files"][0]["document_id"] == "d_tool_new"
    assert "in the trash" in json.loads(await _review_file(ET, path="gone.mp4", status="accepted", **context))["error"]
    several = json.loads(await _review_file(ET, path="dup.md", status="accepted", **context))
    assert sorted(several["paths"]) == ["W/a/dup.md", "W/b/dup.md"]
    assert "error" in json.loads(await _review_file(ET, path="W/v7.mp4", status="accepted"))
    # A scheduled run carries its owner's user_id, but nobody spoke: no verdict.
    unspoken = json.loads(await _review_file(ET, path="W/v7.mp4", status="accepted",
                                             **_turn(ChatSurface.SCHEDULED_AGENT_RUN)))
    assert "only when a person gives it" in unspoken["error"]
    async with database.async_session() as db:
        assert "artifact" not in ((await db.get(Document, "d_tool_old")).metadata_ or {})
    refused = json.loads(await _review_file(ET, path="W/v7.mp4", status="rejected", **context))
    assert "error" in refused  # a rejection needs its reason
    await _review_file(ET, path="/W/v7.mp4", status="rejected", reason="logo drift", **context)
    saved = json.loads(await _review_file(ET, document_id="d_tool_new", status="accepted",
                                          supersedes="d_tool_old", **context))
    assert saved["files"][0]["document_id"] == "d_tool_new"
    async with database.async_session() as db:
        old = await db.get(Document, "d_tool_old")
    assert old.metadata_["artifact"]["superseded_by"] == "d_tool_new"
    assert old.metadata_["artifact"]["review"]["source"] == {"kind": "chat", "id": "conv_tool"}


EW = "ent_review_wf"
_WF_STEPS = [
    {"id": "make", "type": "wait", "name": "Make", "config": {}, "next": ["review"]},
    {"id": "review", "type": "wait", "name": "Review", "next": ["end"], "config": {
        "wait_type": "approval", "options": ["approve", "revise", "later"], "approval_values": ["approve"],
        "response_variable": "review_decision", "revise_from": "make"}},
    {"id": "stage", "type": "stage", "name": "Stage", "next": ["end"], "config": {"operations": [
        {"id": "check", "type": "wait", "config": {"wait_type": "approval", "options": ["approve", "revise"],
                                                   "approval_values": ["approve"]}}]}},
    {"id": "end", "type": "end", "name": "Done", "config": {}, "next": []},
]


def _pause(run, step_id, review):
    run.status, run.current_step_id = "paused", step_id
    run.step_results = {**dict(run.step_results or {}), "make": {"status": "completed"},
                        step_id: {"status": "paused", "wait_type": "approval", "review": review}}
    if step_id == "stage":
        run.variables = {**dict(run.variables or {}), "__stage_execution": {
            "stage": {"status": "paused", "paused_operation_id": "check", "operation_results": {}}}}


async def _decide(run_id, step_id, files, choice, note):
    """One review round as the runner leaves it: paused on the step, the files on the card."""
    import packages.core.database as database
    from packages.core.ai.workflow_runner import apply_workflow_approval_revision
    from packages.core.models.task import Message
    from packages.core.models.user import User
    from packages.core.models.workflow import WorkflowRun
    from packages.core.services.workflow_message_actions import _resolve_wait

    review = {"files": [{"document_id": f} for f in files]}
    async with database.async_session() as db:
        run = await db.get(WorkflowRun, run_id)
        _pause(run, step_id, review)
        pending_action = {"kind": "workflow_approval", "workflow_run_id": run_id, "step_id": step_id,
                          "response_variable": "review_decision", "options": ["approve", "revise", "later"],
                          "review": review}
        await _resolve_wait(db, run=run, message=Message(conversation_id="c", role="system", content=""),
                            pending_action=pending_action, kind="workflow_approval", choice=choice, note=note,
                            payload=None, user=await db.get(User, "u_wf"))
        # The runner sends a revision back to the step that made the work.
        apply_workflow_approval_revision(_WF_STEPS, run)
        await db.commit()


async def test_workflow_review_marks_files_and_a_revision_replaces_the_rejected_round(client, monkeypatch):
    import packages.core.database as database
    from packages.core.ai.workflow_runner import WorkflowRunner
    from packages.core.models.document import Document
    from packages.core.models.user import Entity, User
    from packages.core.models.workflow import WorkflowDefinition, WorkflowRun

    async with database.async_session() as db:
        db.add_all([
            Entity(id=EW, name="Workflow Review Inc"),
            User(id="u_wf", entity_id=EW, email="wf@test.invalid", password_hash="t", role="owner"),
            User(id="u_wf_other", entity_id=EW, email="wf-other@test.invalid", password_hash="t", role="member"),
            WorkflowDefinition(id="wf_review", entity_id=EW, created_by="u_wf", name="Review", trigger_type="manual",
                               steps=_WF_STEPS, variables={}, tags=[]),
            *[WorkflowRun(id=run_id, workflow_id="wf_review", entity_id=EW, trigger_source="manual",
                          status="paused", variables={}, step_results={}, started_by="u_wf")
              for run_id in ("run_wf", "run_wf_b", "run_wf_route", "run_wf_stage", "run_wf_api", "run_wf_agent")],
            *[Document(id=doc_id, entity_id=EW, name=f"{doc_id}.png", owner_id=owner)
              for doc_id, owner in (("d_wf1", "u_wf"), ("d_wf2", "u_wf"), ("d_wf3", "u_wf"),
                                    ("d_wf4", "u_wf_other"), ("d_wf5", "u_wf"), ("d_wf6", "u_wf"),
                                    ("d_wf7", "u_wf"), ("d_wf8", "u_wf"))],
        ])
        await db.commit()
    # A routing choice is no verdict.
    await _decide("run_wf_route", "review", ["d_wf5"], "later", None)
    await _decide("run_wf_stage", "stage", ["d_wf6"], "approve", None)
    # The person's REST resume decides from the paused step's own review.
    monkeypatch.setattr(WorkflowRunner, "enqueue_resume", staticmethod(lambda *args, **kwargs: False))
    async with database.async_session() as db:
        _pause(await db.get(WorkflowRun, "run_wf_api"), "review", {"files": [{"document_id": "d_wf7"}]})
        _pause(await db.get(WorkflowRun, "run_wf_agent"), "review", {"files": [{"document_id": "d_wf8"}]})
        await db.commit()
    assert await WorkflowRunner.resume("run_wf_api", {"review_decision": {"choice": "approve"}}, entity_id=EW,
                                       resumed_by="u_wf", execute=False, record_verdict=True,
                                       session_factory=database.async_session) == "resumed"
    # An agent tool resumes under its owner's id without anyone having looked: no verdict.
    assert await WorkflowRunner.resume("run_wf_agent", {"review_decision": {"choice": "approve"}}, entity_id=EW,
                                       resumed_by="u_wf", execute=False,
                                       session_factory=database.async_session) == "resumed"
    async with database.async_session() as db:
        routed, staged, resumed, agent_resumed = [(await db.get(Document, doc_id)).metadata_ or {}
                                                  for doc_id in ("d_wf5", "d_wf6", "d_wf7", "d_wf8")]
        assert "__reviewed_files" not in (await db.get(WorkflowRun, "run_wf_route")).variables
    assert "review" not in (routed.get("artifact") or {})
    assert "review" not in (agent_resumed.get("artifact") or {})
    assert staged["artifact"]["review"]["source"] == {"kind": "workflow_review", "id": "run_wf_stage:stage.check"}
    assert (resumed["artifact"]["review"]["status"], resumed["artifact"]["review"]["source"]) == (
        "accepted", {"kind": "workflow_review", "id": "run_wf_api:review"})
    await _decide("run_wf", "review", ["d_wf1"], "revise", "logo is wrong")
    await _decide("run_wf", "review", ["d_wf2"], "approve", None)
    # A revision whose file cannot replace the earlier one still keeps both verdicts.
    await _decide("run_wf_b", "review", ["d_wf3"], "revise", None)
    await _decide("run_wf_b", "review", ["d_wf4"], "approve", None)
    async with database.async_session() as db:
        first, second, third, fourth = [
            (await db.get(Document, doc_id)).metadata_["artifact"] for doc_id in ("d_wf1", "d_wf2", "d_wf3", "d_wf4")]
    assert (first["review"]["status"], first["review"]["reason"], first["review"]["source"]) == (
        "rejected", "logo is wrong", {"kind": "workflow_review", "id": "run_wf:review"})
    assert first["superseded_by"] == "d_wf2"
    assert second["review"]["status"] == "accepted"
    assert second["supersedes"] == ["d_wf1"]
    assert (third["review"]["status"], third["review"]["reason"]) == ("rejected", "Changes requested in workflow review")
    assert fourth["review"]["status"] == "accepted"
    assert "superseded_by" not in third and "supersedes" not in fourth


async def test_review_route_records_and_returns_the_badge(client):
    from test_document_permissions import _auth, _upload

    import packages.core.database as database
    from packages.core.models.document import Document

    headers = await _auth(client, "review_route_owner")
    other = await _auth(client, "review_route_other")
    doc_id = (await _upload(client, headers, name="cut.md"))["id"]
    url = f"/api/v1/documents/{doc_id}/review"

    resp = await client.post(url, json={"status": "rejected", "reason": "blurry"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["review"].startswith("rejected · ") and resp.json()["review"].endswith(" · blurry")
    assert (await client.get(f"/api/v1/documents/{doc_id}", headers=headers)).json()["review"] == resp.json()["review"]
    async with database.async_session() as db:
        assert (await db.get(Document, doc_id)).metadata_["artifact"]["review"]["source"] == {"kind": "api"}
    bad =await client.post(url, json={"status": "rejected"}, headers=headers)
    assert bad.status_code == 400 and "why" in bad.json()["detail"]
    hidden = await client.post(url, json={"status": "accepted"}, headers=other)
    assert hidden.status_code == 404


async def test_backfill_copies_past_approval_decisions_once_and_retries_a_failure(client, monkeypatch):
    import packages.core.database as database
    import packages.core.services.document_review as document_review
    from packages.core.models.document import Document
    from packages.core.models.runtime_learning import RuntimeEvidence
    from packages.core.models.task import Task
    from packages.core.models.user import Entity, User
    from packages.core.models.workflow import WorkflowDefinition, WorkflowRun
    from packages.core.services.document_review_backfill import COMPLETE, backfill_entity_reviews
    from sqlalchemy import select

    EB = "ent_review_bf"
    files = lambda *ids: {"files": [{"document_id": i} for i in ids]}  # noqa: E731
    answered = {"status": "completed", "resumed": True, "approved_by": "u_bf", "approved_at": "2026-10-02T00:00:00+00:00"}
    async with database.async_session() as db:
        db.add_all([
            Entity(id=EB, name="Backfill Inc"),
            User(id="u_bf", entity_id=EB, email="bf@test.invalid", password_hash="t", role="owner"),
            *[Document(id=doc_id, entity_id=EB, name=f"{doc_id}.png", owner_id="u_bf")
              for doc_id in ("d_bf", "d_bf_wf", "d_bf_newer")],
            # A verdict given after the past decision stays.
            Document(id="d_bf_newer_kept", entity_id=EB, name="kept.png", owner_id="u_bf", metadata_={"artifact": {
                "review": {"status": "accepted", "reason": "", "decided_at": "2026-10-05T00:00:00+00:00"}}}),
            Task(id="t_bf", entity_id=EB, title="Review", task_type="approval", status="completed", details={
                "review_material": files("d_bf", "d_bf_newer_kept"),
                "approval_decision": {"approved": False, "note": "wrong colours", "decided_by": "u_bf",
                                      "decided_at": "2026-10-01T00:00:00+00:00"}}),
            Task(id="t_bf_open", entity_id=EB, title="Open", task_type="approval", status="pending",
                 details={"review_material": files("d_bf_newer")}),
            WorkflowDefinition(id="wf_bf", entity_id=EB, created_by="u_bf", name="Review", trigger_type="manual",
                               steps=[], variables={}, tags=[]),
            # A step result cannot tell a person's resume from an agent's: never copied.
            WorkflowRun(id="run_bf", workflow_id="wf_bf", entity_id=EB, trigger_source="manual", status="completed",
                        variables={}, started_by="u_bf", step_results={
                            "make": {"status": "completed"},
                            "review": {**answered, "decision": "approve", "approved": True,
                                       "review": files("d_bf_wf")}}),
        ])
        await db.commit()

    async def broken(*args, **kwargs):
        raise RuntimeError("db down")

    async def completed():
        async with database.async_session() as db:
            return (await db.scalars(select(RuntimeEvidence.id).where(
                RuntimeEvidence.entity_id == EB, RuntimeEvidence.evidence_type == COMPLETE))).all()

    with monkeypatch.context() as patch:
        patch.setattr(document_review, "record_document_review", broken)
        assert await backfill_entity_reviews(EB) == {"written": 0, "failed": 1}
    # A decision that failed leaves the entity for the next sweep.
    assert await completed() == []
    assert await backfill_entity_reviews(EB) == {"written": 1, "failed": 0}
    assert len(await completed()) == 1
    assert (await backfill_entity_reviews(EB))["written"] == 0
    async with database.async_session() as db:
        meta = {doc_id: ((await db.get(Document, doc_id)).metadata_ or {}).get("artifact") or {}
                for doc_id in ("d_bf", "d_bf_wf", "d_bf_newer", "d_bf_newer_kept")}
    rejected = meta["d_bf"]["review"]
    assert (rejected["status"], rejected["reason"], rejected["decided_at"], rejected["source"]) == (
        "rejected", "wrong colours", "2026-10-01T00:00:00+00:00", {"kind": "approval", "id": "t_bf"})
    assert meta["d_bf_newer_kept"]["review"]["decided_at"] == "2026-10-05T00:00:00+00:00"
    assert not any("review" in meta[doc_id] for doc_id in ("d_bf_wf", "d_bf_newer"))


async def test_workspace_prompt_lists_its_recent_verdicts_newest_first(client):
    import packages.core.database as database
    from packages.core.ai.runtime import ChatSurface
    from packages.core.ai.runtime.prompt_adapter import ChatContext
    from packages.core.ai.runtime.prompt_sections import workspace_file_verdicts
    from packages.core.models.document import Document
    from packages.core.models.runtime_learning import RuntimeEvidence
    from packages.core.models.user import Entity, User
    from packages.core.services.document_review import recent_workspace_verdicts, record_document_review
    from sqlalchemy import select

    EW, WS = "ent_review_ws", "ws_review"

    def ws_doc(doc_id, name):
        # An ownerless Workspace file is attributed to the Workspace its origin names.
        return Document(id=doc_id, entity_id=EW, name=name, visibility="workspace",
                        metadata_={"origin": {"workspace_id": WS}, "artifact": {"role": "final"}})

    async with database.async_session() as db:
        db.add_all([
            Entity(id=EW, name="Verdicts Inc"),
            User(id="u_ws_owner", entity_id=EW, email="ws-owner@test.invalid", password_hash="t", role="owner"),
            ws_doc("d_wv1", "cut-v1.mp4"), ws_doc("d_wv2", "cut-v2.mp4"), ws_doc("d_wv3", "cover.png"),
            Document(id="d_wv_mine", entity_id=EW, name="mine.png", fs_path="Personal/mine.png",
                     owner_id="u_ws_owner"),
        ])
        await db.commit()

    async def section(**ctx):
        async with database.async_session() as db:
            return await workspace_file_verdicts(ChatContext(db=db, entity_id=EW, user_id="u_ws_owner", **ctx))

    workspace_turn = {"workspace_id": WS, "runtime_surface": ChatSurface.WORKSPACE_CHAT.value}
    assert await section(**workspace_turn) is None
    for kwargs in (
        {"document_ids": "d_wv1", "status": "rejected", "reason": "logo drift"},
        {"document_ids": "d_wv2", "status": "accepted", "supersedes": "d_wv1"},
        {"document_ids": "d_wv3", "status": "accepted"},
        {"document_ids": "d_wv_mine", "status": "accepted"},
    ):
        async with database.async_session() as db:
            await record_document_review(db, entity_id=EW, actor_id="u_ws_owner", source_kind="chat",
                                         check_access=False, **kwargs)
            await db.commit()
    async with database.async_session() as db:
        (await db.get(Document, "d_wv3")).is_trashed = True
        await db.commit()
    async with database.async_session() as db:
        evidence = (await db.execute(select(RuntimeEvidence.details, RuntimeEvidence.workspace_id).where(
            RuntimeEvidence.entity_id == EW, RuntimeEvidence.evidence_type == "document_review"))).all()
        lines = await recent_workspace_verdicts(db, entity_id=EW, workspace_id=WS)
        assert await recent_workspace_verdicts(db, entity_id=EW, workspace_id=WS, limit=2) == lines[:2]
    # A personal file's verdict belongs to no Workspace.
    assert {details["document_ids"][0]: ws for details, ws in evidence} == {
        "d_wv1": WS, "d_wv2": WS, "d_wv3": WS, "d_wv_mine": None}
    assert len(lines) == 3
    assert lines[0].startswith("cover.png (d_wv3): accepted · ") and lines[0].endswith(" · in the trash")
    assert lines[1].startswith("cut-v2.mp4 (d_wv2): accepted · ")
    # The older file's line shows the later replacement.
    assert lines[2].startswith("cut-v1.mp4 (d_wv1): rejected · ")
    assert lines[2].endswith(" · logo drift · superseded by cut-v2.mp4 (d_wv2)")

    rendered = await section(**workspace_turn)
    assert rendered == (
        "## File verdicts\nWhat people decided about files in this Workspace, newest first. "
        "A rejected or superseded file is not the one to use or deliver.\n" + "\n".join(f"- {l}" for l in lines))
    assert await section(runtime_surface=ChatSurface.GLOBAL_OWNER_CHAT.value) is None
    assert await section(workspace_id="ws_other", runtime_surface=ChatSurface.WORKSPACE_CHAT.value) is None
    assert await section(workspace_id=WS, runtime_surface=ChatSurface.EXTERNAL_CHANNEL_CHAT.value) is None
