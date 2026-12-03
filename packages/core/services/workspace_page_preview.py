"""The page a plan gives its person, read before anything of it exists.

A draft's page is read the way a Workspace's is: the same view, sections,
contexts and data the App page loads, so the web draws it with its own
renderer. Nothing of it is kept. Inside one transaction that is always rolled
back the draft's Workflows and Stats are made under a Workspace nobody can
see, sample records stand in for the person's (``sample_projects``), the page
is read as its creator, and everything is undone.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from packages.core.models.base import generate_ulid

logger = logging.getLogger(__name__)

# The page's own reads, each as the App page asks for it first: no filter, no cursor.
_CONTEXT_LIMIT = 20
_DATA_LIMIT = 20
# The records of a view that open with their data: every sample a slot holds, a few slots over.
_CONTEXTS_OPENED = 8


class PagePreviewUnavailable(RuntimeError):
    """The draft has no page to show yet."""


def _data_key(component: str, kind: str, context: str) -> str:
    return f"{component}|{kind}|{context}"


def _marked_samples(section: dict[str, Any]) -> dict[str, Any]:
    """A section's Stats as samples: each figure says it is one, not when it was measured."""
    if section.get("block") != "metrics":
        return section
    return {**section, "items": [{**item, "sample": True, "updated_at": None} if item.get("kind") == "stat" else item
                                 for item in section.get("items") or []]}


async def _finished_results(db: Any, workspace: Any, *, user: Any, runtime: dict[str, Any],
                            results: dict[str, dict[str, str]], at: Any) -> None:
    """One finished run of each Flow whose results the page lists, carrying the result written for it."""
    from sqlalchemy import select

    from packages.core.execution_scope import run_mode_columns
    from packages.core.models.workflow import WorkflowBinding, WorkflowRun
    from packages.core.services.workflow_run_trace import HISTORY_SUMMARY_SCHEMA_VERSION
    from packages.core.services.workspace_app_view import app_view_sections

    shelves = {section["id"]: str(section.get("source") or "").removeprefix("workflow:")
               for section in app_view_sections(runtime)
               if section.get("block") == "outputs" and str(section.get("source") or "").startswith("workflow:")
               and section["id"] in results}
    if not shelves:
        return
    bindings = {binding.id: binding for binding in (await db.execute(select(WorkflowBinding).where(
        WorkflowBinding.entity_id == workspace.entity_id, WorkflowBinding.id.in_(set(shelves.values()))))).scalars()}
    for section_id, binding_id in shelves.items():
        binding = bindings.get(binding_id)
        if binding is None:
            continue
        result = results[section_id]
        db.add(WorkflowRun(
            entity_id=workspace.entity_id, workspace_id=workspace.id, workflow_id=binding.workflow_id,
            binding_id=binding.id, trigger_source="schedule", status="completed", started_at=at, completed_at=at,
            started_by=user.id,
            # A sample shown in a preview that is always rolled back: a plain live row.
            **run_mode_columns(),
            trigger_data={"_workflow_name": binding.name or "", "_workflow_history_summary": {
                "schema_version": HISTORY_SUMMARY_SCHEMA_VERSION, "result_title": result["title"],
                "result_summary": result.get("summary") or None, "deliverables": []}},
        ))
    await db.flush()


async def _read_shown(db: Any, shown: Any, *, user: Any, runtime: dict[str, Any], locale: str | None, label: str,
                      samples_shown: bool) -> dict[str, Any]:
    """The view, sections, contexts and data the App page reads for ``shown``, each as it asks first.

    ``samples_shown``: the page's Stats hold samples, and each figure says so.
    """
    from packages.core.services.workspace_app_data import component_contexts, component_data
    from packages.core.services.workspace_app_sections import load_workspace_app_section
    from packages.core.services.workspace_app_view import (
        app_view_sections,
        load_workspace_app_view,
        normalize_app_view_config,
    )

    view = await load_workspace_app_view(db, shown, user=user, include_catalog=False, locale=locale)
    config = normalize_app_view_config(runtime)
    sections: dict[str, Any] = {}
    for section in app_view_sections(config):
        if section.get("block") == "actions":
            continue
        try:
            read = await load_workspace_app_section(db, shown, user=user, section_id=section["id"], locale=locale)
            sections[section["id"]] = _marked_samples(read) if samples_shown else read
        except Exception as exc:  # noqa: BLE001 - one section that cannot be read shows as such
            logger.info("%s page preview: section %s not read: %s", label, section["id"], exc)
    contexts: dict[str, Any] = {}
    data: dict[str, Any] = {}
    for component in config.get("components") or []:
        key = component["key"]
        try:
            listed = await component_contexts(db, shown, user=user, component_key=key, limit=_CONTEXT_LIMIT,
                                              locale=locale)
        except Exception as exc:  # noqa: BLE001
            logger.info("%s page preview: contexts of %s not read: %s", label, key, exc)
            continue
        contexts[key] = listed
        # Each record a view lets the person pick opens as it will: its data is read too.
        for item in (listed.get("items") or [])[:_CONTEXTS_OPENED]:
            kind, context_id = str(item.get("kind") or ""), str(item.get("id") or "")
            try:
                data[_data_key(key, kind, context_id)] = await component_data(
                    db, shown, user=user, component_key=key, context_kind=kind, context_id=context_id,
                    limit=_DATA_LIMIT, locale=locale)
            except Exception as exc:  # noqa: BLE001
                logger.info("%s page preview: data of %s not read: %s", label, key, exc)
    # The ids in what was read may name rows that are about to be undone; the web only draws them.
    return {"view": view, "sections": sections, "contexts": contexts, "data": data}


async def read_candidate_page(db: Any, workspace: Any, config: dict[str, Any], *, user: Any,
                              samples: list[dict[str, Any]], locale: str | None = None) -> dict[str, Any]:
    """Everything the App page reads for a page ``config`` (portable keys) on a live Workspace.

    The Workspace's own records are read; ``samples`` (see ``sample_projects``)
    stand in where it has none, and nothing read is kept.
    """
    from packages.core.blueprints.app_view import remap_workspace_app_view
    from packages.core.services.workspace_app_selfcheck import reads_only, sample_records
    from packages.core.services.workspace_app_view import AppViewPreview

    async with sample_records(db, workspace, user, samples) as sampled, reads_only(db):
        runtime = await remap_workspace_app_view(db, workspace, config, to_runtime=True)
        return {**await _read_shown(db, AppViewPreview(workspace, runtime), user=user, runtime=runtime,
                                    locale=locale, label=f"Workspace {workspace.id}", samples_shown=False),
                "sampled": list(sampled)}


async def read_draft_page(db: Any, *, draft: Any, user: Any, locale: str | None = None) -> dict[str, Any]:
    """Everything the App page reads, for the page ``draft`` holds, with sample records.

    Returns ``{view, sections: {id: data}, contexts: {component: response},
    data: {"component|kind|context": response}, sampled: [project types]}``.
    Raises ``PagePreviewUnavailable`` when the draft holds no page.
    """
    from packages.core.blueprints.app_view import remap_workspace_app_view
    from packages.core.blueprints.installer import (
        InstallMode,
        blueprint_workflow_installation_source_id,
        materialize_workspace_recipe_resources,
    )
    from packages.core.models.workspace import Workspace
    from packages.core.governance.approval_policy_service import initialize_workspace_approval
    from packages.core.services.workspace_access import ensure_workspace_owner_membership
    from packages.core.models.workspace_stat import WorkspaceStat
    from packages.core.services.workspace_app_designer import AppDesignContext
    from packages.core.services.workspace_app_selfcheck import sample_projects, sample_records
    from packages.core.services.workspace_app_view import AppViewPreview, normalize_app_view_config
    from packages.core.services.workspace_goal_measurements import (
        materialize_draft_stats,
        resolve_draft_goal_measurements,
    )
    from packages.core.services.workspace_page_samples import current_page_samples, plain_figure, stand_in_records

    fields = dict(draft.fields or {})
    page = fields.get("app_view")
    if not isinstance(page, dict):
        raise PagePreviewUnavailable("the draft has no page yet")
    savepoint = await db.begin_nested()
    try:
        workspace = Workspace(
            id=generate_ulid(), entity_id=draft.entity_id, name=str(fields.get("name") or "Workspace")[:255],
            kind=fields.get("kind"), status="active", primary_work=fields.get("primary_work"),
            operating_context=fields.get("operating_context"),
            settings={"created_by_user_id": user.id},
            operating_model={"services": fields.get("services") or []},
        )
        db.add(workspace)
        await db.flush()
        # Its reads are the creator's, as they will be on the Workspace made from this draft.
        await initialize_workspace_approval(db, workspace)
        await ensure_workspace_owner_membership(db, entity_id=draft.entity_id, workspace_id=workspace.id,
                                                user_id=user.id, added_by=user.id)
        await materialize_workspace_recipe_resources(
            db, entity_id=draft.entity_id, workspace=workspace,
            recipe={"workflows": fields.get("workflows") or [], "scheduled_jobs": []},
            user_id=user.id, mode=InstallMode.LIVE,
            source_template_id=blueprint_workflow_installation_source_id(
                f"workspace-draft-page:{draft.id}", workspace.id),
        )
        try:
            _, definitions = resolve_draft_goal_measurements(fields)
        except ValueError:
            definitions = []
        stats = await materialize_draft_stats(db, entity_id=draft.entity_id, workspace_id=workspace.id,
                                              definitions=definitions, goal_stat_keys=set())
        written = current_page_samples(fields)
        measured_at = datetime.now(timezone.utc)
        for index, (key, stat) in enumerate(stats.items()):
            # A plan's numbers are not measured yet; a sample shows where each one sits, read as a
            # number already measured. What measures it (an assessment Workflow and its schedule)
            # is the build's, so the sample stands in for that too, or the page reads unconfigured.
            if isinstance(stat, WorkspaceStat) and stat.current_value is None:
                stat.current_value = (written.get("stats") or {}).get(key, plain_figure(index))
                stat.current_value_updated_at = measured_at
                stat.collector_type = "manual"
        await db.flush()
        config = normalize_app_view_config(page)
        samples = stand_in_records(sample_projects(AppDesignContext.from_draft_fields(fields), config), written)
        async with sample_records(db, workspace, user, samples) as sampled:
            runtime = await remap_workspace_app_view(db, workspace, config, to_runtime=True)
            await _finished_results(db, workspace, user=user, runtime=normalize_app_view_config(runtime),
                                    results=written.get("results") or {}, at=measured_at)
            shown = AppViewPreview(workspace, runtime)
            return {**await _read_shown(db, shown, user=user, runtime=runtime, locale=locale, label=f"Draft {draft.id}",
                                        samples_shown=True), "sampled": list(sampled)}
    finally:
        if savepoint.is_active:
            await savepoint.rollback()
