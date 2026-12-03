"""remember: who may write which memory layer, how entries are edited, and undo."""
import os

import pytest

from packages.core.config import get_settings
from packages.core.memory.layers import MemoryTurnScope, org_memory_path, personal_memory_path, workspace_memory_path
from packages.core.memory.remember import MemoryWriteRefused, apply_memory_edit, contains_secret

E, OWNER, MEMBER, WS = "ent_remember", "user_rem_owner", "user_rem_member", "ws_remember"


def test_entries_are_edited_by_section_and_line():
    text = apply_memory_edit("", layer="workspace", action="add", content="VC has no cup threshold", section="Corrections")
    text = apply_memory_edit(text, layer="workspace", action="add", content="Draft before sending")
    text = apply_memory_edit(text, layer="workspace", action="add", content="Logo drifted in v7", section="corrections")
    corrections = text.split("## Corrections")[1]
    assert "VC has no cup threshold" in corrections and "Logo drifted in v7" in corrections
    assert apply_memory_edit(text, layer="workspace", action="add", content="Logo drifted   in v7") == text

    text = apply_memory_edit(text, layer="workspace", action="update", entry="cup threshold",
                             content="VC and I-3.0 have capacities, not thresholds")
    assert "no cup threshold" not in text and "capacities, not thresholds" in text
    text = apply_memory_edit(text, layer="workspace", action="remove", entry="Logo drifted")
    assert "Logo drifted" not in text
    with pytest.raises(MemoryWriteRefused):
        apply_memory_edit(text, layer="workspace", action="remove", entry="nothing like this")

    # A write carries its day; the same statement on a later day is still one entry.
    def edit(base, action, day, **kw):
        return apply_memory_edit(base, layer="workspace", action=action, today=day, **kw)

    dated = edit(text, "add", "2026-11-13", content="Quote the cost first", section="Corrections")
    assert "- [2026-11-13] Quote the cost first" in dated
    assert edit(dated, "add", "2026-11-14", content="Quote the cost first") == dated
    updated = edit(dated, "update", "2026-11-15", entry="Quote the cost", content="Quote cost and time first")
    assert "- [2026-11-15] Quote cost and time first" in updated and "2026-11-13" not in updated


SETUP_BLOCK = (
    "\n<!-- runtime-learning:01SETUP -->\n## Runtime Learning: About Ops\n"
    "- Source: workspace_setup.\n- Workspace memory: CANARY-SETUP charter\n<!-- /runtime-learning -->\n"
)
LEARNED_BLOCK = (
    "\n<!-- runtime-learning:01LEARNED -->\n## Runtime Learning: Cup sizes\n"
    "- Source: chat.\n- Workspace memory: CANARY-LEARNED\n<!-- /runtime-learning -->\n"
)


def test_workspace_memory_reads_without_what_setup_seeded():
    from packages.core.memory.canonical import WORKSPACE_MEMORY_FILES, workspace_memory_text

    template = WORKSPACE_MEMORY_FILES["MEMORY.md"].default_body
    assert workspace_memory_text(template) == ""
    assert workspace_memory_text(template + SETUP_BLOCK) == ""
    # As staging files look after a first write: real entries below the seeded part.
    text = workspace_memory_text(template + SETUP_BLOCK + LEARNED_BLOCK + "\n## Facts\n- VC has no cup threshold\n")
    assert text.startswith("# Workspace Memory") and "CANARY-LEARNED" in text and "- VC has no cup threshold" in text
    assert "CANARY-SETUP" not in text and "## Stable Facts" not in text and "Add durable facts" not in text


def test_sections_never_match_the_file_title():
    text = apply_memory_edit("", layer="preferences", action="add", content="Reply in Chinese", section="Preferences")
    text = apply_memory_edit(text, layer="preferences", action="add", content="Send drafts first", section="Guidance")
    text = apply_memory_edit(text, layer="preferences", action="add", content="No emoji", section="Preferences")
    assert text.split("## Guidance")[0].count("- ") == 2


@pytest.mark.parametrize("text, secret", [
    ("API key sk-proj-abcdefgh12345678", True),
    ("验证码 482913", True),
    ("my password is hunter22", True),
    # Construct the fake token at runtime so the OSS source scan stays strict.
    ("token ghp_" + "abcdefghijklmnopqrstuvwxyz0123", True),
    ("I post on pinterest daily", False),
    ("Prefers password managers over sticky notes", False),
    ("Reply in Chinese", False),
])
def test_secrets_are_recognised_by_shape(text, secret):
    assert contains_secret(text) is secret


@pytest.fixture
def remember_fs(tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "MANOR_FS_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "MANOR_FS_ENABLED", True)
    monkeypatch.setattr(settings, "DEPLOYMENT_MODE", "self_hosted")
    from packages.core.services.entity_fs import provision_entity_filesystem

    provision_entity_filesystem(E, "Remember Inc")
    return tmp_path


def _read(path):
    return open(path, encoding="utf-8").read() if os.path.exists(path) else ""


async def test_writes_follow_layer_permissions_and_can_be_undone(client, remember_fs):
    import packages.core.database as database
    from sqlalchemy import select
    from packages.core.memory.remember import remember_memory
    from packages.core.models.runtime_learning import AgentLearningCandidate
    from packages.core.models.user import User
    from packages.core.models.workspace import Workspace, WorkspaceStaff

    async with database.async_session() as db:
        db.add_all([
            User(id=OWNER, entity_id=E, email="rem-owner@test.invalid", password_hash="test", role="owner"),
            User(id=MEMBER, entity_id=E, email="rem-member@test.invalid", password_hash="test", role="member"),
            Workspace(id=WS, entity_id=E, name="Remember Ops", status="active"),
            WorkspaceStaff(workspace_id=WS, user_id=MEMBER, role="editor", status="active"),
        ])
        await db.commit()

    own_owner = MemoryTurnScope(False, True, OWNER, None)
    own_member = MemoryTurnScope(False, True, MEMBER, None)
    member_in_ws = MemoryTurnScope(False, False, MEMBER, WS)
    scheduled_run = MemoryTurnScope(False, False, None, WS)

    async with database.async_session() as db:
        async def write(scope, target, content="", action="add", **kw):
            return await remember_memory(db, scope, entity_id=E, target=target, action=action, content=content,
                                         conversation_id="c_rem", **kw)

        assert (await write(own_owner, "org", "Brand name is spoken as one word"))["status"] == "saved"
        with pytest.raises(MemoryWriteRefused):
            await write(own_member, "org", "Members cannot set company memory")
        with pytest.raises(MemoryWriteRefused):
            await write(own_member, "workspace", "No Workspace in the outer chat")
        with pytest.raises(MemoryWriteRefused):
            await write(scheduled_run, "my_preferences", "A run has no speaker")
        with pytest.raises(MemoryWriteRefused):
            await write(MemoryTurnScope(True, False, None, None), "workspace", "External channels never write")
        with pytest.raises(MemoryWriteRefused):
            await write(own_member, "my_preferences", "my password is hunter22")

        # What setup seeded is replaced, not kept around the first entry; learned blocks stay.
        from packages.core.memory.canonical import WORKSPACE_MEMORY_FILES

        template = WORKSPACE_MEMORY_FILES["MEMORY.md"].default_body
        os.makedirs(os.path.dirname(workspace_memory_path(E, WS)), exist_ok=True)
        with open(workspace_memory_path(E, WS), "w", encoding="utf-8") as f:
            f.write(template + SETUP_BLOCK + LEARNED_BLOCK)
        await write(member_in_ws, "workspace", "VC has no cup threshold", section="Corrections")
        placeholder = next(line for line in template.splitlines() if line.startswith("- "))
        seeded = _read(workspace_memory_path(E, WS))
        assert placeholder not in seeded and "CANARY-SETUP" not in seeded and "CANARY-LEARNED" in seeded
        await write(scheduled_run, "workspace", "Quote the cost before generating shots")
        await write(member_in_ws, "my_preferences", "Reply in Chinese")
        assert "Reply in Chinese" in _read(personal_memory_path(E, MEMBER, "preferences"))
        assert "Brand name" in _read(org_memory_path(E))

        # The speaker's latest write in this conversation is rolled back.
        assert (await write(member_in_ws, "my_preferences", action="undo"))["status"] == "undone"
        assert "Reply in Chinese" not in _read(personal_memory_path(E, MEMBER, "preferences"))
        workspace_text = _read(workspace_memory_path(E, WS))
        assert "VC has no cup threshold" in workspace_text and "Quote the cost" in workspace_text

        rows = (await db.scalars(select(AgentLearningCandidate).where(
            AgentLearningCandidate.entity_id == E, AgentLearningCandidate.candidate_type == "memory",
        ))).all()
        assert sorted(r.status for r in rows) == ["applied", "applied", "applied", "rolled_back"]
        assert {r.user_id for r in rows} == {OWNER, MEMBER, None}



def test_tidy_merges_into_the_newest_source_and_keeps_other_lines():
    from packages.core.memory.entries import file_entries
    from packages.core.memory.manager import _validate
    from packages.core.memory.tidy import tidied_text

    base = (
        "# Workspace memory\n\nHand-written note.\n\n- Structured note\n\n  - CANARY-NESTED\n"
        "\n## Facts\n- VC has a 1000-cup threshold\n"
        "- [2026-11-02] Audience is solo founders\n\n## Decisions\n- [2026-11-10] VC has no cup threshold\n"
        "- Test brochure v1 is the draft\n" + LEARNED_BLOCK
    )
    chosen = file_entries(base)
    # Lines of a learned block are not entries.
    assert [e.text for e in chosen] == [
        "VC has a 1000-cup threshold", "Audience is solo founders",
        "VC has no cup threshold", "Test brochure v1 is the draft",
    ]
    payload = {"entries": [{"id": f"e{n}", "section": e.section, "date": e.date, "text": e.text}
                           for n, e in enumerate(chosen)]}
    decision = _validate("tidy", {
        "merged": [{"body": "Audience is solo founders and makers", "sources": ["e1", "e3"]}],
        "superseded": [{"id": "e0", "by": "e2"}],
    }, payload)
    after, dropped = tidied_text(base, chosen, decision)
    # A merged entry keeps the place and date of its newest source; what the answer
    # does not name stays as it was.
    assert "## Facts\n- [2026-11-02] Audience is solo founders and makers" in after
    assert "Test brochure" not in after and "1000-cup" not in after and dropped == ["VC has a 1000-cup threshold"]
    assert "## Decisions\n- [2026-11-10] VC has no cup threshold" in after
    assert "Hand-written note." in after and "CANARY-LEARNED" in after
    assert "- Structured note\n\n  - CANARY-NESTED" in after
    assert tidied_text(base, chosen, _validate("tidy", {}, payload))[0].strip() == base.strip()

    for answer in (
        {"merged": [{"body": "x", "sources": ["e0"]}]},  # one entry is never reworded
        {"merged": [{"body": "x", "sources": ["e0", "e9"]}]},
        {"merged": [{"body": "x", "sources": ["e0", "e1"]}], "superseded": [{"id": "e0", "by": "e2"}]},
        {"superseded": [{"id": "e0", "by": "e2"}, {"id": "e2", "by": "e0"}]},  # nothing would be left
    ):
        with pytest.raises(ValueError):
            _validate("tidy", answer, payload)


async def test_tidy_does_not_spend_without_its_shared_cooldown(remember_fs, monkeypatch):
    from unittest.mock import AsyncMock
    from packages.core.cache import cache
    from packages.core.memory import manager, tidy

    path = org_memory_path(E)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    before = "# Organization\n" + "\n".join(f"- Entry {i} " + "x" * 80 for i in range(70))
    with open(path, "w", encoding="utf-8") as f:
        f.write(before)
    monkeypatch.setattr(cache, "acquire_lease", AsyncMock(return_value=None))
    worker = AsyncMock(return_value={"merged": [], "superseded": []})
    monkeypatch.setattr(manager, "run_memory_skill", worker)

    assert await tidy.tidy_memory_layer(E, "org") == {
        "status": "skipped", "reason": "rate_limit_unavailable",
    }
    worker.assert_not_awaited()
    assert _read(path) == before


@pytest.mark.parametrize("deleted", ["workspace", "user", "entity", "workspace_during"])
async def test_tidy_rechecks_its_owner_before_model_and_file_commit(client, remember_fs, monkeypatch, deleted):
    from datetime import UTC, datetime
    from sqlalchemy import select
    import packages.core.database as database
    from packages.core.memory import manager, tidy
    from packages.core.models.runtime_learning import AgentLearningCandidate
    from packages.core.models.user import Entity, User
    from packages.core.models.workspace import Workspace

    ws = "ws_tidy_lifecycle"
    layer = "private" if deleted == "user" else "workspace"
    kwargs = {"user_id": OWNER} if layer == "private" else {"workspace_id": ws}
    path = personal_memory_path(E, OWNER, layer) if layer == "private" else workspace_memory_path(E, ws)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    before = "# Memory\n" + "\n".join(f"- Entry {i} " + "x" * 80 for i in range(70))
    with open(path, "w", encoding="utf-8") as f:
        f.write(before)
    async with database.async_session() as db:
        owners = {
            "entity": Entity(id=E, name="Tidy lifecycle"),
            "user": User(id=OWNER, entity_id=E, email="tidy@test.invalid", password_hash="test", role="owner"),
            "workspace": Workspace(id=ws, entity_id=E, name="Tidy lifecycle", status="active"),
        }
        db.add_all(owners.values())
        if deleted != "workspace_during":
            owners[deleted].deleted_at = datetime.now(UTC)
        await db.commit()

    calls = []

    async def merge(operation, payload, **scope):
        calls.append(scope)
        if deleted == "workspace_during":
            async with database.async_session() as db:
                workspace = await db.get(Workspace, ws)
                workspace.deleted_at = datetime.now(UTC)
                await db.commit()
        ids = [item["id"] for item in payload["entries"]]
        return manager._validate("tidy", {"merged": [{"body": "Merged", "sources": ids[:60]}]}, payload)

    monkeypatch.setattr(manager, "run_memory_skill", merge)
    assert await tidy.tidy_memory_layer(E, layer, **kwargs) == {
        "status": "skipped", "reason": "scope_unavailable",
    }
    assert len(calls) == (1 if deleted == "workspace_during" else 0)
    assert _read(path) == before
    async with database.async_session() as db:
        assert await db.scalar(select(AgentLearningCandidate.id).where(
            AgentLearningCandidate.entity_id == E, AgentLearningCandidate.created_by == "tidy",
        )) is None


async def test_a_file_over_its_limit_is_tidied_with_an_audit_row(client, remember_fs, monkeypatch):
    import packages.core.database as database
    from sqlalchemy import select
    from packages.core.memory import manager, tidy
    from packages.core.memory.layers import SOFT_LIMITS
    from packages.core.memory.remember import remember_memory
    from packages.core.models.runtime_learning import AgentLearningCandidate
    from packages.core.models.user import Entity
    from packages.core.models.workspace import Workspace

    ws = "ws_remember_tidy"
    path = workspace_memory_path(E, ws)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("# Workspace memory\n## Facts\n" + "\n".join(f"- OLD-{i} " + "x" * 80 for i in range(70)) + "\n")
    asked = []
    monkeypatch.setattr(tidy, "request_memory_tidy", lambda entity_id, layer, **kw: asked.append((layer, kw)))

    async with database.async_session() as db:
        db.add(Entity(id=E, name="Tidy Ops"))
        db.add(Workspace(id=ws, entity_id=E, name="Tidy Ops", status="active"))
        await db.commit()
        saved = await remember_memory(db, MemoryTurnScope(False, False, None, ws), entity_id=E, target="workspace",
                                      action="add", content="CANARY-NEWEST", section="Facts")
    assert saved["status"] == "saved" and "merged in the background" in saved["note"]
    assert asked == [("workspace", {"workspace_id": ws, "user_id": None})]

    async def merge_old(operation, payload, **_scope):
        assert operation == "tidy"
        ids = [item["id"] for item in payload["entries"]]
        return manager._validate("tidy", {"merged": [{"body": "MERGED-OLD", "sources": ids[:60]}]}, payload)

    async def write_meanwhile(operation, payload, **scope):
        with open(path, "a", encoding="utf-8") as f:
            f.write("- WRITTEN-MEANWHILE\n")
        return await merge_old(operation, payload, **scope)

    # A write that lands while the model works is never overwritten.
    monkeypatch.setattr(manager, "run_memory_skill", write_meanwhile)
    assert (await tidy.tidy_memory_layer(E, "workspace", workspace_id=ws))["status"] == "changed"
    assert "OLD-0 " in _read(path) and "WRITTEN-MEANWHILE" in _read(path)

    monkeypatch.setattr(manager, "run_memory_skill", merge_old)
    result = await tidy.tidy_memory_layer(E, "workspace", workspace_id=ws)
    assert result["status"] == "tidied" and (result["merged"], result["into"]) == (60, 1)
    text = _read(path)
    assert "- MERGED-OLD" in text and "OLD-0 " not in text and "OLD-69 " in text
    assert "] CANARY-NEWEST" in text and "WRITTEN-MEANWHILE" in text and len(text) <= SOFT_LIMITS["workspace"]
    assert (await tidy.tidy_memory_layer(E, "workspace", workspace_id=ws))["status"] == "fits"

    async with database.async_session() as db:
        row = await db.scalar(select(AgentLearningCandidate).where(
            AgentLearningCandidate.entity_id == E, AgentLearningCandidate.created_by == "tidy",
        ))
    assert row.status == "applied" and row.workspace_id == ws and row.payload["dropped"] == []
    assert "OLD-0 " in row.payload["before"] and row.payload["after"].strip() == text.strip()


def test_extraction_may_only_choose_an_offered_layer():
    from packages.core.memory.manager import _validate

    item = {"scope": "fact", "title": "Plan", "body": "Launch in March", "tags": [],
            "source_message_id": "m1", "confidence": 0.6}
    personal = {"source_message_ids": ["m1"], "layers": ["profile", "preferences", "private"]}
    assert _validate("extract", {"entries": [{**item, "layer": "private"}]}, personal)["entries"][0]["layer"] == "private"
    assert _validate("extract", {"entries": [item]}, personal)["entries"][0]["layer"] == "private"
    with pytest.raises(ValueError, match="Invalid memory layer"):
        _validate("extract", {"entries": [{**item, "layer": "workspace"}]}, personal)
