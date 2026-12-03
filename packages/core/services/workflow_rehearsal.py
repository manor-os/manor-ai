"""Rehearse a Workspace's Workflows: run them for real, keep nothing, reach nothing outside.

A Workflow is checked when it is saved, but only a run shows whether its steps
hand each other what they need. A rehearsal runs the real runner over the real
definitions inside the caller's transaction and rolls everything back. A step
that only reads and writes Manor's own records runs as it would for a person.
A step that calls a model, a tool, a person or another service does not run:
it is stood in for by a made-up result of the shape later steps read.

Only what ran for real on values a person could have typed is judged. A step
that fails on a value a stood-in step made up says nothing about the Workflow,
so it is reported apart and never as a failure.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.ai.workflow_failure import settle_workflow_failure
from packages.core.ai.workflow_runner import (
    _DEFINITION_GAP_CODES,
    _DOCUMENT_ID_PATTERN,
    _QUOTED_TEXT_RE,
    _REFERENCE_RE,
    WorkflowRunner,
    _agent_output_contract,
    _config_strings,
    is_document_id_field,
)
from packages.core.governance.service import REHEARSAL_RUN_KEY
from packages.core.models.base import generate_ulid
from packages.core.services.workflow_contracts import workflow_step_label

logger = logging.getLogger(__name__)

# Steps that only read and write the run's own values and Manor's own records.
RUN_FOR_REAL = frozenset({
    "trigger", "webhook", "condition", "switch", "merge", "transform", "filter", "aggregate", "datetime", "split",
    "limit", "sort", "dedupe", "respond", "stop", "end", "note", "unsupported",
    "workflow_project", "workflow_effect_deadline", "publication_receipt",
})
# Steps that call a model, a tool, a person or another service, start other runs, or grant an outside action.
STOOD_IN = frozenset({
    "agent", "llm", "classifier", "tool", "connector", "rag", "http", "media", "image", "video", "audio", "code",
    "extract", "extractfromfile", "notify", "wait", "parallel", "loop", "stage", "subworkflow",
    "foreach_subworkflow", "workflow_action_grant", "browser_effect",
})

# Steps a model (or code it wrote) carries out. A trial runs these for real; a dry rehearsal stands in for them.
MODEL_STEPS = frozenset({"agent", "llm", "classifier", "extract", "extractfromfile", "rag", "code"})
# What a trial still stands in for: a person, another service, another run, anything that leaves Manor or costs
# beyond tokens.
TRIAL_STOOD_IN = STOOD_IN - MODEL_STEPS

PASSED = "passed"
FAILED = "failed"
NOT_JUDGED = "not_judged"
NOT_RUN = "not_run"

# All the Workflows of one Workspace, together: the rehearsal sits inside the transaction that creates it.
REHEARSAL_BUDGET_SECONDS = 20.0
# A trial calls models: this long for one Workflow (those with model steps run side by side).
TRIAL_FLOW_SECONDS = 480.0
# A model step that could not give later steps what they read, after being asked again.
_OWED_VALUE_CODES = _DEFINITION_GAP_CODES | {"output_schema_validation_failed"}
# Form controls whose value a person types or picks from fixed choices.
_TYPED_CONTROLS = frozenset({"textarea", "segmented", "select", "rating", "range"})
_NAME = re.compile(r"[A-Za-z_]\w*")
_EXPRESSION_KEYS = ("expression", "condition", "fail_when")


# Every run started here says so in its server-owned context. The execution gate reads it: such a run
# does not carry out what leaves Manor, cannot be undone or asks someone (``rehearsal_performs``).
_REHEARSAL_RUN = {REHEARSAL_RUN_KEY: True}


class RehearsalAbandoned(RuntimeError):
    """The rehearsal itself broke or ran out of time; the caller's transaction can no longer be trusted."""


@dataclass(frozen=True)
class FlowRehearsal:
    """How one Workflow's rehearsal went."""

    workflow_id: str
    name: str
    outcome: str
    step: str = ""
    reason: str = ""
    stood_in: tuple[str, ...] = ()
    # A trial ran its model steps for real.
    trial: bool = False

    def finding(self) -> str:
        """What its designer is told when it failed."""
        if not self.trial:
            return (f"Workflow {self.name!r} fails at its step {self.step!r} every time it runs: {self.reason} "
                    "It was run with sample form values and no model, tool or person took part in this step, "
                    "so the fault is in how the step is set up.")
        where = f" at its step {self.step!r}" if self.step else ""
        return (f"Workflow {self.name!r} failed{where} when it was tried with its real Agents on realistic "
                f"sample values: {self.reason} Nothing outside Manor and no person took part, so the fault is in "
                "what the Workflow asks of its steps or keeps from them.")


# ── Made-up values ──────────────────────────────────────────────────────────
# "Today" is the day of the person the Workflows run as: a report looks for today's record by their
# calendar, and a record dated by the server's reads as yesterday's or tomorrow's for half the world.
_today: ContextVar[date | None] = ContextVar("workflow_rehearsal_today", default=None)


def _sample_day() -> date:
    return _today.get() or datetime.now(timezone.utc).date()


async def _persons_today(db: Any, user_id: str) -> date:
    from packages.core.models.user import User
    from packages.core.services.timezone_utils import user_now

    return user_now(await db.scalar(select(User.timezone).where(User.id == user_id))).date()


def _kind(spec: dict[str, Any]) -> Any:
    kind = spec.get("type")
    return next((item for item in kind if item != "null"), None) if isinstance(kind, list) else kind


def made_up_value(schema: Any, name: str = "value") -> Any:
    """A value of the shape ``schema`` asks for: its first choice, 1, true, today, a few plain words."""
    spec = schema if isinstance(schema, dict) else {}
    choices = [value for value in spec.get("enum") or [] if isinstance(value, (str, int, float, bool))]
    if choices:
        return choices[0]
    if "const" in spec:
        return spec["const"]
    kind = _kind(spec)
    if kind == "object" or (kind is None and isinstance(spec.get("properties"), dict)):
        properties = spec.get("properties") if isinstance(spec.get("properties"), dict) else {}
        return {str(key): made_up_value(child, str(key)) for key, child in properties.items()}
    if kind == "array":
        return [made_up_value(spec.get("items"), name)]
    if kind in {"number", "integer"}:
        return 1
    if kind == "boolean":
        return True
    if spec.get("pattern") == _DOCUMENT_ID_PATTERN or is_document_id_field(name):
        return generate_ulid()
    if spec.get("format") == "date":
        return _sample_day().isoformat()
    if spec.get("format") == "date-time":
        return f"{_sample_day().isoformat()}T09:00:00+00:00"
    return f"Sample {name.replace('_', ' ')}".strip()


def _typed(schema: Any) -> bool:
    """Whether a sample stands in faithfully for what a person gives this input: typed words, a number, a choice."""
    spec = schema if isinstance(schema, dict) else {}
    ui = spec.get("x-ui") if isinstance(spec.get("x-ui"), dict) else {}
    if ui.get("control") and ui["control"] not in _TYPED_CONTROLS:
        return False
    if spec.get("enum"):
        return True
    kind = _kind(spec)
    if kind in {"number", "integer", "boolean"}:
        return True
    return kind in {None, "string"} and not spec.get("pattern") and spec.get("format") in {None, "date", "date-time"}


@dataclass(frozen=True)
class SampleInputs:
    values: dict[str, Any]
    # Inputs a sample cannot stand in for (a file, a record of another system): what reads them is not judged.
    made_up: frozenset[str]
    # The record type a required picker needs and nothing has made yet.
    needs_record: str = ""


def _input_schema(item: dict[str, Any]) -> dict[str, Any]:
    if isinstance(item.get("schema"), dict):
        return item["schema"]
    return {"type": {"json": "object"}.get(str(item.get("type")), item.get("type"))}


def typed_form_fields(workflow: Any) -> list[dict[str, Any]]:
    """The fields of ``workflow``'s form a person types or picks, which a sample value stands in for."""
    from packages.core.services.workflow_project_select import project_select
    from packages.core.services.workspace_workflow_router import workflow_run_inputs

    fields = []
    for item in workflow_run_inputs(workflow):
        schema, default = _input_schema(item), item.get("default")
        if (item.get("hidden") or project_select(schema) is not None or not _typed(schema)
                or (default is not None and not (isinstance(default, str) and not default.strip()))):
            continue
        fields.append({**item, "schema": schema})
    return fields


def sample_run_inputs(workflow: Any, records: dict[str, list[tuple[str, str]]],
                      given: dict[str, Any] | None = None) -> SampleInputs:
    """What a person could give ``workflow``'s form, picking among ``records`` (type -> [(id, stage)]).

    ``given`` holds better values for typed fields (see ``realistic_form_values``).
    """
    from packages.core.services.workflow_project_select import project_select
    from packages.core.services.workspace_workflow_router import workflow_run_inputs

    values: dict[str, Any] = {}
    made_up: set[str] = set()
    for item in workflow_run_inputs(workflow):
        key, schema = str(item["key"]), _input_schema(item)
        picker = project_select(schema)
        if picker is not None:
            held = [record_id for record_id, stage in records.get(picker.project_type, [])
                    if not picker.stages or stage in picker.stages]
            if held:
                values[key] = held[:1] if picker.multiple else held[0]
            elif item.get("required"):
                return SampleInputs({}, frozenset(), needs_record=picker.project_type)
            continue
        default = item.get("default")
        if default is not None and not (isinstance(default, str) and not default.strip()):
            continue  # The run fills it.
        if item.get("hidden"):
            continue  # The server or chat fills it, never a person.
        if _typed(schema):
            values[key] = (given or {}).get(key, made_up_value(schema, key))
        elif item.get("required"):
            values[key] = made_up_value(schema, key)
            made_up.add(key)
    return SampleInputs(values, frozenset(made_up))


def stand_in_result(step: dict[str, Any], reads: dict[str, list[str]] | None = None,
                    types: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """The result of a step that did not run: completed, with the fields later steps read from it."""
    config = step.get("config") if isinstance(step.get("config"), dict) else {}
    name = workflow_step_label(step) or "step"
    if step.get("type") == "wait":
        wait_type = str(config.get("wait_type") or "approval")
        result: dict[str, Any] = {
            "status": "completed", "wait_type": wait_type, "rehearsal": "stood_in",
            "output_var": str(config.get("response_variable") or f"{step.get('id')}_response"),
        }
        if wait_type == "input":
            answer = made_up_value(config.get("input_schema"), name)
            return {**result, "output": answer if isinstance(answer, dict) else {}}
        if wait_type == "approval":
            return {**result, "output": {"choice": "approve"}, "decision": "approve", "approved": True}
        return {**result, "output": {}}
    schema = config.get("output_schema") if isinstance(config.get("output_schema"), dict) else (
        _agent_output_contract(step, reads, types))
    return {
        "status": "completed", "rehearsal": "stood_in",
        "output": made_up_value(schema, name) if schema else f"Sample result of {name}",
        "output_var": str(config.get("output_var") or "") or None,
    }


# ── What ran for real ───────────────────────────────────────────────────────

def _names_read(step: dict[str, Any]) -> set[str]:
    """The run values ``step``'s config reads: the first name of each ``{{reference}}`` and expression term."""
    config = step.get("config") if isinstance(step.get("config"), dict) else {}
    names: set[str] = set()
    for text in _config_strings(config):
        for match in _REFERENCE_RE.finditer(text):
            first = _NAME.match(match.group(1).strip())
            if first:
                names.add(first.group(0))
    expressions = [config.get(key) for key in _EXPRESSION_KEYS]
    expressions.extend(case.get("expression") for case in config.get("cases") or [] if isinstance(case, dict))
    for expression in expressions:
        if isinstance(expression, str):
            names.update(_NAME.findall(_QUOTED_TEXT_RE.sub('""', expression)))
    return names


def _names_written(step: dict[str, Any]) -> set[str]:
    config = step.get("config") if isinstance(step.get("config"), dict) else {}
    step_id = str(step.get("id") or "")
    names = {step_id, str(config.get("output_var") or ""), str(config.get("response_variable") or "")}
    if step.get("type") == "wait":
        names.add(f"{step_id}_response")
    names.update(str(item.get("key") or item.get("name") or "") for item in config.get("outputs") or []
                 if isinstance(item, dict))
    return names - {""}


def made_up_names(steps: list[dict[str, Any]], made_up_inputs: frozenset[str] = frozenset(),
                  stood_in: frozenset[str] = STOOD_IN) -> set[str]:
    """Every run value that holds, or was worked out from, something the rehearsal made up."""
    steps = [step for step in steps if isinstance(step, dict)]
    names = set(made_up_inputs)
    for step in steps:
        kind = str(step.get("type") or "tool")
        if kind in stood_in or (made_up_inputs and kind in {"trigger", "webhook"}):
            names |= _names_written(step)
    if made_up_inputs:
        names.add("trigger")
    changed = True
    while changed:
        changed = False
        for step in steps:
            written = _names_written(step)
            if not written <= names and _names_read(step) & names:
                names |= written
                changed = True
    return names


def judge(steps: list[dict[str, Any]], run: Any, made_up_inputs: frozenset[str] = frozenset(),
          stood_in: frozenset[str] = STOOD_IN) -> tuple[str, str, str]:
    """``(outcome, step name, reason)`` for a rehearsed ``run`` of ``steps``.

    A step that ran for real on nothing made up fails the Workflow. A model
    step does so only when it could not give later steps what they read: any
    other way it fails (a refused outside action, a provider, time) says
    nothing about how the Workflow is set up.
    """
    if run.status == "completed":
        return PASSED, "", ""
    by_id = {str(step.get("id") or ""): step for step in steps if isinstance(step, dict)}
    step = by_id.get(str(run.current_step_id or ""))
    result = (run.step_results or {}).get(str(run.current_step_id or "")) if step is not None else None
    name = str((step or {}).get("name") or run.current_step_id or "")
    if run.status != "failed" or not isinstance(result, dict) or result.get("status") != "failed":
        return NOT_JUDGED, name, str(run.error or f"it stopped as {run.status}")
    reason = str(result.get("error_details") or result.get("error") or run.error or "it failed").strip()
    kind = str(step.get("type") or "tool")
    if kind in stood_in or (kind in MODEL_STEPS and result.get("code") not in _OWED_VALUE_CODES):
        return NOT_JUDGED, name, reason
    if _names_read(step) & made_up_names(list(by_id.values()), made_up_inputs, stood_in):
        return NOT_JUDGED, name, reason
    return FAILED, name, reason if reason.endswith((".", "!", "?")) else f"{reason}."


class _RehearsalRunner(WorkflowRunner):
    """The runner, with every step that would leave Manor (and, in a dry rehearsal, spend anything) stood in for."""

    def __init__(self, session_factory: Any = None, *, stood_in: frozenset[str] = STOOD_IN) -> None:
        super().__init__(session_factory=session_factory)
        self.stood_in: list[str] = []
        self._stood_in_types = stood_in

    async def _execute_step(self, step: dict, run: Any, db: Any, *, execution_node_id: str | None = None) -> dict:
        if str(step.get("type") or "tool") not in self._stood_in_types:
            return await super()._execute_step(step, run, db, execution_node_id=execution_node_id)
        self.stood_in.append(workflow_step_label(step))
        return stand_in_result(step, self._output_field_reads_for(run, step), self._output_field_types_for(run, step))

    async def _settle_failure(self, step: dict, result: dict, run: Any, db: Any) -> dict:
        # No connection to wait for and no operator to tell: the run is not kept.
        if not isinstance(result, dict) or result.get("status") != "failed":
            return result
        return settle_workflow_failure(step, result, step_results=run.step_results, locale=None)

    @staticmethod
    def _defer_transient_failure(step: dict, result: dict, run: Any) -> dict:
        return result

    async def _finalize_run_effects(self, run: Any, db: Any) -> None:
        return None


# ── A Workspace's Workflows ─────────────────────────────────────────────────

def _order(workflow: Any) -> int:
    """Workflows that make records first, those that delete them last: later ones read what earlier ones kept."""
    operations = {str(step["config"].get("operation") or "") for step in workflow.steps or []
                  if isinstance(step, dict) and step.get("type") == "workflow_project"
                  and isinstance(step.get("config"), dict)}
    return 0 if "create" in operations else 2 if "delete" in operations else 1


async def _workspace_flows(db: Any, *, workspace_id: str, entity_id: str) -> list[tuple[Any, Any]]:
    """Each Workflow this Workspace runs, with the binding a person starts it from (None for one only others run)."""
    from packages.core.models.workflow import WorkflowBinding, WorkflowDefinition

    bindings = (await db.execute(select(WorkflowBinding).where(
        WorkflowBinding.entity_id == entity_id, WorkflowBinding.workspace_id == workspace_id,
        WorkflowBinding.status == "active").order_by(WorkflowBinding.id))).scalars().all()
    by_workflow: dict[str, Any] = {}
    for binding in bindings:
        by_workflow.setdefault(binding.workflow_id, binding)
    owned = set((await db.execute(select(WorkflowDefinition.id).where(
        WorkflowDefinition.entity_id == entity_id, WorkflowDefinition.workspace_id == workspace_id))).scalars())
    ids = sorted(owned | set(by_workflow))
    if not ids:
        return []
    workflows = (await db.execute(select(WorkflowDefinition).where(
        WorkflowDefinition.entity_id == entity_id, WorkflowDefinition.id.in_(ids),
        WorkflowDefinition.status == "active", WorkflowDefinition.is_active.is_(True),
    ).order_by(WorkflowDefinition.id))).scalars().all()
    return sorted(((workflow, by_workflow.get(workflow.id)) for workflow in workflows), key=lambda row: _order(row[0]))


async def _records(db: Any, *, workspace_id: str, entity_id: str) -> dict[str, list[tuple[str, str]]]:
    from packages.core.models.workflow import WorkflowProject

    held: dict[str, list[tuple[str, str]]] = {}
    for project_type, project_id, stage in (await db.execute(select(
        WorkflowProject.project_type, WorkflowProject.id, WorkflowProject.current_stage,
    ).where(WorkflowProject.entity_id == entity_id, WorkflowProject.workspace_id == workspace_id,
            ).order_by(WorkflowProject.id))).all():
        held.setdefault(str(project_type), []).append((str(project_id), str(stage or "")))
    return held


async def _rehearse(db: Any, factory: Any, workflow: Any, binding: Any, inputs: SampleInputs, *, user_id: str,
                    workspace_id: str, seconds: float) -> FlowRehearsal:
    from packages.core.services.workflow_service import start_workflow, start_workflow_from_binding

    # A person knows it by the name it is started under.
    flow = {"workflow_id": str(workflow.id), "name": str(getattr(binding, "name", None) or workflow.name or "")}
    try:
        # In its own savepoint: a start that is refused leaves the transaction as it was.
        async with db.begin_nested():
            if binding is not None:
                run = await start_workflow_from_binding(
                    db, binding, trigger_data=dict(inputs.values), trigger_source="manual", started_by=user_id,
                    user_requested=True, trusted_runtime_context=_REHEARSAL_RUN)
            else:
                run = await start_workflow(
                    db, workflow.entity_id, workflow.id, trigger_data=dict(inputs.values), started_by=user_id,
                    workspace_id=workspace_id, trusted_runtime_context=_REHEARSAL_RUN)
    except Exception as exc:  # noqa: BLE001 - refused before it began: who may start it or what its form takes
        return FlowRehearsal(**flow, outcome=NOT_RUN, reason=str(exc)[:400])
    await db.flush()
    runner = _RehearsalRunner(factory)
    try:
        async with asyncio.timeout(seconds):
            await runner._run_claimed(run.id)
    except Exception as exc:  # noqa: BLE001 - the shared transaction may be mid-statement: nothing after this is safe
        raise RehearsalAbandoned(f"rehearsing Workflow {workflow.id} ({workflow.name}) stopped: {exc!r}") from exc
    await db.refresh(run)
    outcome, step, reason = judge(list(workflow.steps or []), run, inputs.made_up)
    return FlowRehearsal(**flow, outcome=outcome, step=step, reason=reason[:400],
                         stood_in=tuple(dict.fromkeys(runner.stood_in)))


async def rehearse_workspace_workflows(db: AsyncSession, *, workspace_id: str, entity_id: str, user_id: str,
                                       budget_seconds: float = REHEARSAL_BUDGET_SECONDS) -> list[FlowRehearsal]:
    """Rehearse every Workflow of a Workspace as ``user_id``, inside ``db``'s transaction, and keep nothing.

    The Workflows run one after another, so a report reads the record a form
    kept just before it. Each gets sample form values; one that needs a record
    nothing has made is not run. Raises ``RehearsalAbandoned`` when the
    rehearsal itself broke or ran out of time: the caller must then roll its
    whole transaction back.
    """
    flows = await _workspace_flows(db, workspace_id=workspace_id, entity_id=entity_id)
    if not flows:
        return []
    connection = await db.connection()
    factory = async_sessionmaker(bind=connection, class_=AsyncSession, expire_on_commit=False,
                                 join_transaction_mode="create_savepoint")
    deadline = time.monotonic() + budget_seconds
    results: list[FlowRehearsal] = []
    dated = _today.set(await _persons_today(db, user_id))
    savepoint = await db.begin_nested()
    try:
        waiting = list(flows)
        progressed = True
        while waiting and progressed:
            progressed = False
            for row in list(waiting):
                workflow, binding = row
                records = await _records(db, workspace_id=workspace_id, entity_id=entity_id)
                inputs = sample_run_inputs(workflow, records)
                if inputs.needs_record:
                    continue
                waiting.remove(row)
                progressed = True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RehearsalAbandoned(f"the Workflows of Workspace {workspace_id} took over {budget_seconds:.0f}s")
                results.append(await _rehearse(db, factory, workflow, binding, inputs, user_id=user_id,
                                               workspace_id=workspace_id, seconds=remaining))
        for workflow, binding in waiting:
            records = await _records(db, workspace_id=workspace_id, entity_id=entity_id)
            results.append(FlowRehearsal(
                workflow_id=str(workflow.id), name=str(getattr(binding, "name", None) or workflow.name or ""),
                outcome=NOT_RUN,
                reason=f"it needs a {sample_run_inputs(workflow, records).needs_record} record and none was made"))
    except RehearsalAbandoned:
        # The connection may be mid-statement; the caller rolls the whole transaction back.
        raise
    except BaseException:
        if savepoint.is_active:
            await savepoint.rollback()
        raise
    finally:
        _today.reset(dated)
    await savepoint.rollback()
    return results


# ── A trial: the same Workflows with their real Agents ──────────────────────
# A dry rehearsal cannot see what a model returns. A trial runs every model
# step for real, in a Workspace made only for it (its rows are committed, so
# the Agents' own sessions can read them), on values a person could have
# given. It still stands in for people, other services and other runs. What an
# Agent itself tries outside Manor is not carried out, because each run is
# marked a rehearsal (``_REHEARSAL_RUN``): no approval rule is added anywhere.

def has_model_step(steps: Any) -> bool:
    return any(isinstance(step, dict) and str(step.get("type") or "tool") in MODEL_STEPS for step in steps or [])


def _fits(value: Any, schema: dict[str, Any]) -> bool:
    choices = schema.get("enum")
    if choices:
        return value in choices
    kind = _kind(schema)
    if kind in {"number", "integer"}:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "boolean":
        return isinstance(value, bool)
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 4000


async def realistic_form_values(flows: list[tuple[Any, Any]], *, about: str, entity_id: str, workspace_id: str,
                                user_id: str) -> dict[str, dict[str, Any]]:
    """Values the people of this business could give each Workflow's form on an ordinary day, by Workflow id.

    One model call. A value that does not fit its field is left out, so the
    field keeps its plain sample; dates are always today's. Returns nothing
    when the call fails: the trial then runs on plain samples.
    """
    import json

    from packages.core.ai.runtime import RUNTIME_WORKSPACE_ARCHITECT_SOURCE
    from packages.core.ai.runtime.completions import runtime_execute_text_completion

    fields = {str(workflow.id): typed_form_fields(workflow) for workflow, _binding in flows}
    forms = {workflow_id: {
        "form": next(str(getattr(binding, "name", None) or workflow.name or "") for workflow, binding in flows
                     if str(workflow.id) == workflow_id),
        "fields": [{"key": row["key"], "label": row.get("label"), "type": _kind(row["schema"]) or "string",
                    **({"choices": row["schema"]["enum"]} if row["schema"].get("enum") else {}),
                    **({"about": row["description"]} if row.get("description") else {})}
                   for row in rows if row["schema"].get("format") not in {"date", "date-time"}],
    } for workflow_id, rows in fields.items() if rows}
    forms = {workflow_id: form for workflow_id, form in forms.items() if form["fields"]}
    if not forms:
        return {}
    try:
        completion = await runtime_execute_text_completion(
            [
                {"role": "system", "content": (
                    "You fill in the forms of a business's workspace the way its own people would on an ordinary "
                    "working day, so the workspace can be tried before they use it. Give every field one realistic "
                    "value of its type, in the language of its label. A field that holds the day's or week's "
                    "figures, records or notes gets a few concrete lines with real-looking names and numbers, "
                    "as a person would paste them. Whatever is dated is dated today. Never write a placeholder "
                    "such as 'sample' or 'test'. Return only a JSON object: {form id: {field key: value}}."
                )},
                {"role": "user", "content": json.dumps(
                    {"business": about, "today": _sample_day().isoformat(), "forms": forms}, ensure_ascii=False)},
            ],
            entity_id=entity_id, workspace_id=workspace_id, user_id=user_id,
            source=RUNTIME_WORKSPACE_ARCHITECT_SOURCE, temperature=0.4,
            response_format={"type": "json_object"}, max_tokens=4000,
        )
        text = (completion.content or "").strip()
        given = json.loads(text[text.find("{"):text.rfind("}") + 1])
    except Exception:  # noqa: BLE001 - the trial still runs, on plain samples
        logger.warning("No realistic form values for the trial of Workspace %s", workspace_id, exc_info=True)
        return {}
    values: dict[str, dict[str, Any]] = {}
    for workflow_id, rows in fields.items():
        answers = given.get(workflow_id) if isinstance(given, dict) and isinstance(given.get(workflow_id), dict) else {}
        kept = {row["key"]: answers[row["key"]] for row in rows
                if row["key"] in answers and _fits(answers[row["key"]], row["schema"])
                and row["schema"].get("format") not in {"date", "date-time"}}
        if kept:
            values[workflow_id] = kept
    return values


def _records_made(steps: Any) -> set[str]:
    return {str(step["config"].get("project_type") or "") for step in steps or []
            if isinstance(step, dict) and step.get("type") == "workflow_project"
            and isinstance(step.get("config"), dict) and step["config"].get("operation") == "create"} - {""}


def _records_read(steps: Any) -> set[str]:
    return {str(step["config"].get("project_type") or "") for step in steps or []
            if isinstance(step, dict) and step.get("type") == "workflow_project"
            and isinstance(step.get("config"), dict) and step["config"].get("operation") in {"list", "get"}} - {""}


def _stat_steps(steps: Any) -> dict[str, str]:
    """Stat key -> the name of the step that assesses it."""
    found: dict[str, str] = {}
    for step in steps or []:
        config = step.get("config") if isinstance(step, dict) and isinstance(step.get("config"), dict) else {}
        for key in config.get("stat_assessment_keys") or []:
            found.setdefault(str(key), workflow_step_label(step))
    return found


async def _unmeasured(workspace_id: str, entity_id: str, keys: list[str]) -> dict[str, tuple[str, str]]:
    """Of the Stats ``keys``, those with no number: key -> (name, why)."""
    from packages.core import database
    from packages.core.models.workspace_stat import WorkspaceStat

    async with database.async_session() as db:
        stats = (await db.execute(select(WorkspaceStat).where(
            WorkspaceStat.entity_id == entity_id, WorkspaceStat.workspace_id == workspace_id,
            WorkspaceStat.key.in_(keys), WorkspaceStat.current_value.is_(None)))).scalars().all()
        missing = {}
        for stat in stats:
            evidence = (stat.last_assessment or {}).get("evidence") if isinstance(stat.last_assessment, dict) else {}
            gaps = evidence.get("gaps") if isinstance(evidence, dict) else None
            missing[str(stat.key)] = (str(stat.name or stat.key), "; ".join(str(gap) for gap in gaps or [])[:300]
                                      or "no value was recorded")
        return missing


async def _trial(workflow_id: str, binding_id: str | None, given: dict[str, Any] | None, *, workspace_id: str,
                 entity_id: str, user_id: str, seconds: float) -> tuple[FlowRehearsal, str]:
    """Try one Workflow; also the record type it could not start without ('' when it started)."""
    from packages.core import database
    from packages.core.models.workflow import WorkflowBinding, WorkflowDefinition, WorkflowRun
    from packages.core.services.workflow_service import start_workflow, start_workflow_from_binding

    async with database.async_session() as db:
        workflow = await db.get(WorkflowDefinition, workflow_id)
        binding = await db.get(WorkflowBinding, binding_id) if binding_id else None
        steps = list(workflow.steps or [])
        flow = {"workflow_id": workflow_id, "name": str(getattr(binding, "name", None) or workflow.name or ""),
                "trial": True}
        inputs = sample_run_inputs(workflow, await _records(db, workspace_id=workspace_id, entity_id=entity_id), given)
        if inputs.needs_record:
            return FlowRehearsal(**flow, outcome=NOT_RUN,
                                 reason=f"it needs a {inputs.needs_record} record and none was made"), inputs.needs_record
        try:
            if binding is not None:
                run = await start_workflow_from_binding(
                    db, binding, trigger_data=dict(inputs.values), trigger_source="manual", started_by=user_id,
                    user_requested=True, trusted_runtime_context=_REHEARSAL_RUN)
            else:
                run = await start_workflow(
                    db, entity_id, workflow_id, trigger_data=dict(inputs.values), started_by=user_id,
                    workspace_id=workspace_id, trusted_runtime_context=_REHEARSAL_RUN)
            run_id = str(run.id)
            await db.commit()
        except Exception as exc:  # noqa: BLE001 - refused before it began
            await db.rollback()
            return FlowRehearsal(**flow, outcome=NOT_RUN, reason=str(exc)[:400]), ""
    runner = _RehearsalRunner(stood_in=TRIAL_STOOD_IN)
    stopped = ""
    try:
        async with asyncio.timeout(seconds):
            await runner.run(run_id)
    except TimeoutError:
        stopped = f"it did not finish within {seconds:.0f}s"
    except Exception as exc:  # noqa: BLE001 - the runner broke, which says nothing about the Workflow
        stopped = f"the run stopped: {exc!r}"[:400]
    stood_in = tuple(dict.fromkeys(runner.stood_in))
    if stopped:
        return FlowRehearsal(**flow, outcome=NOT_JUDGED, reason=stopped, stood_in=stood_in), ""
    async with database.async_session() as db:
        run = await db.get(WorkflowRun, run_id)
        outcome, step, reason = judge(steps, run, inputs.made_up, TRIAL_STOOD_IN)
    return FlowRehearsal(**flow, outcome=outcome, step=step, reason=reason[:400], stood_in=stood_in), ""


async def trial_workspace_workflows(*, workspace_id: str, entity_id: str, user_id: str, about: str = "",
                                    flow_seconds: float = TRIAL_FLOW_SECONDS) -> list[FlowRehearsal]:
    """Try every Workflow of a Workspace made for the trial, as ``user_id``, with its real Agents.

    The forms that keep a record are filled first, one after another, with
    values the business's people could give; the Workflows with model steps
    then run side by side and read what those forms kept; the forms that
    change or remove a record run last. A Workflow fails when a step of its own
    fails on real values, when a model step cannot give later steps what they
    read, or when a Stat it assesses gets no number from a record a form kept.
    What the trial leaves behind goes with its Workspace.
    """
    from packages.core import database
    from packages.core.ai.runtime.billing import runtime_usage_subsource_scope

    async with database.async_session() as db:
        flows = await _workspace_flows(db, workspace_id=workspace_id, entity_id=entity_id)
        today = await _persons_today(db, user_id)
    if not flows:
        return []
    where = {"workspace_id": workspace_id, "entity_id": entity_id, "user_id": user_id}
    # Set before the Workflows run side by side: each of their tasks starts from this context.
    _today.set(today)
    with runtime_usage_subsource_scope("rehearsal"):
        given = await realistic_form_values(flows, about=about, **where)
        results: dict[str, FlowRehearsal] = {}
        fed: set[str] = set()

        async def in_turn(rows: list[tuple[Any, Any]]) -> None:
            waiting, progressed = list(rows), True
            while waiting and progressed:
                progressed = False
                for row in list(waiting):
                    workflow, binding = row
                    result, needs = await _trial(str(workflow.id), getattr(binding, "id", None),
                                                 given.get(str(workflow.id)), seconds=flow_seconds, **where)
                    results[str(workflow.id)] = result
                    if needs:
                        continue
                    waiting.remove(row)
                    progressed = True
                    if result.outcome == PASSED and str(workflow.id) in given:
                        fed.update(_records_made(workflow.steps))

        plain = [row for row in flows if not has_model_step(row[0].steps)]
        # Local trial 2026-11-23: the forms that change a record and take it off ran before the report,
        # which then found one retired record of made-up words and no number. The Agents read what a form
        # kept as it was kept; whatever changes or removes a record runs after them.
        await in_turn([row for row in plain if _records_made(row[0].steps)])
        modelled = [row for row in flows if has_model_step(row[0].steps)]
        for _round in range(2):
            if not modelled:
                break
            tried = await asyncio.gather(*(
                _trial(str(workflow.id), getattr(binding, "id", None), given.get(str(workflow.id)),
                       seconds=flow_seconds, **where) for workflow, binding in modelled))
            again = []
            for row, (result, needs) in zip(modelled, tried):
                results[str(row[0].id)] = result
                if needs:
                    again.append(row)
            # A Workflow that waited for a record another one just made gets one more go.
            modelled = again
        await in_turn([row for row in plain if not _records_made(row[0].steps)])
        for workflow, _binding in flows:
            result, stats = results.get(str(workflow.id)), _stat_steps(workflow.steps)
            if result is None or result.outcome != PASSED or not stats or not _records_read(workflow.steps) & fed:
                continue
            missing = await _unmeasured(workspace_id, entity_id, sorted(stats))
            if missing:
                key, (name, why) = next(iter(sorted(missing.items())))
                results[str(workflow.id)] = FlowRehearsal(
                    workflow_id=result.workflow_id, name=result.name, outcome=FAILED, step=stats[key],
                    stood_in=result.stood_in, trial=True,
                    reason=(f"it ran to the end, but its Stat {name!r} got no number from a realistic record a "
                            f"form kept ({why}). Keep the figure where the step can read it as a number, or "
                            "measure something the record holds."))
    return [results[str(workflow.id)] for workflow, _binding in flows if str(workflow.id) in results]
