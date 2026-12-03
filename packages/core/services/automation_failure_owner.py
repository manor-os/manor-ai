"""Whose problem a failed automation run is: Manor's or the customer's.

Only what the customer can act on reaches them. A run is the customer's only
when a known signal says so (no credits, their own model key, a connection they
must fix, a step the Workflow's author made stop). Everything else, an
unrecognised failure included, is the platform's to recover and report.
"""
from __future__ import annotations

import re
from enum import StrEnum
from typing import Any, Optional

from packages.core.ai.workflow_failure import PLATFORM_FAILURE_KIND
from packages.core.governance.error_signatures import failure_code

FAILURE_OWNER_KEY = "failure_owner"


class FailureOwner(StrEnum):
    PLATFORM = "platform"
    CUSTOMER = "customer"


#: Known failures only the customer can clear.
_CUSTOMER_FAILURE_CODES = frozenset({
    "app_permission_denied",
    "chrome_unavailable",
    "credits_exhausted",
    "project_folder_missing",
    "worker_not_claimed",
    "worker_not_paired",
})
#: The fixed sentences for a model route only the customer can repair. An outage
#: on their provider has its own sentence and clears without them.
_CUSTOMER_MODEL_SETUP = re.compile(
    r"your byok model provider returned an error"
    r"|self-hosted mode requires your own",
    re.I,
)
#: Step failures that describe the run's inputs or an account limit.
_CUSTOMER_STEP_CODES = frozenset({"input_schema_validation_failed", "knowledge_storage_limit"})


def failure_owner_from_error(error: Any) -> FailureOwner:
    """Classify a failure message; an unrecognised one is the platform's."""
    if failure_code(error) in _CUSTOMER_FAILURE_CODES:
        return FailureOwner.CUSTOMER
    if isinstance(error, str) and _CUSTOMER_MODEL_SETUP.search(error):
        return FailureOwner.CUSTOMER
    return FailureOwner.PLATFORM


def failed_workflow_step(run: Any) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """The step that failed this run and its result, read from the frozen definition."""
    results = run.step_results if isinstance(run.step_results, dict) else {}
    current = results.get(run.current_step_id)
    step_id, result = run.current_step_id, current
    if not (isinstance(current, dict) and current.get("status") == "failed"):
        step_id, result = next(
            (
                (key, value) for key, value in reversed(results.items())
                if isinstance(value, dict) and value.get("status") == "failed"
            ),
            (None, None),
        )
    snapshot = run.execution_snapshot if isinstance(run.execution_snapshot, dict) else {}
    step = next(
        (
            item for item in snapshot.get("steps") or []
            if isinstance(item, dict) and str(item.get("id") or "") == str(step_id)
        ),
        None,
    )
    return step, result


def workflow_run_failure_owner(run: Any) -> FailureOwner:
    """Classify a failed Workflow run from the step that stopped it."""
    step, result = failed_workflow_step(run)
    if isinstance(result, dict):
        platform_failure = result.get("platform_failure")
        if isinstance(platform_failure, dict) and platform_failure.get("kind") == PLATFORM_FAILURE_KIND:
            return FailureOwner.PLATFORM
        if result.get("code") in _CUSTOMER_STEP_CODES or (step or {}).get("type") == "stop":
            return FailureOwner.CUSTOMER
        if result.get("error"):
            return failure_owner_from_error(str(result["error"]))
    return failure_owner_from_error(str(getattr(run, "error", "") or ""))


def scheduled_run_failure_owner(run: Any) -> FailureOwner:
    """Who owns a failed occurrence: what settlement recorded, else its error."""
    result = run.result if isinstance(run.result, dict) else {}
    recorded = result.get(FAILURE_OWNER_KEY)
    if recorded in set(FailureOwner):
        return FailureOwner(recorded)
    return failure_owner_from_error(str(run.error or ""))


__all__ = [
    "FAILURE_OWNER_KEY",
    "FailureOwner",
    "failed_workflow_step",
    "failure_owner_from_error",
    "scheduled_run_failure_owner",
    "workflow_run_failure_owner",
]
