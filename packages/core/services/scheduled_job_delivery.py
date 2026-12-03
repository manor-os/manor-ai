"""Where a scheduled Job's result goes.

A Job names one destination in ``default_delivery_mode``, in the vocabulary of
the shared delivery contract (``DeliveryPolicy``): a Chat surface kind, or a
notification channel that reaches the Job's owner. Anything else, or nothing,
keeps the result in the Job's run history only.
"""
from __future__ import annotations

from typing import Any, get_args

from sqlalchemy import select

from packages.core.constants.execution import ScheduledResultProjectionKind
from packages.core.contracts.agent_initiative import DeliverySurface, NotificationPolicy
from packages.core.models.task import Conversation

WORKSPACE_CHAT_DELIVERY = "workspace_chat"
CONVERSATION_DELIVERY = "conversation"
#: What a person calls the conversation they are asking from. Only a chat tool
#: accepts it; the Job records the surface it resolves to.
HERE_DELIVERY = "here"

SCHEDULED_JOB_SURFACE_DELIVERY_MODES: tuple[str, ...] = get_args(
    DeliverySurface.model_fields["kind"].annotation
)
SCHEDULED_JOB_CHANNEL_DELIVERY_MODES: tuple[str, ...] = get_args(
    get_args(NotificationPolicy.model_fields["channels"].annotation)[0]
)
SCHEDULED_JOB_DELIVERY_MODES: tuple[str, ...] = (
    *SCHEDULED_JOB_SURFACE_DELIVERY_MODES,
    *SCHEDULED_JOB_CHANNEL_DELIVERY_MODES,
)

_CHANNEL_LABELS = {
    "inapp": "Manor notifications",
    "email": "email",
    "telegram": "Telegram",
    "wechat": "WeChat",
    "slack": "Slack",
    "discord": "Discord",
}


class ScheduledJobDeliveryError(ValueError):
    """A named destination cannot receive this Job's results."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def scheduled_job_delivery_mode(job: Any) -> str:
    """Where a Job's result goes; a Workspace's own automation reports where its people read."""
    return str(
        job.default_delivery_mode
        or ("workspace_chat" if str(job.job_id or "").startswith("wa:") else "")
    ).strip()


def scheduled_job_delivery_kind(mode: str | None) -> ScheduledResultProjectionKind | None:
    """The projection a delivery mode asks for, or None when it asks for none."""
    value = str(mode or "").strip()
    if value == WORKSPACE_CHAT_DELIVERY:
        return ScheduledResultProjectionKind.WORKSPACE_CHAT
    if value == CONVERSATION_DELIVERY:
        return ScheduledResultProjectionKind.CONVERSATION
    if value in SCHEDULED_JOB_CHANNEL_DELIVERY_MODES:
        return ScheduledResultProjectionKind.NOTIFICATION
    return None


def scheduled_job_delivery_sentence(mode: str | None) -> str:
    """One true sentence about where each run's result arrives."""
    value = str(mode or "").strip()
    if value == CONVERSATION_DELIVERY:
        return "Each run's result is posted in this conversation."
    if value == WORKSPACE_CHAT_DELIVERY:
        return "Each run's result is posted in the Workspace chat."
    if value == "inapp":
        return "Each run's result goes to the Manor notifications of the person who asked."
    if value in SCHEDULED_JOB_CHANNEL_DELIVERY_MODES:
        return (
            f"Each run's result is sent to the person who asked by {_CHANNEL_LABELS[value]}, "
            "and to their Manor notifications."
        )
    return (
        "No destination is recorded: each run's result stays in this automation's "
        "run history and nobody is messaged."
    )


def scheduled_job_delivery_note(mode: str | None) -> str:
    """What a run is told when the platform delivers its final reply."""
    value = str(mode or "").strip()
    if value == WORKSPACE_CHAT_DELIVERY:
        place = "posts your final reply to this Workspace's chat"
    elif value == CONVERSATION_DELIVERY:
        place = "posts your final reply to the conversation this automation reports in"
    elif value in SCHEDULED_JOB_CHANNEL_DELIVERY_MODES:
        place = f"sends your final reply to this automation's owner by {_CHANNEL_LABELS[value]}"
    else:
        return ""
    return (
        f"The platform {place}, which is how this "
        "result reaches its people. Write the reply for them; do not send it another way "
        "or mention its delivery."
    )


async def scheduled_job_delivery_conversation(
    db,
    *,
    entity_id: str | None,
    workspace_id: str | None,
    user_id: str | None,
    conversation_id: str | None,
) -> Conversation | None:
    """The conversation, only when this Job may post results into it.

    A Workspace conversation takes results from that Workspace's Jobs; a
    personal conversation takes them only from its own person's Jobs.
    """
    if not entity_id or not conversation_id:
        return None
    conversation = (await db.execute(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.entity_id == entity_id,
            Conversation.status == "active",
        )
    )).scalar_one_or_none()
    if conversation is None:
        return None
    if conversation.workspace_id:
        return conversation if str(conversation.workspace_id) == str(workspace_id or "") else None
    return conversation if user_id and str(conversation.user_id or "") == str(user_id) else None


async def _channel_reaches_user(
    db,
    *,
    entity_id: str,
    user_id: str,
    channel: str,
) -> bool:
    from packages.core.services.notification_routing import resolve_channel_targets

    targets = await resolve_channel_targets(
        db,
        entity_id=entity_id,
        user_id=user_id,
        kind="agent_message",
        explicit_channels=[channel],
    )
    return any(target.channel_type == channel for target in targets)


async def resolve_scheduled_job_delivery(
    db,
    *,
    requested: str | None,
    entity_id: str,
    workspace_id: str | None,
    conversation_id: str | None,
    user_id: str | None,
) -> str | None:
    """Check a destination someone named and return the mode the Job records.

    ``conversation_id`` and ``user_id`` are the caller's own: the conversation
    the request came from and the person who will receive a channel delivery.
    """
    value = str(requested or "").strip().lower()
    if not value:
        return None
    if value in {HERE_DELIVERY, CONVERSATION_DELIVERY}:
        conversation = await scheduled_job_delivery_conversation(
            db,
            entity_id=entity_id,
            workspace_id=workspace_id,
            user_id=user_id,
            conversation_id=conversation_id,
        )
        if conversation is None:
            raise ScheduledJobDeliveryError(
                "delivery_conversation_unavailable",
                "There is no conversation this automation can post its results to. "
                "Name another destination.",
            )
        if conversation.workspace_id and conversation.scope == "workspace_main":
            # The Workspace's own chat: recorded by kind, so it travels with a Blueprint.
            return WORKSPACE_CHAT_DELIVERY
        return CONVERSATION_DELIVERY
    if value == WORKSPACE_CHAT_DELIVERY:
        if not workspace_id:
            raise ScheduledJobDeliveryError(
                "delivery_workspace_required",
                "Only an automation that belongs to a Workspace can post to a Workspace chat.",
            )
        return value
    if value in SCHEDULED_JOB_CHANNEL_DELIVERY_MODES:
        if not user_id:
            raise ScheduledJobDeliveryError(
                "delivery_recipient_required",
                "A channel delivery needs the person who receives it; this automation has none.",
            )
        if value != "inapp" and not await _channel_reaches_user(
            db, entity_id=entity_id, user_id=user_id, channel=value,
        ):
            label = _CHANNEL_LABELS[value]
            raise ScheduledJobDeliveryError(
                "delivery_channel_not_connected",
                f"{label[:1].upper()}{label[1:]} is not connected for this person, so results "
                "cannot be delivered there. They can connect it in their notification "
                "settings, or name another destination.",
            )
        return value
    raise ScheduledJobDeliveryError(
        "delivery_destination_unknown",
        "Results can go to: " + ", ".join((HERE_DELIVERY, *SCHEDULED_JOB_DELIVERY_MODES)) + ".",
    )


__all__ = [
    "CONVERSATION_DELIVERY",
    "HERE_DELIVERY",
    "SCHEDULED_JOB_CHANNEL_DELIVERY_MODES",
    "SCHEDULED_JOB_DELIVERY_MODES",
    "SCHEDULED_JOB_SURFACE_DELIVERY_MODES",
    "WORKSPACE_CHAT_DELIVERY",
    "ScheduledJobDeliveryError",
    "resolve_scheduled_job_delivery",
    "scheduled_job_delivery_conversation",
    "scheduled_job_delivery_kind",
    "scheduled_job_delivery_mode",
    "scheduled_job_delivery_note",
    "scheduled_job_delivery_sentence",
]
