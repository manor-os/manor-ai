"""An Agent step that cannot do its work without something only a person can give.

A step that declares ``expects`` must save a file or take an action, so an Agent
missing a connection or the source material saved a note asking for it. That
note then reached the approval that followed, worded as the deliverable. This
tool is the honest way out: the host ends the run with the ``needs_input``
outcome the Workflow surfaces already show, and Retry runs the step again once
the person has provided what was missing.

What may stop a step is declared, not judged: an account that is not connected,
source material the step cannot get, or a decision the step's own
``config.person_decisions`` leaves to a person. The model's opinion of what it
made or checked (quality, a possible logo, a reflection) never stops a run; it
goes into the step's result for the normal review.
"""
from __future__ import annotations

from typing import Any, Mapping

STEP_NEEDS_PERSON_TOOL_NAME = "stop_step_needs_person"
STEP_NEEDS_PERSON_STOP_REASON = "workflow_step_needs_person"
STEP_NEEDS_PERSON_CODE = "workflow_step_needs_person"
REASON_ACCOUNT = "account_not_connected"
REASON_SOURCE = "source_material_unavailable"
REASON_DECISION = "declared_decision"
STEP_NEEDS_PERSON_REASONS = (REASON_ACCOUNT, REASON_SOURCE, REASON_DECISION)
STEP_NEEDS_PERSON_TOOL = {
    "type": "function", "function": {
        "name": STEP_NEEDS_PERSON_TOOL_NAME,
        "description": (
            "End this Workflow step when you cannot do its actual work without something only a person can "
            "provide: an account that is not connected, source material you cannot get, or a decision this step "
            "lists as one a person makes. The Workflow stops and asks them; nothing later in it runs, including "
            "any approval or delivery. Try what your tools allow first. Your own view of what you made or checked "
            "(quality, taste, a possible logo, mark, text or reflection, anything that only looks wrong) is never a "
            "reason: note it in your result for the person's review and finish the step. Do not call it for a "
            "platform fault that a retry could clear, or when you have already sent or published something."
        ),
        "parameters": {
            "type": "object", "properties": {
                "reason": {
                    "type": "string", "enum": list(STEP_NEEDS_PERSON_REASONS),
                    "description": (
                        f"{REASON_ACCOUNT}: a needed account or connection is not set up. {REASON_SOURCE}: "
                        f"material the step needs cannot be read or found. {REASON_DECISION}: one of the "
                        "decisions this step lists for a person."
                    ),
                },
                "missing": {
                    "type": "string",
                    "description": "What is missing and why the step cannot go on without it, for the person.",
                },
                "ask": {
                    "type": "string",
                    "description": "The one thing the person should do, such as connecting an account.",
                },
            }, "required": ["reason", "missing", "ask"], "additionalProperties": False,
        },
    },
}
STEP_NEEDS_PERSON_GUIDANCE = (
    f"If you cannot do this step's actual work without something only a person can provide, call "
    f"{STEP_NEEDS_PERSON_TOOL_NAME}. Do not save a note, a request or a stand-in in place of what the step "
    "should produce: later steps treat what you save as the real result. Saying so in your reply does not stop "
    "the step; only this tool does. Never call it because of your own judgement of what you made or checked: "
    "write that in your result and finish."
)
STEP_NEEDS_PERSON_TERMINAL_POLICY = {
    "rules": [{
        "tool_names": [STEP_NEEDS_PERSON_TOOL_NAME],
        "stop_reason": STEP_NEEDS_PERSON_STOP_REASON,
    }],
}

_TEXT_LIMIT = 1000


def step_person_decisions(config: Any) -> list[str]:
    """The decisions a step's ``config.person_decisions`` leaves to a person."""
    values = config.get("person_decisions") if isinstance(config, Mapping) else None
    if not isinstance(values, list):
        return []
    return [text for value in values if isinstance(value, str) and (text := value.strip())][:20]


def step_needs_person_guidance(decisions: list[str]) -> str:
    """The step's guidance, naming the decisions it declares for a person."""
    if not decisions:
        return (f"{STEP_NEEDS_PERSON_GUIDANCE} This step lists no decision for a person, so "
                f"{REASON_DECISION} is refused.")
    listed = "\n".join(f"- {decision}" for decision in decisions)
    return (f"{STEP_NEEDS_PERSON_GUIDANCE} Decisions this step leaves to a person "
            f"({REASON_DECISION}); no other decision is one:\n{listed}")


def step_needs_person_refusal(args: Any, decisions: list[str]) -> str | None:
    """Why a call cannot stop the step, or None when it may."""
    if not isinstance(args, Mapping) or step_needs_person_request(args) is None:
        return "Say what is missing and what the person should do."
    reason = args.get("reason")
    if reason not in STEP_NEEDS_PERSON_REASONS:
        return f"Give reason as one of {', '.join(STEP_NEEDS_PERSON_REASONS)}."
    if reason == REASON_DECISION and not decisions:
        return ("This step lists no decision for a person. Your own judgement of what you made or checked does "
                "not stop it: note it in your result and finish the step.")
    return None


def step_needs_person_request(args: Any) -> dict[str, str] | None:
    """The request a tool call makes, or None when it does not say what is needed."""
    if not isinstance(args, Mapping):
        return None
    missing = str(args.get("missing") or "").strip()[:_TEXT_LIMIT]
    ask = str(args.get("ask") or "").strip()[:_TEXT_LIMIT]
    if not (missing and ask):
        return None
    reason = args.get("reason")
    return {"missing": missing, "ask": ask, **({"reason": reason} if reason in STEP_NEEDS_PERSON_REASONS else {})}


def step_needs_person_result(step_id: str, request: Mapping[str, str], **fields: Any) -> dict[str, Any]:
    """A step result that ends the run asking the person; Retry starts at this step."""
    return {
        **fields,
        "status": "completed",
        "code": STEP_NEEDS_PERSON_CODE,
        "output": {"summary": request["missing"]},
        "needs_person": dict(request),
        "retry_state": {
            "retry_from_step_id": step_id,
            "step_id": step_id,
            "observed_problem": request["missing"],
            "required_change": request["ask"],
        },
    }


def step_stopped_for_person(step_results: Any) -> tuple[str, dict[str, Any]] | None:
    """The completed step that asked to stop this run for a person, if any."""
    if not isinstance(step_results, Mapping):
        return None
    for step_id, result in step_results.items():
        if isinstance(result, dict) and result.get("status") == "completed" and result.get("needs_person"):
            return str(step_id), result
    return None


def needs_input_run_result(result: Mapping[str, Any]) -> dict[str, str]:
    """The run's final result, which the Workflow surfaces read as ``needs_input``."""
    request = result.get("needs_person") if isinstance(result.get("needs_person"), Mapping) else {}
    return {
        "status": "needs_input",
        "summary": str(request.get("missing") or ""),
        "next_step": str(request.get("ask") or ""),
    }
