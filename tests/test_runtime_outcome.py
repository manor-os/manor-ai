"""The single outcome vocabulary: host effect_state x model disposition."""

from __future__ import annotations

import pytest

from packages.core.ai.runtime.outcome import (
    Disposition,
    RunOutcome,
    decide_outcome,
)
from packages.core.ai.runtime.receipts import EffectState


@pytest.mark.parametrize(
    ("effect", "disposition", "outcome", "retryable", "do_not_replay"),
    [
        (EffectState.NONE, Disposition.SUCCESS, RunOutcome.COMPLETED, False, False),
        (EffectState.NONE, Disposition.NON_SUCCESS, RunOutcome.COMPLETED_NON_SUCCESS, True, False),
        (EffectState.NONE, Disposition.UNDECLARED, RunOutcome.FAILED, True, False),
        (EffectState.CONFIRMED, Disposition.SUCCESS, RunOutcome.COMPLETED, False, False),
        (EffectState.CONFIRMED, Disposition.NON_SUCCESS, RunOutcome.COMPLETED_NON_SUCCESS, False, False),
        (EffectState.CONFIRMED, Disposition.UNDECLARED, RunOutcome.FAILED, False, False),
        # An unconfirmed effect can never be reported as success.
        (EffectState.UNCONFIRMED, Disposition.SUCCESS, RunOutcome.COMPLETED_NON_SUCCESS, False, True),
        (EffectState.UNCONFIRMED, Disposition.NON_SUCCESS, RunOutcome.COMPLETED_NON_SUCCESS, False, True),
        (EffectState.UNCONFIRMED, Disposition.UNDECLARED, RunOutcome.FAILED, False, True),
    ],
)
def test_outcome_table(effect, disposition, outcome, retryable, do_not_replay):
    decision = decide_outcome(effect, disposition)
    assert decision.outcome is outcome
    assert decision.effect_state is effect
    assert decision.retryable is retryable
    assert decision.do_not_replay is do_not_replay


def test_decision_control_projection_is_flat_and_json_safe():
    decision = decide_outcome(EffectState.UNCONFIRMED, Disposition.NON_SUCCESS)
    assert decision.as_control() == {
        "kind": "outcome",
        "outcome": "completed_non_success",
        "effect_state": "unconfirmed",
        "retryable": False,
        "do_not_replay": True,
        "downgraded_success": False,
    }
    assert decide_outcome(EffectState.UNCONFIRMED, Disposition.SUCCESS).as_control()["downgraded_success"] is True


def test_replay_fields_from_control():
    from packages.core.ai.runtime.outcome import replay_fields_from_control

    assert replay_fields_from_control(None) == {}
    assert replay_fields_from_control({"kind": "tool_error"}) == {}
    assert replay_fields_from_control({"retryable": False}) == {"retryable": False}
    assert replay_fields_from_control({"do_not_replay": True, "retryable": False, "effect_state": "unconfirmed"}) == {
        "retryable": False, "do_not_replay": True, "effect_state": "unconfirmed",
    }
    # do_not_replay is only ever raised, never lowered, by a control.
    assert replay_fields_from_control({"do_not_replay": False}) == {}
    # Nested result dicts (skill results) carry the control under "control".
    assert replay_fields_from_control({"control": {"do_not_replay": True}}) == {"do_not_replay": True}


def test_replay_fields_from_result_reads_an_unconfirmed_ledger_without_control():
    """A max_rounds stop carries no outcome control, only the ledger state."""
    from types import SimpleNamespace

    from packages.core.ai.runtime.outcome import replay_fields_from_result

    max_rounds = SimpleNamespace(
        stop_reason="max_rounds", control=None,
        tool_evidence={"effect_state": "unconfirmed", "unconfirmed_calls": [{"call_id": "c1", "tool": "send"}]},
    )
    # A call nobody classified may have reached anywhere.
    outside = {"do_not_replay": True, "effect_state": "unconfirmed", "effect_scope": "outside"}
    assert replay_fields_from_result(max_rounds) == outside

    # Unconfirmed calls alone are enough, whatever the aggregate says.
    calls_only = SimpleNamespace(control=None, tool_evidence={"effect_state": "none", "unconfirmed_calls": [{"call_id": "c1"}]})
    assert replay_fields_from_result(calls_only) == outside

    # A valid host ledger state remains available to retry callers.
    clean = SimpleNamespace(control={"retryable": True}, tool_evidence={"effect_state": "confirmed", "unconfirmed_calls": []})
    assert replay_fields_from_result(clean) == {"retryable": True, "effect_state": "confirmed"}
    # A nested receipt cannot be weakened by an incomplete outer ledger. This
    # is the same monotonic ordering used by the host receipt aggregator.
    nested_effect = SimpleNamespace(
        control={"effect_state": "confirmed"},
        tool_evidence={"effect_state": "none", "unconfirmed_calls": []},
    )
    assert replay_fields_from_result(nested_effect) == {"effect_state": "confirmed"}


def _ledger(*calls):
    """One unconfirmed call per (call_id, action_key), as the host classified it."""
    return {
        "effect_state": "unconfirmed",
        "observations": [{"call_id": cid, "tool": "t", "effect_state": "unconfirmed", "effect": "action",
                          "action_key": key} for cid, key in calls],
        "unconfirmed_calls": [{"call_id": cid, "tool": "t"} for cid, _key in calls],
    }


def test_work_that_stayed_in_the_workspace_is_safe_to_run_again():
    # Prod 2026-11-19: a failed generate_video (a Workspace file) blocked every
    # retry and asked the customer to verify an external service.
    from types import SimpleNamespace

    from packages.core.ai.runtime.outcome import attempt_forbids_replay, decide_outcome, Disposition, replay_fields_from_result
    from packages.core.ai.runtime.receipts import EffectState

    outcome = decide_outcome(EffectState.UNCONFIRMED, Disposition.UNDECLARED).as_control()
    files_only = SimpleNamespace(control=outcome, tool_evidence=_ledger(("c1", "workspace.file.create")))
    fields = replay_fields_from_result(files_only)
    assert fields["effect_scope"] == "workspace" and fields["effect_state"] == "unconfirmed"
    assert "do_not_replay" not in fields and attempt_forbids_replay(fields) is False

    # One outward call among them keeps the whole attempt unreplayable.
    sent = SimpleNamespace(control=outcome, tool_evidence=_ledger(
        ("c1", "workspace.file.create"), ("c2", "email.send")))
    fields = replay_fields_from_result(sent)
    assert fields["effect_scope"] == "outside" and fields["do_not_replay"] is True
    assert attempt_forbids_replay(fields) is True

    # A Skill is judged by its merged child calls; without them nothing says where it acted.
    from packages.core.ai.runtime.tool_evidence import runtime_effect_scope

    skill = {"call_id": "s1", "tool": "invoke_skill", "effect_state": "unconfirmed", "effect_source": "child_ledger"}
    child = {"call_id": "s1/c1", "tool": "t", "effect_state": "unconfirmed", "action_key": "workspace.file.create"}
    assert runtime_effect_scope({"observations": [skill, child]}) == "workspace"
    assert runtime_effect_scope({"observations": [skill]}) == "outside"

    # A tool's own refusal to be replayed is never lowered.
    pinned = SimpleNamespace(control={"do_not_replay": True}, tool_evidence=_ledger(("c1", "workspace.file.create")))
    assert replay_fields_from_result(pinned)["do_not_replay"] is True
    assert replay_fields_from_result(SimpleNamespace(control=None, tool_evidence={})) == {}
    assert replay_fields_from_result(None) == {}


def test_replay_fields_from_result_reads_a_dict_skill_result_ledger():
    from packages.core.ai.runtime.outcome import replay_fields_from_result

    skill_result = {
        "content": "x", "stop_reason": "error",
        "control": {"kind": "tool_error", "retryable": True, "do_not_replay": False},
        "tool_evidence": {"effect_state": "unconfirmed", "unconfirmed_calls": []},
    }
    # The ledger raises do_not_replay; the control can never lower it.
    assert replay_fields_from_result(skill_result) == {
        "retryable": True, "do_not_replay": True, "effect_state": "unconfirmed",
    }
    assert replay_fields_from_result({"control": {"do_not_replay": True}}) == {"do_not_replay": True}
    assert replay_fields_from_result({"content": "ok", "tool_evidence": {"effect_state": "none"}}) == {
        "effect_state": "none",
    }


def test_attempt_forbids_replay_gates_on_derived_marker_or_effect_receipt():
    from packages.core.ai.runtime.outcome import attempt_forbids_replay

    assert attempt_forbids_replay({"do_not_replay": True}) is True
    assert attempt_forbids_replay({"do_not_replay": True, "retryable": True}) is True
    # Older result projections can retain a host receipt without the derived
    # marker. A retry could duplicate a delivered report or another effect.
    assert attempt_forbids_replay({"effect_state": "confirmed"}) is True
    assert attempt_forbids_replay({"effect_state": "unconfirmed"}) is True
    # retryable=False alone is an exhausted in-loop budget, not an unknown effect.
    assert attempt_forbids_replay({"retryable": False}) is False
    assert attempt_forbids_replay({"retryable": False, "retry_budget_exhausted": True}) is False
    assert attempt_forbids_replay({"effect_state": "none"}) is False
    assert attempt_forbids_replay({"do_not_replay": False}) is False
    assert attempt_forbids_replay(None) is False
