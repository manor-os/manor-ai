"""A Workspace made from a draft only to try its Workflows, then removed.

A trial calls real models for minutes, so its Workspace has to be committed:
the Agents' own sessions must read it. Nobody is meant to see it. It is
created by the draft's ordinary creation, then set apart here before that
transaction commits: paused, with no Automation, and lists and the plan's
count leave it out. Its approval settings are the account's own, untouched.
It is removed whole when the trial ends, by the same deletion every
Workspace gets.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from packages.core.constants.workspaces import REHEARSAL_SETTING
from packages.core.models.workspace import Workspace

logger = logging.getLogger(__name__)


def is_rehearsal_copy(workspace: Any) -> bool:
    return bool((getattr(workspace, "settings", None) or {}).get(REHEARSAL_SETTING))


def not_a_rehearsal_copy():
    """SQL: the Workspaces a person made or was given, which is every one but a trial's."""
    return ~Workspace.settings.has_key(REHEARSAL_SETTING)


async def _own_what_was_made(db: AsyncSession, *, workspace_id: str, entity_id: str) -> None:
    """Make the copy the home of the Agents and Skills its creation made, so they are deleted with it.

    A creation's Agents belong to the account and outlive their Workspace.
    Those made in this transaction for this Workspace exist only for the
    trial; an Agent the draft matched (made earlier) is left as it is.
    """
    from sqlalchemy import func, update

    from packages.core.models.skill import AgentSkillBinding, Skill
    from packages.core.models.workspace import Agent, AgentSubscription

    made = list((await db.execute(select(Agent.id).join(
        AgentSubscription, AgentSubscription.agent_id == Agent.id,
    ).where(AgentSubscription.workspace_id == workspace_id, Agent.entity_id == entity_id,
            Agent.workspace_id.is_(None), Agent.created_at >= func.transaction_timestamp()))).scalars())
    if not made:
        return
    await db.execute(update(Agent).where(Agent.id.in_(made)).values(workspace_id=workspace_id))
    skills = list((await db.execute(select(Skill.id).join(
        AgentSkillBinding, AgentSkillBinding.skill_id == Skill.id,
    ).where(AgentSkillBinding.agent_id.in_(made), Skill.entity_id == entity_id, Skill.workspace_id.is_(None),
            Skill.created_at >= func.transaction_timestamp()))).scalars())
    if skills:
        await db.execute(update(Skill).where(Skill.id.in_(skills)).values(workspace_id=workspace_id))


async def turn_into_rehearsal_copy(db: AsyncSession, *, workspace_id: str, entity_id: str, draft_id: str) -> None:
    """Set a Workspace just created from ``draft_id`` apart as its trial copy. The caller commits.

    Its approval settings are left as creation made them: the account's own.
    No rule is added here, whatever the trial needs.
    """
    from packages.core.services.scheduler_service import delete_workspace_automations

    workspace = (await db.execute(select(Workspace).where(
        Workspace.id == workspace_id, Workspace.entity_id == entity_id).with_for_update())).scalar_one()
    # Paused is a state every part of the runtime knows: started work runs, nothing starts by itself.
    workspace.status = "paused"
    workspace.heartbeat_enabled = False
    workspace.settings = {**(workspace.settings or {}), REHEARSAL_SETTING: draft_id}
    flag_modified(workspace, "settings")
    await _own_what_was_made(db, workspace_id=workspace_id, entity_id=entity_id)
    await delete_workspace_automations(db, workspace_id, entity_id)
    await db.flush()


async def remove_rehearsal_copy(db: AsyncSession, *, workspace_id: str, entity_id: str) -> bool:
    """Delete a trial copy and everything in it. Refuses any other Workspace. The caller commits."""
    from packages.core.services.entity_service import purge_workspace, soft_delete_workspace

    workspace = (await db.execute(select(Workspace).where(
        Workspace.id == workspace_id, Workspace.entity_id == entity_id))).scalar_one_or_none()
    if workspace is None:
        return False
    if not is_rehearsal_copy(workspace):
        logger.error("Workspace %s is not a trial copy and was not removed", workspace_id)
        return False
    if workspace.deleted_at is None:
        await soft_delete_workspace(db, workspace_id, entity_id)
        await db.refresh(workspace)
    # Deleted is already out of every list; what the purge cannot take yet goes with the nightly one.
    if not await purge_workspace(db, workspace_id, expected_deleted_at=workspace.deleted_at):
        logger.warning("Trial copy %s was deleted but not purged yet", workspace_id)
    return True


async def stale_rehearsal_copies(db: AsyncSession, *, older_than_seconds: float) -> list[tuple[str, str]]:
    """Trial copies still standing after their trial must have ended: ``(workspace id, entity id)``."""
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
    return [(str(workspace_id), str(entity_id)) for workspace_id, entity_id in (await db.execute(select(
        Workspace.id, Workspace.entity_id,
    ).where(Workspace.settings.has_key(REHEARSAL_SETTING), Workspace.deleted_at.is_(None),
            Workspace.created_at < cutoff))).all()]
