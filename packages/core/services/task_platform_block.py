"""Project an internal Task failure and report it to the deployment operator."""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

BLOCKED_BY_PLATFORM = "platform"
BLOCKED_BY_AGENT = "agent"
#: The agent stopped on a technical problem (a tool, service or environment
#: failed), not on something a person must supply. Retried like a platform
#: fault, without asking anyone; reported to the operator once retries run out.
BLOCKED_BY_SYSTEM = "system"
SYSTEM_BLOCK_EXHAUSTED_CODE = "agent_reported_system_block"
#: Only a person can lift it, and the host knows that without the agent
#: saying so: they stopped the work, their access or credit ended, or a
#: decision of theirs closed.
BLOCKED_BY_PERSON = "person"
#: Why a Task may stop short of done. ``platform`` and ``system`` are the
#: platform's to recover (``platform_recovery``): nobody is asked. ``agent``
#: and ``person`` wait for a person. A stop with no class is not allowed: it
#: would sit in front of the customer with nothing set to recover it.
TASK_BLOCK_CLASSES = frozenset({BLOCKED_BY_PLATFORM, BLOCKED_BY_SYSTEM, BLOCKED_BY_AGENT, BLOCKED_BY_PERSON})

from packages.core.i18n import t

#: What the customer reads on the Task, in its language (``task_block_message``).
#: The technical cause stays in the log metadata and the staff report.
_PLATFORM_BLOCK_KEY = "task.block.platform"
#: What the customer reads when the agent stopped on a technical problem.
_SYSTEM_BLOCK_KEY = "task.block.system"
TASK_PLATFORM_BLOCK_MESSAGE = t(_PLATFORM_BLOCK_KEY, "en")
TASK_SYSTEM_BLOCK_MESSAGE = t(_SYSTEM_BLOCK_KEY, "en")


def task_block_message(blocked_by: str, locale: str | None) -> str:
    """The customer's line for a platform or system stop, in the Task's language."""
    return t(_PLATFORM_BLOCK_KEY if blocked_by == BLOCKED_BY_PLATFORM else _SYSTEM_BLOCK_KEY, locale or "en")


async def report_task_platform_block(
    *,
    task_id: str,
    entity_id: str | None,
    workspace_id: str | None,
    code: str,
    cause: str,
    details: dict[str, Any] | None = None,
) -> None:
    """Report a committed platform block; never changes Task state.

    Call after the BLOCKED transition commits. The report is deduplicated per
    Task and code, so a re-woken Task does not page twice.
    """
    logger.error("Task %s blocked by internal issue %s: %s", task_id, code, cause)
    from packages.core.services.platform_faults import report_platform_fault

    await report_platform_fault(
        target=f"task:{task_id}",
        code=code,
        summary=cause,
        context={
            "task_id": task_id,
            "entity_id": entity_id,
            "workspace_id": workspace_id,
            **{
                key: details[key]
                for key in ("plan_id", "platform_error", "tool", "operation")
                if isinstance(details, dict) and details.get(key)
            },
        },
    )


__all__ = [
    "BLOCKED_BY_AGENT",
    "BLOCKED_BY_PERSON",
    "BLOCKED_BY_PLATFORM",
    "BLOCKED_BY_SYSTEM",
    "SYSTEM_BLOCK_EXHAUSTED_CODE",
    "TASK_BLOCK_CLASSES",
    "TASK_PLATFORM_BLOCK_MESSAGE",
    "TASK_SYSTEM_BLOCK_MESSAGE",
    "report_task_platform_block",
    "task_block_message",
]
